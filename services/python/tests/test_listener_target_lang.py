"""Per-listener translation language (listener-target-lang DESIGN §6-1).

Real ``WebSocketHub`` + ``SentenceSeparator(listeners=hub)``. DeepL is a fake
(paid external API): it records ``(text, lang, context)`` and returns
``f"[{lang}]{text}"``. The pusher fake records the push and forwards it to the
hub exactly like ``Pusher.push_to_client`` does, so what a socket receives is
the hub's real channel routing. Every test uses its own sessionId because the
prometheus registry is process-global.
"""
import asyncio
import threading
import uuid

import prometheus_client
from prometheus_client import REGISTRY

from src.dto.translationDto import TranslationRequestDto
from src.monitoring import metrics
from src.separator.kss_separator import SentenceSeparator
from src.ws.websocket import WebSocketHub
from tests.test_separator_dedup import A, B, C
from tests.test_separator_pipeline import eventually
from tests.test_ws_blips import FakeRecorder
from tests.test_ws_multi_listener import FakeWS, _drain, _teardown

# --- fakes -------------------------------------------------------------------


class LangTranslator:
    """DeepL stand-in. Called from a worker thread (asyncio.to_thread)."""

    def __init__(self, *, fail_langs=(), block_langs=()) -> None:
        self.calls: list[tuple[str, str, str | None]] = []
        self._calls_lock = threading.Lock()
        self.fail_langs = set(fail_langs)
        self.gates = {lang: threading.Event() for lang in block_langs}
        self.entered = {lang: threading.Event() for lang in block_langs}

    def translate(self, source_text, target_language, context=None):
        with self._calls_lock:
            self.calls.append((source_text, target_language, context))
        if target_language in self.fail_langs:
            raise RuntimeError(f"deepl rejected {target_language}")
        gate = self.gates.get(target_language)
        if gate is not None:
            self.entered[target_language].set()
            # Bounded so a synchronous (loop-blocking) implementation fails
            # the test instead of hanging the run.
            gate.wait(timeout=5)
        return f"[{target_language}]{source_text}"

    def release_all(self) -> None:
        for gate in self.gates.values():
            gate.set()

    def calls_for(self, lang: str) -> list[str]:
        with self._calls_lock:
            return [text for text, l, _ in self.calls if l == lang]

    def langs(self) -> list[str]:
        with self._calls_lock:
            return [l for _, l, _ in self.calls]


class HubPusher:
    """Records every push and forwards it to the hub like the real Pusher."""

    def __init__(self, hub: WebSocketHub) -> None:
        self.hub = hub
        self.pushed: list[dict] = []

    async def push_to_client(self, push_text, sequence, *, source_text=None,
                             session_id=None, segment_id=None, source_lang=None,
                             target_lang=None, confidence=None,
                             audio_end_at=None):
        self.pushed.append({
            "push_text": push_text, "sequence": sequence,
            "source_text": source_text, "session_id": session_id,
            "target_lang": target_lang,
        })
        await self.hub.broadcast_to_session(
            session_id or "",
            payload={"sequence": sequence, "sentence": push_text, "isFinal": True},
            target_lang=target_lang,
        )


# --- helpers -----------------------------------------------------------------


def _sid() -> str:
    return f"ltl-{uuid.uuid4().hex[:10]}"


def _msg(session_id: str, sequence: int, text: str) -> TranslationRequestDto:
    # The DTO's own target_lang must NOT decide the language any more.
    return TranslationRequestDto(
        session_id, 1, sequence, text, "en-US", "ko-KR", 0.9)


async def _listen(hub: WebSocketHub, session_id: str, lang: str | None = None,
                  client_id: str | None = None) -> FakeWS:
    ws = FakeWS()
    kwargs = {}
    if lang is not None:
        kwargs["target_lang"] = lang
    if client_id is not None:
        kwargs["client_id"] = client_id
    await hub.attach(ws, session_id, **kwargs)
    await _drain()
    ws.sent.clear()
    return ws


async def _drop(hub: WebSocketHub, ws: FakeWS, session_id: str) -> None:
    ws.client_disconnect()
    await hub.handle_client_disconnect(session_id, ws, close_code=1006)
    await _drain()


def _make_separator(hub: WebSocketHub, translator: LangTranslator):
    pusher = HubPusher(hub)
    separator = SentenceSeparator(translator, pusher, listeners=hub)
    return separator, pusher


async def _stop(separator: SentenceSeparator, hub: WebSocketHub,
                translator: LangTranslator | None = None) -> None:
    if translator is not None:
        translator.release_all()
    await separator.stop()
    await _teardown(hub)


def _value(name: str, labels: dict | None = None) -> float | None:
    return REGISTRY.get_sample_value(name, labels or {})


def _value0(name: str, labels: dict | None = None) -> float:
    return _value(name, labels) or 0.0


# --- AC-1 --------------------------------------------------------------------


# AC-1: one sentence, two languages -> each socket gets only its own language
async def test_ac1_each_listener_receives_only_its_own_language():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    en = await _listen(hub, sid, "en-US")
    sw = await _listen(hub, sid, "sw-KE")
    translator = LangTranslator()
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 1, "문장 하나"))
        assert await eventually(lambda: en.sent and sw.sent)
        await _drain()

        # Assert
        assert en.sent == ["[en-US]문장 하나"]
        assert sw.sent == ["[sw]문장 하나"]
    finally:
        await _stop(separator, hub)


# --- AC-2 / AC-3 ---------------------------------------------------------------


# AC-2: three sockets of one language -> one DeepL call, three deliveries
async def test_ac2_same_language_sockets_share_one_translation():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    sockets = [await _listen(hub, sid, "en-US") for _ in range(3)]
    translator = LangTranslator()
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 1, "세 명이 듣는 문장"))
        assert await eventually(lambda: all(ws.sent for ws in sockets))
        await asyncio.sleep(0.05)

        # Assert
        assert translator.calls_for("en-US") == ["세 명이 듣는 문장"]
        assert translator.langs() == ["en-US"]
        for ws in sockets:
            assert ws.sent == ["[en-US]세 명이 듣는 문장"]
    finally:
        await _stop(separator, hub)


# AC-3: en-us / EN-US / en-US are one channel and one translation
async def test_ac3_lang_casing_does_not_split_the_channel():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    sockets = [await _listen(hub, sid, lang) for lang in ("en-us", "EN-US", "en-US")]
    translator = LangTranslator()
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 1, "대소문자 문장"))
        assert await eventually(lambda: all(ws.sent for ws in sockets))
        await asyncio.sleep(0.05)

        # Assert
        assert translator.calls == [("대소문자 문장", "en-US", None)]
        for ws in sockets:
            assert ws.sent == ["[en-US]대소문자 문장"]
    finally:
        await _stop(separator, hub)


# --- AC-4 / AC-5 / AC-6 ---------------------------------------------------------


# AC-4: the last listener of a language leaves -> that language is not translated
async def test_ac4_language_without_listeners_is_not_translated():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    en = await _listen(hub, sid, "en-US")
    sw = await _listen(hub, sid, "sw-KE")
    await _drop(hub, sw, sid)
    translator = LangTranslator()
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 1, "떠난 뒤 문장"))
        assert await eventually(lambda: en.sent)
        await asyncio.sleep(0.05)

        # Assert
        assert translator.calls_for("sw") == []
        assert en.sent == ["[en-US]떠난 뒤 문장"]
        assert sw.sent == []
    finally:
        await _stop(separator, hub)


# AC-5 / AC-6: a new language starts from the NEXT sentence; attaching alone
# triggers no translation
async def test_ac5_ac6_new_language_starts_from_next_sentence():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    en = await _listen(hub, sid, "en-US")
    translator = LangTranslator()
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        await separator.offer(_msg(sid, 1, "문장1"))
        assert await eventually(lambda: en.sent == ["[en-US]문장1"])
        await asyncio.sleep(0.05)
        calls_before_attach = len(translator.calls)

        # Act (AC-6): a French listener joins between sentences
        fr = await _listen(hub, sid, "fr-FR")
        await asyncio.sleep(0.05)

        # Assert (AC-6): no retroactive translation of sentence 1
        assert len(translator.calls) == calls_before_attach

        # Act (AC-5)
        await separator.offer(_msg(sid, 2, "문장2"))
        assert await eventually(lambda: fr.sent and len(en.sent) == 2)
        await asyncio.sleep(0.05)

        # Assert (AC-5)
        assert translator.calls_for("fr") == ["문장2"]
        assert fr.sent == ["[fr]문장2"]
        assert en.sent == ["[en-US]문장1", "[en-US]문장2"]
    finally:
        await _stop(separator, hub)


# --- AC-7 --------------------------------------------------------------------


# AC-7: live session with zero sockets -> no DeepL, no push, undelivered +1
async def test_ac7_no_listener_means_no_translation_and_undelivered():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    translator = LangTranslator()
    separator, pusher = _make_separator(hub, translator)
    before = _value0("neemba_hub_undelivered_total", {"sessionId": sid})
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 1, "아무도 안 듣는 문장"))
        assert await eventually(
            lambda: _value0("neemba_hub_undelivered_total", {"sessionId": sid})
            == before + 1.0)
        await asyncio.sleep(0.1)

        # Assert
        assert translator.calls == []
        assert pusher.pushed == []
        assert _value("neemba_hub_undelivered_total", {"sessionId": sid}) == before + 1.0
    finally:
        await _stop(separator, hub)


# --- AC-8 --------------------------------------------------------------------


# AC-8: DeepL failing for one language does not touch the other language
async def test_ac8_one_language_failure_is_isolated():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    en = await _listen(hub, sid, "en-US")
    sw = await _listen(hub, sid, "sw-KE")
    translator = LangTranslator(fail_langs={"sw"})
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 1, "문장1"))
        await separator.offer(_msg(sid, 2, "문장2"))
        assert await eventually(lambda: len(en.sent) == 2)
        await asyncio.sleep(0.1)

        # Assert
        assert en.sent == ["[en-US]문장1", "[en-US]문장2"]
        assert sw.sent == []
        assert translator.calls_for("sw") == ["문장1", "문장2"]
    finally:
        await _stop(separator, hub)


# --- AC-9 / AC-10 / AC-11 ---------------------------------------------------------


# AC-9: socket without a lang query listens in en-US
async def test_ac9_socket_without_lang_receives_en_us():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    ws = await _listen(hub, sid)
    translator = LangTranslator()
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 1, "기본 언어 문장"))
        assert await eventually(lambda: ws.sent)
        await asyncio.sleep(0.05)

        # Assert
        assert ws.sent == ["[en-US]기본 언어 문장"]
        assert translator.langs() == ["en-US"]
    finally:
        await _stop(separator, hub)


# AC-10: the session's start targetLang no longer picks the listener channel
async def test_ac10_session_target_lang_is_ignored_for_listener_channel():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid, "sw-KE")
    ws = await _listen(hub, sid)
    translator = LangTranslator()
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 1, "세션 언어 무시 문장"))
        assert await eventually(lambda: ws.sent)
        await asyncio.sleep(0.05)

        # Assert
        assert ws.sent == ["[en-US]세션 언어 무시 문장"]
        assert [l for l in translator.langs() if l != "en-US"] == []
    finally:
        await _stop(separator, hub)


# AC-11: unusable lang -> en-US and exactly one fallback log line
async def test_ac11_unusable_lang_falls_back_to_en_us_with_one_log_line(capsys):
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    capsys.readouterr()
    ws = await _listen(hub, sid, "xx-YY")
    translator = LangTranslator()
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 1, "모르는 언어 문장"))
        assert await eventually(lambda: ws.sent)
        await asyncio.sleep(0.05)
        out = capsys.readouterr().out

        # Assert
        assert ws.sent == ["[en-US]모르는 언어 문장"]
        fallback_lines = [
            line for line in out.splitlines()
            if "requested=" in line and "'xx-YY'" in line and "en-US" in line
        ]
        assert len(fallback_lines) == 1, out
    finally:
        await _stop(separator, hub)


# --- AC-13 -------------------------------------------------------------------


# AC-13: one sentence, two languages -> two pushes sharing sequence and source
async def test_ac13_each_language_is_pushed_once_with_same_sequence():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    en = await _listen(hub, sid, "en-US")
    sw = await _listen(hub, sid, "sw-KE")
    translator = LangTranslator()
    separator, pusher = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 7, "저장될 문장"))
        assert await eventually(lambda: len(pusher.pushed) == 2)
        await asyncio.sleep(0.05)

        # Assert
        assert len(pusher.pushed) == 2
        assert {p["target_lang"] for p in pusher.pushed} == {"en-US", "sw"}
        assert [p["sequence"] for p in pusher.pushed] == [7, 7]
        assert [p["source_text"] for p in pusher.pushed] == ["저장될 문장", "저장될 문장"]
        assert {p["push_text"] for p in pusher.pushed} == {"[en-US]저장될 문장", "[sw]저장될 문장"}
        assert en.sent == ["[en-US]저장될 문장"]
        assert sw.sent == ["[sw]저장될 문장"]
    finally:
        await _stop(separator, hub)


# --- AC-14 -------------------------------------------------------------------


# AC-14: a stuck language never delays another language; order is kept per lane
async def test_ac14_blocked_language_does_not_delay_other_language():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    en = await _listen(hub, sid, "en-US")
    sw = await _listen(hub, sid, "sw-KE")
    translator = LangTranslator(block_langs={"sw"})
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 1, "문장1"))
        await separator.offer(_msg(sid, 2, "문장2"))

        # Assert: en finishes while sw is still stuck in DeepL
        assert await eventually(lambda: len(en.sent) == 2, timeout=2.0)
        assert not translator.gates["sw"].is_set()
        assert en.sent == ["[en-US]문장1", "[en-US]문장2"]
        assert sw.sent == []

        # Act: DeepL answers for sw
        translator.release_all()

        # Assert: sw catches up in order
        assert await eventually(lambda: len(sw.sent) == 2, timeout=3.0)
        assert sw.sent == ["[sw]문장1", "[sw]문장2"]
    finally:
        await _stop(separator, hub, translator)


# --- AC-15 / AC-16 ---------------------------------------------------------------


# AC-15: no single-channel fallback — a ja broadcast never reaches en sockets
async def test_ac15_broadcast_to_unheard_language_is_not_rerouted():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    en = await _listen(hub, sid, "en-US")
    before = _value0("neemba_hub_undelivered_total", {"sessionId": sid})
    try:
        # Act
        await hub.broadcast_to_session(sid, {"sentence": "ja 문장"}, target_lang="ja")
        await _drain()

        # Assert
        assert en.sent == []
        assert _value("neemba_hub_undelivered_total", {"sessionId": sid}) == before + 1.0
    finally:
        await _teardown(hub)


# AC-16: listening_langs = sorted distinct canonical codes of connected sockets
async def test_ac16_listening_langs_reports_connected_canonical_codes():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    await _listen(hub, sid, "en-US")
    ja = await _listen(hub, sid, "ja-JP")
    await _listen(hub, sid, "en-us")
    try:
        # Act
        both = hub.listening_langs(sid)
        not_live = hub.listening_langs(f"{sid}-not-live")
        ja.client_disconnect()  # dead but not yet dropped from the roster
        after_dead = hub.listening_langs(sid)
        await hub.detach(sid)
        after_detach = hub.listening_langs(sid)

        # Assert
        assert both == ["en-US", "ja"]
        assert not_live == []
        assert after_dead == ["en-US"]
        assert after_detach == []
    finally:
        await _teardown(hub)


# --- AC-17 -------------------------------------------------------------------


# AC-17: stop() returns promptly even while a lane is stuck in DeepL
async def test_ac17_stop_returns_while_a_lane_is_blocked():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    await _listen(hub, sid, "sw-KE")
    translator = LangTranslator(block_langs={"sw"})
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        await separator.offer(_msg(sid, 1, "막힌 문장"))
        assert await eventually(lambda: translator.entered["sw"].is_set(), timeout=2.0)

        # Act
        await asyncio.wait_for(separator.stop(), timeout=1.0)

        # Assert
        assert separator._lanes == {}
    finally:
        translator.release_all()
        await separator.stop()
        await _teardown(hub)


# --- AC-18 / AC-19 / AC-20 (D-9 loss rule) -----------------------------------------


# AC-18: sentences in a language nobody hears still count as the dropped
# listener's loss (D-9 ①)
async def test_ac18_unheard_language_sentences_count_as_lost():
    # Arrange
    sid = _sid()
    rec = FakeRecorder()
    hub = WebSocketHub(blip_recorder=rec)
    await hub.register_session(sid)
    en = await _listen(hub, sid, "en-US", client_id="dev-x")
    sw = await _listen(hub, sid, "sw-KE", client_id="dev-y")
    await _drop(hub, en, sid)
    translator = LangTranslator()
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 1, "문장1"))
        await separator.offer(_msg(sid, 2, "문장2"))
        assert await eventually(lambda: len(sw.sent) == 2)
        await asyncio.sleep(0.05)
        await _listen(hub, sid, "en-US", client_id="dev-x")
        await _drain()

        # Assert
        assert translator.calls_for("en-US") == []
        assert sw.sent == ["[sw]문장1", "[sw]문장2"]
        assert rec.reconnects == [{"blip_id": 1, "flushed_count": 0, "lost_count": 2}]
    finally:
        await _stop(separator, hub)


# AC-19: a sentence another same-language listener received is still lost for
# the dropped one; per-language blips do not cross (D-9 ①②, round 3 D:358)
async def test_ac19_received_by_same_language_peer_still_counts_as_lost():
    # Arrange
    sid = _sid()
    rec = FakeRecorder()
    hub = WebSocketHub(blip_recorder=rec)
    await hub.register_session(sid)
    en_x = await _listen(hub, sid, "en-US", client_id="dev-x")
    en_z = await _listen(hub, sid, "en-US", client_id="dev-z")
    sw_y = await _listen(hub, sid, "sw-KE", client_id="dev-y")
    translator = LangTranslator()
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act 1: dev-x drops, dev-z keeps receiving en
        await _drop(hub, en_x, sid)
        await separator.offer(_msg(sid, 1, "문장1"))
        assert await eventually(lambda: en_z.sent and sw_y.sent)
        await asyncio.sleep(0.05)
        en_x2 = await _listen(hub, sid, "en-US", client_id="dev-x")
        await _drain()

        # Assert 1
        assert en_z.sent == ["[en-US]문장1"]
        assert rec.reconnects == [{"blip_id": 1, "flushed_count": 0, "lost_count": 1}]

        # Act 2: the only sw listener drops; sw is now unheard
        await _drop(hub, sw_y, sid)
        await separator.offer(_msg(sid, 2, "문장2"))
        assert await eventually(lambda: en_z.sent[-1:] == ["[en-US]문장2"]
                                and en_x2.sent == ["[en-US]문장2"])
        await asyncio.sleep(0.05)
        await _listen(hub, sid, "sw-KE", client_id="dev-y")
        await _drain()

        # Assert 2: dev-y lost 1; dev-x's closed record is untouched
        assert translator.calls_for("sw") == ["문장1"]
        assert rec.reconnects == [
            {"blip_id": 1, "flushed_count": 0, "lost_count": 1},
            {"blip_id": 2, "flushed_count": 0, "lost_count": 1},
        ]
    finally:
        await _stop(separator, hub)


# AC-20: a broadcast in another language is not this blip's loss (D-9 ②)
async def test_ac20_other_language_broadcast_is_not_counted_as_lost():
    # Arrange
    sid = _sid()
    rec = FakeRecorder()
    hub = WebSocketHub(blip_recorder=rec)
    await hub.register_session(sid)
    en = await _listen(hub, sid, "en-US", client_id="dev-x")
    sw = await _listen(hub, sid, "sw-KE", client_id="dev-y")
    await _drop(hub, en, sid)
    try:
        # Act
        await hub.broadcast_to_session(sid, {"sentence": "m1"}, target_lang="sw")
        await _drain()
        await hub.broadcast_to_session(sid, {"sentence": "m2"}, target_lang="en-US")
        await _drain()
        await _listen(hub, sid, "en-US", client_id="dev-x")
        await _drain()

        # Assert
        assert sw.sent == ["m1"]
        assert rec.reconnects == [{"blip_id": 1, "flushed_count": 0, "lost_count": 1}]
    finally:
        await _teardown(hub)


# D-9 ① in isolation: note_sentence counts only blips whose language is unheard
async def test_note_sentence_counts_only_blips_outside_heard_langs():
    # Arrange
    sid = _sid()
    rec = FakeRecorder()
    hub = WebSocketHub(blip_recorder=rec)
    await hub.register_session(sid)
    en = await _listen(hub, sid, "en-US", client_id="dev-x")
    await _drop(hub, en, sid)
    before = _value0("neemba_hub_undelivered_total", {"sessionId": sid})
    try:
        # Act
        await hub.note_sentence(sid, ["sw"])        # en unheard -> +1
        await hub.note_sentence(sid, ["en-US"])     # en heard  -> +0 (broadcast counts it)
        await hub.note_sentence(sid, [])            # nobody    -> +1, undelivered +1
        await _listen(hub, sid, "en-US", client_id="dev-x")
        await _drain()

        # Assert
        assert rec.reconnects == [{"blip_id": 1, "flushed_count": 0, "lost_count": 2}]
        assert _value("neemba_hub_undelivered_total", {"sessionId": sid}) == before + 1.0
    finally:
        await _teardown(hub)


# Boundary: note_sentence on a session that is not live counts nothing
async def test_note_sentence_on_stale_session_counts_nothing():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()

    # Act
    await hub.note_sentence(sid, [])

    # Assert
    assert _value("neemba_hub_undelivered_total", {"sessionId": sid}) is None


# --- AC-21 / AC-22 / AC-23 (channel metrics) ---------------------------------------


# AC-21: per-channel listener gauge follows attach/drop and is removed on detach
async def test_ac21_channel_listener_gauge_tracks_each_language():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    en_labels = {"sessionId": sid, "lang": "en-US"}
    sw_labels = {"sessionId": sid, "lang": "sw"}
    try:
        # Act 1
        await _listen(hub, sid, "en-US")
        sw1 = await _listen(hub, sid, "sw-KE")
        await _listen(hub, sid, "sw")

        # Assert 1
        assert _value("neemba_hub_channel_listeners", en_labels) == 1.0
        assert _value("neemba_hub_channel_listeners", sw_labels) == 2.0
        # the channel undelivered counter is seeded with the gauge
        assert _value("neemba_hub_channel_undelivered_total", sw_labels) == 0.0

        # Act 2
        await _drop(hub, sw1, sid)

        # Assert 2
        assert _value("neemba_hub_channel_listeners", sw_labels) == 1.0
        assert _value("neemba_hub_channel_listeners", en_labels) == 1.0

        # Act 3
        await hub.detach(sid)

        # Assert 3
        assert _value("neemba_hub_channel_listeners", en_labels) is None
        assert _value("neemba_hub_channel_listeners", sw_labels) is None
        assert _value("neemba_hub_channel_undelivered_total", en_labels) is None
        assert _value("neemba_hub_channel_undelivered_total", sw_labels) is None
    finally:
        await _teardown(hub)


# Boundary: the last socket of a channel leaving sets 0, it does not delete
async def test_channel_listener_gauge_drops_to_zero_not_removed():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    labels = {"sessionId": sid, "lang": "ja"}
    ja = await _listen(hub, sid, "ja-JP")
    try:
        # Act
        await _drop(hub, ja, sid)

        # Assert
        assert _value("neemba_hub_channel_listeners", labels) == 0.0
    finally:
        await _teardown(hub)


# AC-22: an unheard-language translation counts per channel and per session
async def test_ac22_channel_undelivered_counts_the_missing_language():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    en = await _listen(hub, sid, "en-US")
    sw_labels = {"sessionId": sid, "lang": "sw"}
    en_labels = {"sessionId": sid, "lang": "en-US"}
    sw_before = _value0("neemba_hub_channel_undelivered_total", sw_labels)
    session_before = _value0("neemba_hub_undelivered_total", {"sessionId": sid})
    try:
        # Act
        await hub.broadcast_to_session(sid, {"sentence": "sw 문장"}, target_lang="sw")
        await _drain()

        # Assert
        assert en.sent == []
        assert _value("neemba_hub_channel_undelivered_total", sw_labels) == sw_before + 1.0
        assert _value("neemba_hub_undelivered_total", {"sessionId": sid}) == session_before + 1.0
        assert _value("neemba_hub_channel_undelivered_total", en_labels) == 0.0
    finally:
        await _teardown(hub)


class FailingSendWS(FakeWS):
    """Send raises while both socket states stay CONNECTED (transient failure)."""

    async def send_text(self, text: str) -> None:
        raise RuntimeError("transient send failure")


# AC-23: a send failure is counted by language and still in the unlabelled counter
async def test_ac23_send_failure_is_counted_by_language():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    ws = FailingSendWS()
    await hub.attach(ws, sid, target_lang="sw-KE")
    await _drain()
    sw_before = _value0("neemba_hub_channel_send_failed_total", {"lang": "sw"})
    plain_before = _value0("neemba_hub_send_failed_total")
    try:
        # Act
        await hub.broadcast_to_session(sid, {"sentence": "실패할 문장"}, target_lang="sw")
        await _drain()

        # Assert
        assert _value("neemba_hub_channel_send_failed_total", {"lang": "sw"}) == sw_before + 1.0
        assert _value("neemba_hub_send_failed_total") == plain_before + 1.0
    finally:
        await _teardown(hub)


# AC-23: the no-argument form (monitor-compatible) only bumps the unlabelled counter
def test_ac23_record_send_failed_without_lang_bumps_only_unlabelled():
    # Arrange
    sw_before = _value0("neemba_hub_channel_send_failed_total", {"lang": "sw"})
    plain_before = _value0("neemba_hub_send_failed_total")

    # Act
    metrics.record_send_failed()
    metrics.record_send_failed(lang="sw")

    # Assert
    assert _value("neemba_hub_send_failed_total") == plain_before + 2.0
    assert _value("neemba_hub_channel_send_failed_total", {"lang": "sw"}) == sw_before + 1.0


# --- AC-25 -------------------------------------------------------------------


# AC-25: existing session series keep their shape (no lang label)
async def test_ac25_existing_session_series_have_no_lang_label():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    await _listen(hub, sid, "en-US")
    await _listen(hub, sid, "sw-KE")
    try:
        # Act
        listeners = _value("neemba_hub_session_listeners", {"sessionId": sid})
        exposition = prometheus_client.generate_latest().decode()
        legacy_lines = [
            line for line in exposition.splitlines()
            if line.startswith(("neemba_hub_session_listeners{",
                                "neemba_hub_undelivered_total{"))
        ]

        # Assert
        assert listeners == 2.0
        assert any(f'sessionId="{sid}"' in line for line in legacy_lines)
        assert [line for line in legacy_lines if "lang=" in line] == []
    finally:
        await _teardown(hub)


# --- boundaries beyond the AC list ---------------------------------------------


# D-8: each language lane gets the same context (previous source sentences)
async def test_context_is_the_same_for_every_language_lane():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    en = await _listen(hub, sid, "en-US")
    sw = await _listen(hub, sid, "sw-KE")
    translator = LangTranslator()
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 1, "앞 문장"))
        await separator.offer(_msg(sid, 2, "뒤 문장"))
        assert await eventually(lambda: len(en.sent) == 2 and len(sw.sent) == 2)

        # Assert
        assert sorted(translator.calls) == sorted([
            ("앞 문장", "en-US", None),
            ("앞 문장", "sw", None),
            ("뒤 문장", "en-US", "앞 문장"),
            ("뒤 문장", "sw", "앞 문장"),
        ])
    finally:
        await _stop(separator, hub)


# D-3: an idle lane removes itself from the lane table
async def test_drained_lane_is_removed():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    en = await _listen(hub, sid, "en-US")
    translator = LangTranslator()
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 1, "한 문장"))
        assert await eventually(lambda: en.sent)

        # Assert
        assert await eventually(lambda: separator._lanes == {}, timeout=1.0)
    finally:
        await _stop(separator, hub)


# Boundary: the replay guard still runs before any lane (one drop = no DeepL)
async def test_replay_guard_still_drops_before_translation():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    await hub.register_session(sid)
    en = await _listen(hub, sid, "en-US")
    translator = LangTranslator()
    separator, _ = _make_separator(hub, translator)
    await separator.start()
    try:
        for sequence, text in enumerate([A, B, C], start=1):
            await separator.offer(_msg(sid, sequence, text))
        assert await eventually(lambda: len(en.sent) == 3)

        # Act: the same span replayed under fresh sequences
        for sequence, text in enumerate([A, B, C], start=10):
            await separator.offer(_msg(sid, sequence, text))
        await asyncio.sleep(0.3)

        # Assert: A is republished once, B and C are dropped untranslated
        assert translator.calls_for("en-US") == [A, B, C, A]
        assert len(en.sent) == 4
    finally:
        await _stop(separator, hub)


# Boundary: sentences of a session that is not live are neither translated nor
# counted as undelivered
async def test_sentence_for_non_live_session_is_not_translated():
    # Arrange
    sid = _sid()
    hub = WebSocketHub()
    translator = LangTranslator()
    separator, pusher = _make_separator(hub, translator)
    await separator.start()
    try:
        # Act
        await separator.offer(_msg(sid, 1, "끝난 세션 문장"))
        await asyncio.sleep(0.2)

        # Assert
        assert translator.calls == []
        assert pusher.pushed == []
        assert _value("neemba_hub_undelivered_total", {"sessionId": sid}) is None
    finally:
        await _stop(separator, hub)
