"""SentenceSeparator after sentence-boundary-latch (DESIGN §3-4, AC-18..AC-23).

Node now confirms sentence boundaries and sends one sentence per NATS message.
The separator must therefore pass each message through untouched — no KSS
split, no sentence-ending heuristic, no buffer, no 2s sweeper — while the
replay guard and the DeepL context window downstream keep working as before.
"""
import ast
import asyncio
import inspect
from pathlib import Path

from prometheus_client import REGISTRY

from src.dto.translationDto import TranslationRequestDto
from src.separator.kss_separator import SentenceSeparator
from tests.test_separator_dedup import A, B, C
from tests.test_separator_pipeline import eventually

SERVICE_ROOT = Path(__file__).resolve().parents[1]


class RecordingTranslator:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []

    def translate(self, source_text, target_language, context=None):
        self.calls.append((source_text, target_language, context))
        return f'EN::{source_text}'

    def sources(self) -> list[str]:
        return [source for source, _, _ in self.calls]

    def context_of(self, source_text: str) -> str | None:
        return [ctx for src, _, ctx in self.calls if src == source_text][-1]


class RecordingPusher:
    def __init__(self) -> None:
        self.pushed: list[dict] = []

    async def push_to_client(self, push_text, sequence, *, source_text=None,
                             session_id=None, segment_id=None, source_lang=None,
                             target_lang=None, confidence=None,
                             audio_end_at=None):
        self.pushed.append({
            'push_text': push_text, 'sequence': sequence,
            'source_text': source_text, 'session_id': session_id,
            'segment_id': segment_id, 'source_lang': source_lang,
            'target_lang': target_lang, 'confidence': confidence,
        })

    def sources(self) -> list[str | None]:
        return [p['source_text'] for p in self.pushed]


def message(text: str, sequence: int, *, session_id: str = 'session-1',
            segment_id: int = 1) -> TranslationRequestDto:
    return TranslationRequestDto(
        session_id, segment_id, sequence, text, 'en-US', 'ko-KR', 0.9)


def make(translator=None, pusher=None):
    translator = translator or RecordingTranslator()
    pusher = pusher or RecordingPusher()
    return SentenceSeparator(translator, pusher), translator, pusher


async def settle(seconds: float = 0.2) -> None:
    await asyncio.sleep(seconds)


# AC-18
async def test_message_with_two_sentences_is_pushed_once_without_split():
    # Arrange
    separator, translator, pusher = make()
    text = '첫 문장입니다. 둘째 문장입니다.'
    await separator.start()
    try:
        # Act
        await separator.offer(message(text, 1))
        assert await eventually(lambda: len(pusher.pushed) >= 1)
        await settle()

        # Assert: one message is one sentence — the separator does not split.
        assert translator.sources() == [text]
        assert pusher.sources() == [text]
    finally:
        await separator.stop()


# AC-19
async def test_unfinished_message_is_pushed_without_buffering():
    # Arrange
    separator, _, pusher = make()
    await separator.start()
    try:
        # Act: no Korean ending, no punctuation — the old path buffered this
        # until the 2s sweeper fired.
        await separator.offer(message('그 중에서 바리새인들은요 안식일에', 1))

        # Assert
        assert await eventually(lambda: len(pusher.pushed) == 1, timeout=0.5)
        assert pusher.sources() == ['그 중에서 바리새인들은요 안식일에']
    finally:
        await separator.stop()


# AC-20
async def test_blank_and_punctuation_only_messages_are_never_translated():
    # Arrange
    separator, translator, pusher = make()
    sentinel = '확인용 마지막 문장입니다'
    await separator.start()
    try:
        # Act
        await separator.offer(message('   ', 1))
        await separator.offer(message('. ?', 2))
        await separator.offer(message(sentinel, 3))

        # Assert: once the sentinel is through, nothing else reached DeepL.
        assert await eventually(lambda: sentinel in translator.sources())
        await settle(0.1)
        assert translator.sources() == [sentinel]
        assert pusher.sources() == [sentinel]
    finally:
        await separator.stop()


# AC-21
def test_no_python_source_imports_kss():
    # Arrange
    files = sorted((SERVICE_ROOT / 'src').rglob('*.py')) + [SERVICE_ROOT / 'main.py']

    # Act
    offenders: list[tuple[str, int]] = []
    for path in files:
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or '']
            else:
                continue
            if any(name == 'kss' or name.startswith('kss.') for name in names):
                offenders.append(
                    (str(path.relative_to(SERVICE_ROOT)), node.lineno))

    # Assert
    assert len(files) > 1
    assert offenders == []


# AC-22
async def test_close_session_clears_only_that_sessions_history_and_pushes_nothing():
    # Arrange
    separator, _, pusher = make()
    await separator.start()
    try:
        await separator.offer(message(A, 1, session_id='session-1', segment_id=1))
        await separator.offer(message(B, 1, session_id='session-2', segment_id=2))
        assert await eventually(lambda: len(pusher.pushed) == 2)
        assert {'session-1', 'session-2'} <= set(separator.dedup_history)
        assert {'session-1', 'session-2'} <= set(separator.context_history)

        # Act
        await separator.close_session('session-1')
        await settle()

        # Assert
        assert 'session-1' not in separator.dedup_history
        assert 'session-1' not in separator.context_history
        assert 'session-2' in separator.dedup_history
        assert 'session-2' in separator.context_history
        assert pusher.sources() == [A, B]
        assert not hasattr(separator, 'state_by_key')
    finally:
        await separator.stop()


# AC-22
async def test_close_session_of_unknown_session_is_a_noop():
    # Arrange
    separator, _, pusher = make()
    await separator.start()
    try:
        # Act
        await separator.close_session('never-seen')
        await settle(0.05)

        # Assert
        assert pusher.pushed == []
        assert separator.dedup_history == {}
        assert separator.context_history == {}
    finally:
        await separator.stop()


# AC-23
async def test_replay_guard_and_context_survive_the_pass_through():
    # Arrange
    separator, translator, pusher = make()
    before = REGISTRY.get_sample_value(
        'neemba_separator_duplicate_dropped_total') or 0.0
    await separator.start()
    try:
        for sequence, text in enumerate([A, B, C], start=1):
            await separator.offer(message(text, sequence))
        assert await eventually(lambda: len(pusher.pushed) == 3)

        # Act: the same three sentences replayed under fresh sequences.
        for sequence, text in enumerate([A, B, C], start=10):
            await separator.offer(message(text, sequence))
        assert await eventually(lambda: REGISTRY.get_sample_value(
            'neemba_separator_duplicate_dropped_total') == before + 2.0)
        await settle(0.1)

        # Assert: A is republished, B and C are the walk that proves a replay.
        assert pusher.sources() == [A, B, C, A]
        assert translator.context_of(C) == f'{A} {B}'
    finally:
        await separator.stop()


async def test_message_metadata_reaches_translator_and_pusher():
    # Arrange
    separator, translator, pusher = make()
    event = TranslationRequestDto(
        's-meta', 3, 42, '  앞뒤에 공백이 있는 문장입니다  ', 'ja-JP', 'ko-KR', 0.77)
    await separator.start()
    try:
        # Act
        await separator.offer(event)
        assert await eventually(lambda: len(pusher.pushed) == 1)

        # Assert
        assert translator.calls == [('앞뒤에 공백이 있는 문장입니다', 'ja-JP', None)]
        pushed = pusher.pushed[0]
        assert pushed['source_text'] == '앞뒤에 공백이 있는 문장입니다'
        assert pushed['push_text'] == 'EN::앞뒤에 공백이 있는 문장입니다'
        assert pushed['sequence'] == 42
        assert pushed['session_id'] == 's-meta'
        assert pushed['segment_id'] == 3
        assert pushed['source_lang'] == 'ko-KR'
        assert pushed['target_lang'] == 'ja-JP'
        assert pushed['confidence'] == 0.77
    finally:
        await separator.stop()


async def test_messages_are_pushed_in_arrival_order_one_each():
    # Arrange
    separator, _, pusher = make()
    texts = [f'{i}번째 문장은 서로 다른 내용을 담고 있습니다' for i in range(5)]
    await separator.start()
    try:
        # Act
        for sequence, text in enumerate(texts, start=1):
            await separator.offer(message(text, sequence))

        # Assert
        assert await eventually(lambda: len(pusher.pushed) == 5, timeout=1.0)
        assert pusher.sources() == texts
        assert [p['sequence'] for p in pusher.pushed] == [1, 2, 3, 4, 5]
    finally:
        await separator.stop()


def test_constructor_no_longer_takes_a_flush_timeout():
    # Arrange + Act
    parameters = inspect.signature(SentenceSeparator.__init__).parameters

    # Assert
    assert 'flush_timeout_seconds' not in parameters
    # listener-target-lang D-6 / §4-4: optional hub injection, None = old path
    assert list(parameters) == [
        'self', 'translator', 'pusher', 'context_sentences', 'listeners']
    assert parameters['listeners'].default is None
