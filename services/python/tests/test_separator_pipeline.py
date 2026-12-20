"""P0 #3 + P1 #7 regression suite for the sentence-separation pipeline.

Reproduces, deterministically and without NATS/DeepL:
- silent task death: one translator/nak exception permanently stops
  ``_push_loop`` / the consumer handler with no log and a healthy ``/health``.

The splitter race and splitter-exception cases were removed with KSS itself
(sentence-boundary-latch): node now sends one confirmed sentence per message,
so the separator has no buffer to race on and no splitter to fail.
"""
import asyncio

from src.consumer.consumer import TranscriptConsumer
from src.dto.translationDto import TranslationRequestDto
from src.separator.kss_separator import SentenceSeparator


class FakePusher:
    def __init__(self) -> None:
        self.pushed: list[tuple[str | None, object]] = []

    async def push_to_client(self, push_text, sequence, *, source_text=None,
                             session_id=None, segment_id=None, source_lang=None,
                             target_lang=None, confidence=None,
                             audio_end_at=None):
        self.pushed.append((source_text, push_text))

    def sources(self) -> list[str | None]:
        return [source for source, _ in self.pushed]


class FakeTranslator:
    def translate(self, source_text, target_language, context=None):
        return f'EN::{source_text}'


class FlakyTranslator:
    """Raises on the first call only — models a transient DeepL failure."""

    def __init__(self) -> None:
        self.calls = 0

    def translate(self, source_text, target_language, context=None):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError('deepl boom')
        return f'EN::{source_text}'


def make_separator(translator=None, pusher=None) -> SentenceSeparator:
    return SentenceSeparator(
        translator or FakeTranslator(), pusher or FakePusher())


def dto(text: str, sequence: int) -> TranslationRequestDto:
    return TranslationRequestDto(
        'session-1', 1, sequence, text, 'en-US', 'ko-KR', 0.9)


async def eventually(predicate, timeout: float = 3.0) -> bool:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


async def test_push_loop_survives_translator_exception():
    pusher = FakePusher()
    translator = FlakyTranslator()
    separator = make_separator(translator=translator, pusher=pusher)
    await separator.start()
    try:
        await separator.offer(dto('하나입니다.', 1))
        assert await eventually(lambda: translator.calls >= 1)

        # First sentence is dropped (logged), but the loop must keep running.
        await separator.offer(dto('둘입니다.', 2))
        assert await eventually(lambda: len(pusher.pushed) == 1)
        assert pusher.sources() == ['둘입니다.']
    finally:
        await separator.stop()


class FailingSeparator:
    async def start(self) -> None: ...
    async def stop(self) -> None: ...

    async def offer(self, event) -> None:
        raise RuntimeError('offer boom')


class FakeMsg:
    def __init__(self, data: bytes, nak_raises: bool = False) -> None:
        self.data = data
        self.acked = False
        self.naked = False
        self.termed = False
        self._nak_raises = nak_raises

    async def ack(self) -> None:
        self.acked = True

    async def nak(self) -> None:
        if self._nak_raises:
            raise RuntimeError('nak failed: connection lost')
        self.naked = True

    async def term(self) -> None:
        self.termed = True


VALID_PAYLOAD = (b'{"sessionId": "s", "segmentId": 1, "sequence": 1, '
                 b'"transcriptText": "t", "targetLanguage": "en-US", '
                 b'"sourceLanguage": "ko-KR"}')


def make_consumer() -> TranscriptConsumer:
    return TranscriptConsumer(
        'nats://unused', 'subject', 'stream', 'durable',
        separator=FailingSeparator())


async def test_handle_message_naks_when_offer_fails():
    # Parseable message whose processing fails → nak so the broker retries.
    # (Unparseable messages are termed instead — see test_consumer_dedup.py.)
    consumer = make_consumer()
    message = FakeMsg(VALID_PAYLOAD)

    await consumer._handle_message(message)

    assert message.naked and not message.acked and not message.termed


async def test_handle_message_survives_nak_failure():
    consumer = make_consumer()
    message = FakeMsg(VALID_PAYLOAD, nak_raises=True)

    # A nak failing mid-outage must not propagate — an escaped exception here
    # kills the consumer task for good (silent, /health stays 200).
    await consumer._handle_message(message)

    assert not message.acked
