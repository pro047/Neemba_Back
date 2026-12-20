"""Delivery latency: audio end -> hand-off to a language's listeners
(grafana-control-room DESIGN §4-4, AC-5..AC-14).

node stamps each sentence with ``audioEndAtMs`` (epoch ms); python carries it
as ``audio_end_at`` (epoch s) through consumer -> separator -> Pusher -> hub,
and the hub records ``now - audio_end_at`` once per (sentence, language) into
``neemba_hub_delivery_latency_seconds{lang}`` when that language has at least
one listener.

The prometheus registry is process-global, so every assertion is a
before/after delta and every test uses its own uuid session id. DeepL is a
fake (paid external API).
"""
import asyncio
import json
import math
import time
import uuid

import pytest
from prometheus_client import REGISTRY

from src.consumer import consumer as consumer_mod
from src.consumer.consumer import TranscriptConsumer
from src.dto.translationDto import TranslationRequestDto
from src.monitoring import metrics
from src.pushClient.pusher import Pusher
from src.separator.kss_separator import SentenceSeparator
from src.ws.websocket import WebSocketHub
from tests.test_perf_dashboard import python_metric_names
from tests.test_separator_pipeline import eventually
from tests.test_ws_multi_listener import FakeWS, _drain, _teardown

LATENCY = 'neemba_hub_delivery_latency_seconds'
LATENCY_COUNT = f'{LATENCY}_count'
LATENCY_SUM = f'{LATENCY}_sum'
LATENCY_BUCKET = f'{LATENCY}_bucket'
CHANNEL_UNDELIVERED = 'neemba_hub_channel_undelivered_total'


# ---------- helpers -----------------------------------------------------------

def _sid(tag: str) -> str:
    return f'dl-{tag}-{uuid.uuid4().hex[:10]}'


def _value(name: str, labels: dict) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _count(lang: str) -> float:
    return _value(LATENCY_COUNT, {'lang': lang})


def _sum(lang: str) -> float:
    return _value(LATENCY_SUM, {'lang': lang})


def _bucket(lang: str, le: str) -> float:
    return _value(LATENCY_BUCKET, {'lang': lang, 'le': le})


def _payload(text: str, sequence: int = 1) -> dict:
    return {'sequence': sequence, 'sentence': text, 'isFinal': True}


async def _live_hub(session_id: str) -> WebSocketHub:
    hub = WebSocketHub()
    await hub.register_session(session_id)
    return hub


async def _listen(hub: WebSocketHub, session_id: str, lang: str) -> FakeWS:
    ws = FakeWS()
    await hub.attach(ws, session_id, target_lang=lang)
    await _drain()
    ws.sent.clear()
    return ws


def _consumer() -> TranscriptConsumer:
    return TranscriptConsumer(
        'nats://localhost:4222', 'subject', 'stream', 'consumer',
        separator=None)  # type: ignore[arg-type]


def _raw(**extra) -> bytes:
    data = {
        'sessionId': 's-1',
        'segmentId': 3,
        'sequence': 41,
        'transcriptText': '문장입니다',
        'targetLanguage': 'en-US',
        'sourceLanguage': 'ko-KR',
        'sampleRateHz': 16000,
        'createdAt': '2026-12-20T01:02:03.456Z',
    }
    data.update(extra)
    return json.dumps(data).encode('utf-8')


class EchoTranslator:
    def translate(self, source_text, target_language, context=None):
        return f'[{target_language}]{source_text}'


class RecordingPusher:
    """Pusher fake that records the audio_end_at each push carried."""

    def __init__(self) -> None:
        self.pushed: list[dict] = []

    async def push_to_client(self, push_text, sequence, *, source_text=None,
                             session_id=None, segment_id=None, source_lang=None,
                             target_lang=None, confidence=None,
                             audio_end_at=None):
        self.pushed.append({
            'source_text': source_text,
            'target_lang': target_lang,
            'audio_end_at': audio_end_at,
        })


class FakeListeners:
    def __init__(self, langs) -> None:
        self.langs = list(langs)

    def listening_langs(self, session_id):
        return list(self.langs)

    async def note_sentence(self, session_id, langs):
        return None


class RecordingHub:
    """Stand-in for WebSocketHub that records broadcast_to_session calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple, dict]] = []

    async def broadcast_to_session(self, *args, **kwargs):
        self.calls.append((args, kwargs))


# ---------- AC-5: consumer parsing -------------------------------------------

# AC-5
def test_ac5_epoch_millis_parse_to_epoch_seconds():
    # Arrange
    raw = 1_700_000_000_123

    # Act
    parsed = consumer_mod.parse_audio_end_at(raw)

    # Assert
    assert parsed == pytest.approx(1_700_000_000.123, abs=1e-6)


# AC-5
def test_ac5_float_epoch_millis_parse_to_epoch_seconds():
    # Arrange / Act
    parsed = consumer_mod.parse_audio_end_at(1_797_728_523_123.5)

    # Assert
    assert parsed == pytest.approx(1_797_728_523.1235, abs=1e-6)


# AC-5
@pytest.mark.parametrize('raw', [
    None, '123', True, False, float('nan'), float('inf'), float('-inf'),
    0, 0.0, -5, [], {},
])
def test_ac5_missing_or_invalid_audio_end_parses_to_none(raw):
    # Arrange / Act
    parsed = consumer_mod.parse_audio_end_at(raw)

    # Assert
    assert parsed is None


# AC-5
def test_ac5_parse_request_carries_audio_end_at_in_seconds():
    # Arrange
    consumer = _consumer()

    # Act
    dto = consumer._parse_request(_raw(audioEndAtMs=1_797_728_523_123))

    # Assert
    assert dto.audio_end_at == pytest.approx(1_797_728_523.123, abs=1e-6)
    assert (dto.session_id, dto.segment_id, dto.sequence) == ('s-1', 3, 41)
    assert dto.source_text == '문장입니다'
    assert dto.target_lang == 'en-US'
    assert dto.source_lang == 'ko-KR'


# AC-5
def test_ac5_old_message_without_audio_end_parses_with_none():
    # Arrange
    consumer = _consumer()

    # Act
    dto = consumer._parse_request(_raw())

    # Assert
    assert dto.audio_end_at is None
    assert dto.sequence == 41


# AC-5
def test_ac5_bad_audio_end_value_does_not_make_message_unparseable():
    # Arrange
    consumer = _consumer()

    # Act
    dto = consumer._parse_request(_raw(audioEndAtMs='bad'))

    # Assert
    assert dto.audio_end_at is None
    assert dto.source_text == '문장입니다'


# AC-5
def test_ac5_null_audio_end_parses_with_none():
    # Arrange
    consumer = _consumer()

    # Act
    dto = consumer._parse_request(_raw(audioEndAtMs=None))

    # Assert
    assert dto.audio_end_at is None


def test_dto_audio_end_at_defaults_to_none_and_keeps_positional_order():
    # Arrange / Act
    dto = TranslationRequestDto('s', 1, 2, '문장', 'en-US', 'ko-KR', 0.5)

    # Assert
    assert dto.confidence == 0.5
    assert dto.audio_end_at is None


# ---------- AC-6: separator carries audio_end_at to the pusher ---------------

# AC-6
async def test_ac6_legacy_path_pushes_with_the_dto_audio_end_at():
    # Arrange
    sid = _sid('ac6-legacy')
    pusher = RecordingPusher()
    separator = SentenceSeparator(EchoTranslator(), pusher)
    await separator.start()
    try:
        # Act
        await separator.offer(TranslationRequestDto(
            sid, 1, 1, '첫 번째 문장입니다', 'en-US', 'ko-KR', 0.9,
            audio_end_at=123.0))
        assert await eventually(lambda: len(pusher.pushed) == 1)

        # Assert
        assert pusher.pushed == [{
            'source_text': '첫 번째 문장입니다',
            'target_lang': 'en-US',
            'audio_end_at': 123.0,
        }]
    finally:
        await separator.stop()


# AC-6
async def test_ac6_lane_path_pushes_each_language_with_the_dto_audio_end_at():
    # Arrange
    sid = _sid('ac6-lane')
    pusher = RecordingPusher()
    separator = SentenceSeparator(
        EchoTranslator(), pusher, listeners=FakeListeners(['sw', 'en-US']))
    await separator.start()
    try:
        # Act
        await separator.offer(TranslationRequestDto(
            sid, 1, 1, '두 언어로 나가는 문장', 'en-US', 'ko-KR', 0.9,
            audio_end_at=123.0))
        assert await eventually(lambda: len(pusher.pushed) == 2)
        await asyncio.sleep(0.05)

        # Assert
        assert sorted(p['target_lang'] for p in pusher.pushed) == ['en-US', 'sw']
        assert [p['audio_end_at'] for p in pusher.pushed] == [123.0, 123.0]
        assert len(pusher.pushed) == 2
    finally:
        await separator.stop()


# AC-6 boundary: each sentence keeps its own value (no cross-sentence leak)
async def test_ac6_each_sentence_keeps_its_own_audio_end_at_in_order():
    # Arrange
    sid = _sid('ac6-order')
    pusher = RecordingPusher()
    separator = SentenceSeparator(EchoTranslator(), pusher)
    await separator.start()
    try:
        # Act
        await separator.offer(TranslationRequestDto(
            sid, 1, 1, '첫 번째 문장입니다', 'en-US', 'ko-KR', 0.9,
            audio_end_at=100.0))
        await separator.offer(TranslationRequestDto(
            sid, 1, 2, '두 번째 문장은 다릅니다', 'en-US', 'ko-KR', 0.9))
        await separator.offer(TranslationRequestDto(
            sid, 1, 3, '세 번째 문장도 다릅니다', 'en-US', 'ko-KR', 0.9,
            audio_end_at=300.0))
        assert await eventually(lambda: len(pusher.pushed) == 3)

        # Assert
        assert [p['audio_end_at'] for p in pusher.pushed] == [100.0, None, 300.0]
    finally:
        await separator.stop()


# ---------- AC-7: Pusher forwards audio_end_at to the hub ---------------------

# AC-7
async def test_ac7_pusher_forwards_audio_end_at_to_hub_once():
    # Arrange
    hub = RecordingHub()
    pusher = Pusher(hub)  # type: ignore[arg-type]

    # Act
    await pusher.push_to_client(
        'habari', 7, session_id='s-7', target_lang='sw', audio_end_at=123.0)

    # Assert
    assert len(hub.calls) == 1
    args, kwargs = hub.calls[0]
    assert args[0] == 's-7'
    assert kwargs.get('payload', args[1] if len(args) > 1 else None) == {
        'sequence': 7, 'sentence': 'habari', 'isFinal': True}
    assert kwargs['target_lang'] == 'sw'
    assert kwargs['audio_end_at'] == 123.0


# AC-7 boundary: a push without the value hands None (never a stale value)
async def test_ac7_pusher_without_audio_end_at_hands_none_to_hub():
    # Arrange
    hub = RecordingHub()
    pusher = Pusher(hub)  # type: ignore[arg-type]
    await pusher.push_to_client(
        'first', 1, session_id='s-8', target_lang='sw', audio_end_at=50.0)

    # Act
    await pusher.push_to_client('second', 2, session_id='s-8', target_lang='sw')

    # Assert
    assert len(hub.calls) == 2
    assert hub.calls[0][1]['audio_end_at'] == 50.0
    assert hub.calls[1][1].get('audio_end_at') is None


# ---------- AC-8..AC-13: hub records once per (sentence, language) -----------

# AC-8
async def test_ac8_two_listeners_of_one_language_record_exactly_once():
    # Arrange
    sid = _sid('ac8')
    hub = await _live_hub(sid)
    ws1 = await _listen(hub, sid, 'sw')
    ws2 = await _listen(hub, sid, 'sw')
    count_before = _count('sw')
    sum_before = _sum('sw')
    try:
        # Act
        await hub.broadcast_to_session(
            sid, _payload('habari'), target_lang='sw',
            audio_end_at=time.time() - 3)
        await _drain()

        # Assert
        assert _count('sw') - count_before == 1
        assert 2.5 <= _sum('sw') - sum_before <= 3.5
        assert ws1.sent == ['habari']
        assert ws2.sent == ['habari']
    finally:
        await _teardown(hub)


# AC-8 boundary: language label is the normalized channel code
async def test_ac8_uppercase_target_lang_records_under_normalized_code():
    # Arrange
    sid = _sid('ac8-case')
    hub = await _live_hub(sid)
    ws = await _listen(hub, sid, 'sw')
    count_before = _count('sw')
    upper_before = _count('SW')
    try:
        # Act
        await hub.broadcast_to_session(
            sid, _payload('habari'), target_lang='SW',
            audio_end_at=time.time() - 1)
        await _drain()

        # Assert
        assert _count('sw') - count_before == 1
        assert _count('SW') - upper_before == 0
        assert ws.sent == ['habari']
    finally:
        await _teardown(hub)


# AC-9
async def test_ac9_each_language_records_under_its_own_label():
    # Arrange
    sid = _sid('ac9')
    hub = await _live_hub(sid)
    sw = await _listen(hub, sid, 'sw')
    en = await _listen(hub, sid, 'en-US')
    sw_before = _count('sw')
    en_before = _count('en-US')
    try:
        # Act: sw first, then check en-US is untouched
        await hub.broadcast_to_session(
            sid, _payload('habari'), target_lang='sw',
            audio_end_at=time.time() - 2)
        await _drain()
        en_after_sw = _count('en-US') - en_before

        await hub.broadcast_to_session(
            sid, _payload('hello', 2), target_lang='en-US',
            audio_end_at=time.time() - 2)
        await _drain()

        # Assert
        assert en_after_sw == 0
        assert _count('sw') - sw_before == 1
        assert _count('en-US') - en_before == 1
        assert sw.sent == ['habari']
        assert en.sent == ['hello']
    finally:
        await _teardown(hub)


# AC-10
async def test_ac10_language_without_listener_records_nothing_but_counts_undelivered():
    # Arrange
    sid = _sid('ac10')
    hub = await _live_hub(sid)
    sw = await _listen(hub, sid, 'sw')
    en_before = _count('en-US')
    sw_before = _count('sw')
    undelivered_before = _value(
        CHANNEL_UNDELIVERED, {'sessionId': sid, 'lang': 'en-US'})
    try:
        # Act
        await hub.broadcast_to_session(
            sid, _payload('hello'), target_lang='en-US',
            audio_end_at=time.time() - 2)
        await _drain()

        # Assert
        assert _count('en-US') - en_before == 0
        assert _count('sw') - sw_before == 0
        assert _value(CHANNEL_UNDELIVERED,
                      {'sessionId': sid, 'lang': 'en-US'}) - undelivered_before == 1
        assert sw.sent == []
    finally:
        await _teardown(hub)


# AC-11
async def test_ac11_none_audio_end_records_nothing_and_still_delivers():
    # Arrange
    sid = _sid('ac11')
    hub = await _live_hub(sid)
    ws = await _listen(hub, sid, 'sw')
    count_before = _count('sw')
    try:
        # Act
        await hub.broadcast_to_session(
            sid, _payload('habari'), target_lang='sw', audio_end_at=None)
        await hub.broadcast_to_session(
            sid, _payload('tena', 2), target_lang='sw')
        await _drain()

        # Assert
        assert _count('sw') - count_before == 0
        assert ws.sent == ['habari', 'tena']
    finally:
        await _teardown(hub)


# AC-11 boundary: blank/None sentence and stale session record nothing
async def test_ac11_blank_sentence_and_stale_session_record_nothing():
    # Arrange
    sid = _sid('ac11-skip')
    hub = await _live_hub(sid)
    ws = await _listen(hub, sid, 'sw')
    count_before = _count('sw')
    end = time.time() - 2
    try:
        # Act
        await hub.broadcast_to_session(
            sid, _payload('   '), target_lang='sw', audio_end_at=end)
        await hub.broadcast_to_session(
            sid, {'sequence': 2, 'sentence': None, 'isFinal': True},
            target_lang='sw', audio_end_at=end)
        await hub.broadcast_to_session(
            _sid('ac11-stale'), _payload('habari'), target_lang='sw',
            audio_end_at=end)
        await _drain()

        # Assert
        assert _count('sw') - count_before == 0
        assert ws.sent == []
    finally:
        await _teardown(hub)


# AC-12
async def test_ac12_metric_failure_never_breaks_delivery(monkeypatch):
    # Arrange
    sid = _sid('ac12')
    hub = await _live_hub(sid)
    ws = await _listen(hub, sid, 'sw')

    def _boom(*args, **kwargs):
        raise RuntimeError('registry boom')

    monkeypatch.setattr(metrics._delivery_latency, 'labels', _boom)
    try:
        # Act
        await hub.broadcast_to_session(
            sid, _payload('habari'), target_lang='sw',
            audio_end_at=time.time() - 1)
        await _drain()

        # Assert
        assert ws.sent == ['habari']
    finally:
        await _teardown(hub)


# AC-12 (recorder contract): observe_delivery_latency never raises
def test_ac12_observe_delivery_latency_swallows_metric_errors(monkeypatch):
    # Arrange
    def _boom(*args, **kwargs):
        raise RuntimeError('registry boom')

    monkeypatch.setattr(metrics._delivery_latency, 'labels', _boom)

    # Act / Assert: no exception escapes
    assert metrics.observe_delivery_latency('sw', 1.0) is None


# AC-13
async def test_ac13_future_audio_end_is_recorded_as_zero():
    # Arrange
    sid = _sid('ac13')
    hub = await _live_hub(sid)
    ws = await _listen(hub, sid, 'sw')
    count_before = _count('sw')
    sum_before = _sum('sw')
    low_before = _bucket('sw', '0.5')
    try:
        # Act
        await hub.broadcast_to_session(
            sid, _payload('habari'), target_lang='sw',
            audio_end_at=time.time() + 10)
        await _drain()

        # Assert
        assert _count('sw') - count_before == 1
        assert _sum('sw') - sum_before == 0
        assert _bucket('sw', '0.5') - low_before == 1
        assert ws.sent == ['habari']
    finally:
        await _teardown(hub)


# AC-13 (recorder contract): negative seconds clamp to 0, positive kept as-is
def test_ac13_observe_delivery_latency_clamps_negative_to_zero():
    # Arrange
    lang = 'en-US'
    count_before = _count(lang)
    sum_before = _sum(lang)
    b1_before = _bucket(lang, '1.0')
    b2_before = _bucket(lang, '2.0')

    # Act
    metrics.observe_delivery_latency(lang, -4.0)
    metrics.observe_delivery_latency(lang, 1.5)

    # Assert
    assert _count(lang) - count_before == 2
    assert _sum(lang) - sum_before == pytest.approx(1.5)
    assert _bucket(lang, '1.0') - b1_before == 1
    assert _bucket(lang, '2.0') - b2_before == 2


# ---------- AC-14: registry shape --------------------------------------------

# AC-14
def test_ac14_latency_histogram_is_registered_with_lang_label_and_buckets():
    # Arrange
    families = {m.name: m for m in REGISTRY.collect()}

    # Act
    family = families.get(LATENCY)

    # Assert
    assert family is not None
    assert family.type == 'histogram'
    assert metrics._delivery_latency._labelnames == ('lang',)
    child = metrics._delivery_latency.labels('sw')
    assert child._upper_bounds == [
        0.5, 1.0, 2.0, 3.0, 5.0, 8.0, 13.0, 21.0, 34.0, 60.0, math.inf]


# AC-14
def test_ac14_dashboard_allowlist_includes_latency_bucket_series():
    # Arrange / Act
    names = python_metric_names()

    # Assert
    assert f'{LATENCY}_bucket' in names
    assert f'{LATENCY}_count' in names
    assert f'{LATENCY}_sum' in names
