"""Partial-loss counters in python (partial-loss-alert DESIGN §3-1..§3-4).

A sentence can be lost after STT in four places: DeepL raised (①), the
push/fan-out stage raised (①′), the hub skipped a None/blank translation (②),
or the replay guard dropped it (③). Each loss must bump an unlabelled total
(what the sidecar judges on) AND a sessionId/lang labelled detail series (what
the alert text breaks down), while the existing log lines stay byte-identical.

The registry is process-global, so every assertion is a before/after delta and
every test uses its own uuid session id.
"""
import asyncio
import uuid

import pytest
from deepl import TextResult
from prometheus_client import REGISTRY

from src.dto.translationDto import TranslationRequestDto
from src.monitoring import metrics
from src.separator.kss_separator import SentenceSeparator
from src.ws.websocket import WebSocketHub
from tests.test_separator_dedup import A, B, C
from tests.test_separator_pipeline import eventually
from tests.test_ws_multi_listener import _drain, _teardown

TRANSLATE_FAILED = 'neemba_separator_translate_failed_total'
TRANSLATE_FAILED_DETAIL = 'neemba_separator_translate_failed_detail_total'
PUSH_FAILED = 'neemba_separator_push_failed_total'
PUSH_FAILED_DETAIL = 'neemba_separator_push_failed_detail_total'
EMPTY_SKIPPED = 'neemba_hub_empty_translation_skipped_total'
EMPTY_SKIPPED_DETAIL = 'neemba_hub_empty_translation_skipped_detail_total'
DUPLICATE = 'neemba_separator_duplicate_dropped_total'
DUPLICATE_DETAIL = 'neemba_separator_duplicate_dropped_detail_total'

FAILED_LOG = 'separator: translate/push failed, sentence dropped'

FIRST = '첫 번째 문장은 실패해서 버려집니다'
SECOND = '두 번째 문장은 정상으로 나가야 합니다'
THIRD = '세 번째 문장도 그대로 송출되어야 합니다'


# ---------- helpers -----------------------------------------------------------

def total(name: str) -> float:
    return REGISTRY.get_sample_value(name) or 0.0


def detail(name: str, session_id: str, lang: str | None = None) -> float:
    labels = {'sessionId': session_id}
    if lang is not None:
        labels['lang'] = lang
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _sid(tag: str) -> str:
    return f'{tag}-{uuid.uuid4().hex}'


def msg(text: str, sequence: int, session_id: str,
        target_lang: str = 'en-US') -> TranslationRequestDto:
    return TranslationRequestDto(
        session_id, 1, sequence, text, target_lang, 'ko-KR', 0.9)


def failed_lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if FAILED_LOG in line]


class ScriptedTranslator:
    """Raises when fail(source, lang) is true; records every call."""

    def __init__(self, fail=lambda source, lang: False) -> None:
        self.fail = fail
        self.calls: list[tuple[str, str, str | None]] = []

    def translate(self, source_text, target_language, context=None):
        self.calls.append((source_text, target_language, context))
        if self.fail(source_text, target_language):
            raise RuntimeError('deepl boom')
        return f'{target_language}::{source_text}'

    def context_of(self, source_text: str) -> str | None:
        return [ctx for src, _, ctx in self.calls if src == source_text][-1]


class ScriptedPusher:
    """Raises when fail(source, lang) is true; records successful pushes."""

    def __init__(self, fail=lambda source, lang: False) -> None:
        self.fail = fail
        self.pushed: list[tuple[str | None, str | None]] = []

    async def push_to_client(self, push_text, sequence, *, source_text=None,
                             session_id=None, segment_id=None, source_lang=None,
                             target_lang=None, confidence=None,
                             audio_end_at=None):
        if self.fail(source_text, target_lang):
            raise RuntimeError('push boom')
        self.pushed.append((source_text, target_lang))


class FakeListeners:
    """ListenerLangs stand-in for the prod (lane) path."""

    def __init__(self, langs, fail_first: bool = False) -> None:
        self.langs = list(langs)
        self.fail_first = fail_first
        self.calls = 0

    def listening_langs(self, session_id):
        self.calls += 1
        if self.fail_first and self.calls == 1:
            raise RuntimeError('listeners boom')
        return list(self.langs)

    async def note_sentence(self, session_id, langs):
        return None


def lane_separator(translator, pusher, langs=('sw',), **kw):
    return SentenceSeparator(translator, pusher,
                             listeners=FakeListeners(langs, **kw))


def legacy_separator(translator, pusher):
    return SentenceSeparator(translator, pusher)


async def settle(seconds: float = 0.1) -> None:
    await asyncio.sleep(seconds)


# ---------- ① / ①′ lane path (prod) -------------------------------------------

# AC-1
async def test_lane_deepl_failure_counts_translate_failed_with_session_and_lang(capsys):
    # Arrange
    sid = _sid('pl-ac1')
    translator = ScriptedTranslator(fail=lambda src, lang: src == FIRST)
    pusher = ScriptedPusher()
    separator = lane_separator(translator, pusher)
    tf, tfd = total(TRANSLATE_FAILED), detail(TRANSLATE_FAILED_DETAIL, sid, 'sw')
    pf = total(PUSH_FAILED)
    await separator.start()
    try:
        # Act
        await separator.offer(msg(FIRST, 1, sid))
        await separator.offer(msg(SECOND, 2, sid))
        assert await eventually(lambda: len(pusher.pushed) == 1)
        await settle()

        # Assert
        assert total(TRANSLATE_FAILED) == tf + 1
        assert detail(TRANSLATE_FAILED_DETAIL, sid, 'sw') == tfd + 1
        assert total(PUSH_FAILED) == pf
        assert pusher.pushed == [(SECOND, 'sw')], 'failed sentence must not be pushed'
        lines = failed_lines(capsys.readouterr().out)
        assert len(lines) == 1
        assert f'(session={sid} seq=1 lang=sw): ' in lines[0]
    finally:
        await separator.stop()


# AC-2
async def test_lane_push_failure_counts_push_failed_not_translate_failed(capsys):
    # Arrange
    sid = _sid('pl-ac2')
    translator = ScriptedTranslator()
    pusher = ScriptedPusher(fail=lambda src, lang: src == FIRST)
    separator = lane_separator(translator, pusher)
    tf = total(TRANSLATE_FAILED)
    pf, pfd = total(PUSH_FAILED), detail(PUSH_FAILED_DETAIL, sid, 'sw')
    await separator.start()
    try:
        # Act
        await separator.offer(msg(FIRST, 1, sid))
        await separator.offer(msg(SECOND, 2, sid))
        assert await eventually(lambda: len(pusher.pushed) == 1)
        await settle()

        # Assert
        assert total(PUSH_FAILED) == pf + 1
        assert detail(PUSH_FAILED_DETAIL, sid, 'sw') == pfd + 1
        assert total(TRANSLATE_FAILED) == tf
        lines = failed_lines(capsys.readouterr().out)
        assert len(lines) == 1
        assert f'(session={sid} seq=1 lang=sw): ' in lines[0]
    finally:
        await separator.stop()


# ---------- ① / ①′ legacy branch (listeners=None) ----------------------------

# AC-3
async def test_legacy_deepl_failure_counts_with_target_language_and_keeps_context(capsys):
    # Arrange
    sid = _sid('pl-ac3t')
    translator = ScriptedTranslator(fail=lambda src, lang: src == FIRST)
    pusher = ScriptedPusher()
    separator = legacy_separator(translator, pusher)
    tf, tfd = total(TRANSLATE_FAILED), detail(TRANSLATE_FAILED_DETAIL, sid, 'ja-JP')
    pf = total(PUSH_FAILED)
    await separator.start()
    try:
        # Act
        await separator.offer(msg(FIRST, 1, sid, target_lang='ja-JP'))
        await separator.offer(msg(SECOND, 2, sid, target_lang='ja-JP'))
        assert await eventually(lambda: len(pusher.pushed) == 1)
        await settle()

        # Assert
        assert total(TRANSLATE_FAILED) == tf + 1
        assert detail(TRANSLATE_FAILED_DETAIL, sid, 'ja-JP') == tfd + 1
        assert total(PUSH_FAILED) == pf
        # The existing finally still remembers the failed sentence as context.
        assert translator.context_of(SECOND) == FIRST
        lines = failed_lines(capsys.readouterr().out)
        assert len(lines) == 1
        assert f'(session={sid} seq=1): ' in lines[0]
        assert 'lang=' not in lines[0]
    finally:
        await separator.stop()


# AC-3
async def test_legacy_push_failure_counts_push_failed_with_target_language(capsys):
    # Arrange
    sid = _sid('pl-ac3p')
    translator = ScriptedTranslator()
    pusher = ScriptedPusher(fail=lambda src, lang: src == FIRST)
    separator = legacy_separator(translator, pusher)
    tf = total(TRANSLATE_FAILED)
    pf, pfd = total(PUSH_FAILED), detail(PUSH_FAILED_DETAIL, sid, 'ja-JP')
    await separator.start()
    try:
        # Act
        await separator.offer(msg(FIRST, 1, sid, target_lang='ja-JP'))
        await separator.offer(msg(SECOND, 2, sid, target_lang='ja-JP'))
        assert await eventually(lambda: len(pusher.pushed) == 1)
        await settle()

        # Assert
        assert total(PUSH_FAILED) == pf + 1
        assert detail(PUSH_FAILED_DETAIL, sid, 'ja-JP') == pfd + 1
        assert total(TRANSLATE_FAILED) == tf
        assert len(failed_lines(capsys.readouterr().out)) == 1
    finally:
        await separator.stop()


# AC-3 (boundary): no target_lang on the segment -> 'en-US' label, same as DeepL got
async def test_legacy_deepl_failure_without_target_lang_is_labelled_en_us():
    # Arrange
    sid = _sid('pl-ac3d')
    translator = ScriptedTranslator(fail=lambda src, lang: src == FIRST)
    pusher = ScriptedPusher()
    separator = legacy_separator(translator, pusher)
    tfd = detail(TRANSLATE_FAILED_DETAIL, sid, 'en-US')
    await separator.start()
    try:
        # Act
        await separator.offer(TranslationRequestDto(
            sid, 1, 1, FIRST, None, "ko-KR", 0.9))  # type: ignore[arg-type]
        await separator.offer(msg(SECOND, 2, sid))
        assert await eventually(lambda: len(pusher.pushed) == 1)
        await settle()

        # Assert
        assert translator.calls[0][1] == 'en-US'
        assert detail(TRANSLATE_FAILED_DETAIL, sid, 'en-US') == tfd + 1
    finally:
        await separator.stop()


# ---------- multi-language lanes ---------------------------------------------

# AC-4
async def test_two_language_lanes_both_failing_count_twice_once_per_language(capsys):
    # Arrange
    sid = _sid('pl-ac4b')
    translator = ScriptedTranslator(fail=lambda src, lang: True)
    pusher = ScriptedPusher()
    separator = lane_separator(translator, pusher, langs=('sw', 'en-US'))
    tf = total(TRANSLATE_FAILED)
    sw = detail(TRANSLATE_FAILED_DETAIL, sid, 'sw')
    en = detail(TRANSLATE_FAILED_DETAIL, sid, 'en-US')
    await separator.start()
    try:
        # Act
        await separator.offer(msg(FIRST, 1, sid))
        assert await eventually(lambda: len(translator.calls) == 2)
        await settle()

        # Assert
        assert total(TRANSLATE_FAILED) == tf + 2
        assert detail(TRANSLATE_FAILED_DETAIL, sid, 'sw') == sw + 1
        assert detail(TRANSLATE_FAILED_DETAIL, sid, 'en-US') == en + 1
        assert pusher.pushed == []
        lines = failed_lines(capsys.readouterr().out)
        assert len(lines) == 2
        assert sorted(line.split('lang=')[1].split(')')[0] for line in lines) == [
            'en-US', 'sw']
    finally:
        await separator.stop()


# AC-4
async def test_one_failing_language_counts_once_and_other_language_is_pushed():
    # Arrange
    sid = _sid('pl-ac4o')
    translator = ScriptedTranslator(fail=lambda src, lang: lang == 'sw')
    pusher = ScriptedPusher()
    separator = lane_separator(translator, pusher, langs=('sw', 'en-US'))
    tf = total(TRANSLATE_FAILED)
    sw = detail(TRANSLATE_FAILED_DETAIL, sid, 'sw')
    en = detail(TRANSLATE_FAILED_DETAIL, sid, 'en-US')
    await separator.start()
    try:
        # Act
        await separator.offer(msg(FIRST, 1, sid))
        assert await eventually(lambda: len(translator.calls) == 2)
        assert await eventually(lambda: len(pusher.pushed) == 1)
        await settle()

        # Assert
        assert total(TRANSLATE_FAILED) == tf + 1
        assert detail(TRANSLATE_FAILED_DETAIL, sid, 'sw') == sw + 1
        assert detail(TRANSLATE_FAILED_DETAIL, sid, 'en-US') == en
        assert pusher.pushed == [(FIRST, 'en-US')]
    finally:
        await separator.stop()


# AC-4 (boundary): two sessions failing in the same language stay separate series
async def test_same_language_failures_in_two_sessions_are_separate_detail_series():
    # Arrange
    s1, s2 = _sid('pl-ac4s1'), _sid('pl-ac4s2')
    translator = ScriptedTranslator(fail=lambda src, lang: True)
    pusher = ScriptedPusher()
    separator = lane_separator(translator, pusher)
    tf = total(TRANSLATE_FAILED)
    d1 = detail(TRANSLATE_FAILED_DETAIL, s1, 'sw')
    d2 = detail(TRANSLATE_FAILED_DETAIL, s2, 'sw')
    await separator.start()
    try:
        # Act
        await separator.offer(msg(FIRST, 1, s1))
        await separator.offer(msg(SECOND, 1, s2))
        assert await eventually(lambda: len(translator.calls) == 2)
        await settle()

        # Assert
        assert total(TRANSLATE_FAILED) == tf + 2
        assert detail(TRANSLATE_FAILED_DETAIL, s1, 'sw') == d1 + 1
        assert detail(TRANSLATE_FAILED_DETAIL, s2, 'sw') == d2 + 1
    finally:
        await separator.stop()


# ---------- the pipeline survives a loss --------------------------------------

# AC-5
async def test_lane_keeps_translating_after_deepl_and_push_failures():
    # Arrange
    sid = _sid('pl-ac5l')
    translator = ScriptedTranslator(fail=lambda src, lang: src == FIRST)
    pusher = ScriptedPusher(fail=lambda src, lang: src == SECOND)
    separator = lane_separator(translator, pusher)
    tf, pf = total(TRANSLATE_FAILED), total(PUSH_FAILED)
    await separator.start()
    try:
        # Act
        await separator.offer(msg(FIRST, 1, sid))
        await separator.offer(msg(SECOND, 2, sid))
        await separator.offer(msg(THIRD, 3, sid))
        assert await eventually(lambda: len(pusher.pushed) == 1)
        await settle()

        # Assert
        assert pusher.pushed == [(THIRD, 'sw')]
        assert total(TRANSLATE_FAILED) == tf + 1
        assert total(PUSH_FAILED) == pf + 1
    finally:
        await separator.stop()


# AC-5
async def test_legacy_loop_keeps_translating_after_deepl_and_push_failures():
    # Arrange
    sid = _sid('pl-ac5o')
    translator = ScriptedTranslator(fail=lambda src, lang: src == FIRST)
    pusher = ScriptedPusher(fail=lambda src, lang: src == SECOND)
    separator = legacy_separator(translator, pusher)
    tf, pf = total(TRANSLATE_FAILED), total(PUSH_FAILED)
    await separator.start()
    try:
        # Act
        await separator.offer(msg(FIRST, 1, sid))
        await separator.offer(msg(SECOND, 2, sid))
        await separator.offer(msg(THIRD, 3, sid))
        assert await eventually(lambda: len(pusher.pushed) == 1)
        await settle()

        # Assert
        assert pusher.pushed == [(THIRD, 'en-US')]
        assert total(TRANSLATE_FAILED) == tf + 1
        assert total(PUSH_FAILED) == pf + 1
    finally:
        await separator.stop()


# ---------- ② hub skip --------------------------------------------------------

# AC-6
@pytest.mark.parametrize(
    'sentence',
    [None, '', '   ', TextResult('', 'KO', 0)],
    ids=['none', 'empty', 'spaces', 'empty-textresult'],
)
async def test_hub_skip_of_none_or_blank_translation_counts_total_and_detail(sentence):
    # Arrange
    hub = WebSocketHub()
    sid = _sid('pl-ac6')
    await hub.register_session(sid, 'sw')
    before_total = total(EMPTY_SKIPPED)
    before_detail = detail(EMPTY_SKIPPED_DETAIL, sid, 'sw')

    # Act
    await hub.broadcast_to_session(sid, {'sentence': sentence}, target_lang='sw')
    await _drain()
    after_skip_total = total(EMPTY_SKIPPED)
    after_skip_detail = detail(EMPTY_SKIPPED_DETAIL, sid, 'sw')
    await hub.broadcast_to_session(sid, {'sentence': 'next'}, target_lang='sw')
    await _drain()

    # Assert
    assert after_skip_total == before_total + 1
    assert after_skip_detail == before_detail + 1
    assert total(EMPTY_SKIPPED) == after_skip_total, 'non-blank must not count'
    assert detail(EMPTY_SKIPPED_DETAIL, sid, 'sw') == after_skip_detail
    await _teardown(hub)


# AC-6
async def test_hub_skip_without_target_lang_is_labelled_en_us():
    # Arrange
    hub = WebSocketHub()
    sid = _sid('pl-ac6d')
    before = detail(EMPTY_SKIPPED_DETAIL, sid, 'en-US')

    # Act
    await hub.broadcast_to_session(sid, {'sentence': None})

    # Assert
    assert detail(EMPTY_SKIPPED_DETAIL, sid, 'en-US') == before + 1
    await _teardown(hub)


# AC-6 (boundary): lang label is the canonical listener code, not the raw tag
@pytest.mark.parametrize('raw, canonical', [('SW', 'sw'), ('en', 'en-US'), ('ja-JP', 'ja')])
async def test_hub_skip_labels_lang_with_resolved_listener_code(raw, canonical):
    # Arrange
    hub = WebSocketHub()
    sid = _sid('pl-ac6n')
    before = detail(EMPTY_SKIPPED_DETAIL, sid, canonical)

    # Act
    await hub.broadcast_to_session(sid, {'sentence': ' '}, target_lang=raw)

    # Assert
    assert detail(EMPTY_SKIPPED_DETAIL, sid, canonical) == before + 1
    await _teardown(hub)


# AC-6 (boundary): pusher sends session_id or '' — a session-less skip still counts
async def test_hub_skip_with_empty_session_id_counts_under_empty_session_label():
    # Arrange
    hub = WebSocketHub()
    before_total = total(EMPTY_SKIPPED)
    before = detail(EMPTY_SKIPPED_DETAIL, '', 'sw')

    # Act
    await hub.broadcast_to_session('', {'sentence': ''}, target_lang='sw')

    # Assert
    assert total(EMPTY_SKIPPED) == before_total + 1
    assert detail(EMPTY_SKIPPED_DETAIL, '', 'sw') == before + 1
    await _teardown(hub)


# AC-6
@pytest.mark.parametrize(
    'sentence, log_line',
    [(None, 'hub: skip send, sentence is None'),
     ('  ', 'hub: skip send, empty sentence')],
    ids=['none', 'blank'],
)
async def test_hub_skip_log_lines_are_unchanged_and_counted(sentence, log_line, capsys):
    # Arrange
    hub = WebSocketHub()
    sid = _sid('pl-ac6log')
    before = total(EMPTY_SKIPPED)
    capsys.readouterr()

    # Act
    await hub.broadcast_to_session(sid, {'sentence': sentence}, target_lang='sw')

    # Assert
    assert capsys.readouterr().out.splitlines() == [log_line]
    assert total(EMPTY_SKIPPED) == before + 1
    await _teardown(hub)


# ---------- record_* never raise ----------------------------------------------

def _boom(*args, **kwargs):
    raise RuntimeError('metrics boom')


# AC-12
async def test_record_functions_swallow_counter_errors_and_loop_survives(monkeypatch):
    # Arrange
    for name in ('_translate_failed', '_push_failed',
                 '_empty_translation_skipped', '_duplicate_dropped'):
        monkeypatch.setattr(getattr(metrics, name), 'inc', _boom)
    for name in ('_translate_failed_detail', '_push_failed_detail',
                 '_empty_translation_skipped_detail', '_duplicate_dropped_detail'):
        monkeypatch.setattr(getattr(metrics, name), 'labels', _boom)
    sid = _sid('pl-ac12')
    translator = ScriptedTranslator(fail=lambda src, lang: src == FIRST)
    pusher = ScriptedPusher()
    separator = legacy_separator(translator, pusher)

    # Act: none of these may raise
    metrics.record_translate_failed(sid, 'sw')
    metrics.record_push_failed(sid, metrics.ALL_LANGS)
    metrics.record_empty_translation_skipped(sid, 'sw')
    metrics.record_duplicate_dropped(sid)
    metrics.record_duplicate_dropped()
    await separator.start()
    try:
        await separator.offer(msg(FIRST, 1, sid))
        await separator.offer(msg(SECOND, 2, sid))

        # Assert: the single consumer task is still alive after the failure
        assert await eventually(lambda: len(pusher.pushed) == 1)
        assert pusher.pushed == [(SECOND, 'en-US')]
    finally:
        await separator.stop()


# AC-12 (boundary): a raising duplicate counter must not turn a replay drop into
# a 'translate/push failed' (DESIGN §1-1 item 5)
async def test_raising_duplicate_counter_is_not_miscounted_as_push_failure(
        monkeypatch, capsys):
    # Arrange
    monkeypatch.setattr(metrics._duplicate_dropped, 'inc', _boom)
    monkeypatch.setattr(metrics._duplicate_dropped_detail, 'labels', _boom)
    sid = _sid('pl-ac12d')
    translator = ScriptedTranslator()
    pusher = ScriptedPusher()
    separator = legacy_separator(translator, pusher)
    pf = total(PUSH_FAILED)
    await separator.start()
    try:
        # Act
        for sequence, text in enumerate([A, B, C], start=1):
            await separator.offer(msg(text, sequence, sid))
        for sequence, text in enumerate([A, B, C, THIRD], start=10):
            await separator.offer(msg(text, sequence, sid))
        assert await eventually(lambda: len(pusher.pushed) == 5)
        await settle()

        # Assert
        assert [src for src, _ in pusher.pushed] == [A, B, C, A, THIRD]
        assert total(PUSH_FAILED) == pf
        out = capsys.readouterr().out
        assert failed_lines(out) == []
        assert out.count('separator: duplicate re-send dropped') == 2
    finally:
        await separator.stop()


# ---------- ③ duplicate drop --------------------------------------------------

# AC-13
async def test_replay_drop_counts_total_and_session_detail_and_logs(capsys):
    # Arrange
    sid = _sid('pl-ac13')
    translator = ScriptedTranslator()
    pusher = ScriptedPusher()
    separator = legacy_separator(translator, pusher)
    dup, dupd = total(DUPLICATE), detail(DUPLICATE_DETAIL, sid)
    await separator.start()
    try:
        for sequence, text in enumerate([A, B, C], start=1):
            await separator.offer(msg(text, sequence, sid))
        assert await eventually(lambda: len(pusher.pushed) == 3)

        # Act: replay; B and C are the walk that proves it (A goes through)
        for sequence, text in enumerate([A, B, C], start=10):
            await separator.offer(msg(text, sequence, sid))
        assert await eventually(lambda: total(DUPLICATE) == dup + 2)
        await settle()

        # Assert
        assert detail(DUPLICATE_DETAIL, sid) == dupd + 2
        out = capsys.readouterr().out
        assert out.count(
            f'separator: duplicate re-send dropped (session={sid} ') == 2
        assert failed_lines(out) == []
    finally:
        await separator.stop()


# AC-13
def test_record_duplicate_dropped_with_session_counts_detail_and_without_counts_total_only():
    # Arrange
    sid = _sid('pl-ac13r')
    dup = total(DUPLICATE)
    dupd = detail(DUPLICATE_DETAIL, sid)
    empty_sid = detail(DUPLICATE_DETAIL, '')

    # Act
    metrics.record_duplicate_dropped(sid)
    after_with_session = total(DUPLICATE)
    metrics.record_duplicate_dropped()

    # Assert
    assert after_with_session == dup + 1
    assert detail(DUPLICATE_DETAIL, sid) == dupd + 1
    assert total(DUPLICATE) == dup + 2
    assert detail(DUPLICATE_DETAIL, '') == empty_sid, 'no session -> total only'


# ---------- ①′ before fan-out -------------------------------------------------

# AC-14
async def test_listening_langs_failure_counts_push_failed_for_all_languages(capsys):
    # Arrange
    sid = _sid('pl-ac14a')
    translator = ScriptedTranslator()
    pusher = ScriptedPusher()
    separator = lane_separator(translator, pusher, fail_first=True)
    tf = total(TRANSLATE_FAILED)
    pf, pfd = total(PUSH_FAILED), detail(PUSH_FAILED_DETAIL, sid, '*')
    await separator.start()
    try:
        # Act
        await separator.offer(msg(FIRST, 1, sid))
        await separator.offer(msg(SECOND, 2, sid))
        assert await eventually(lambda: len(pusher.pushed) == 1)
        await settle()

        # Assert
        assert metrics.ALL_LANGS == '*'
        assert total(PUSH_FAILED) == pf + 1
        assert detail(PUSH_FAILED_DETAIL, sid, '*') == pfd + 1
        assert total(TRANSLATE_FAILED) == tf
        assert [src for src, _, _ in translator.calls] == [SECOND]
        assert pusher.pushed == [(SECOND, 'sw')]
        lines = failed_lines(capsys.readouterr().out)
        assert len(lines) == 1
        assert f'(session={sid} seq=1): ' in lines[0]
    finally:
        await separator.stop()


# AC-14
async def test_replay_check_failure_counts_push_failed_for_all_languages(capsys):
    # Arrange
    sid = _sid('pl-ac14b')
    translator = ScriptedTranslator()
    pusher = ScriptedPusher()
    separator = legacy_separator(translator, pusher)
    original = separator._is_replayed
    calls = {'n': 0}

    def flaky_is_replayed(item):
        calls['n'] += 1
        if calls['n'] == 1:
            raise RuntimeError('dedup boom')
        return original(item)

    separator._is_replayed = flaky_is_replayed
    tf = total(TRANSLATE_FAILED)
    pf, pfd = total(PUSH_FAILED), detail(PUSH_FAILED_DETAIL, sid, '*')
    await separator.start()
    try:
        # Act
        await separator.offer(msg(FIRST, 1, sid))
        await separator.offer(msg(SECOND, 2, sid))
        assert await eventually(lambda: len(pusher.pushed) == 1)
        await settle()

        # Assert
        assert total(PUSH_FAILED) == pf + 1
        assert detail(PUSH_FAILED_DETAIL, sid, '*') == pfd + 1
        assert total(TRANSLATE_FAILED) == tf
        assert pusher.pushed == [(SECOND, 'en-US')]
        lines = failed_lines(capsys.readouterr().out)
        assert len(lines) == 1
        assert f'(session={sid} seq=1): ' in lines[0]
    finally:
        await separator.stop()
