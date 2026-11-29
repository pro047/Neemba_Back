"""Same-device reattach probes the old socket before replacing it
(docs/prd/listener-replace-probe.md, .pipeline DESIGN §5).

- A same client_id attach while the old socket is still listed no longer
  retires it at once. The hub pings the old socket and waits up to
  _REPLACE_PROBE_TIMEOUT_SECONDS for any frame (on_pong).
  - answered -> both stay, the new socket gets a plain "접속" alert
  - silent / ping failed / dropped meanwhile -> old is retired with a
    detected_by="replaced" blip that the new socket closes ("복귀"), no drop alert
- Alerts for the new socket are held until that judgement.
- Device ids in alert text are reduced to [A-Za-z0-9-] and the webhook body
  carries allowed_mentions={"parse": []}.

FakeWS / FakeRecorder / RecordingSink follow test_listener_exact_match.py:31-129,
kept local for test independence.
"""
import asyncio
import contextlib
import json

import httpx
from prometheus_client import REGISTRY
from starlette.websockets import WebSocketState

import src.ws.websocket as websocket_mod
from src.ws.listener_alert import (
    DiscordListenerAlerter,
    format_attach,
    format_drop,
    format_reconnect,
    short_id,
)
from src.ws.websocket import WebSocketHub

DROP_PREFIXES = ("🔴", "🟠", "⚪")
DEV_X = "devxxxxx-0001-aaaa"
DEV_Y = "devyyyyy-0002-bbbb"
PING = "{'type': 'ping'}"
WEBHOOK = "https://discord.test/api/webhooks/1/secret-token-value"


# --- fakes -------------------------------------------------------------------


class FakeWS:
    def __init__(self) -> None:
        self.client_state = WebSocketState.CONNECTED
        self.application_state = WebSocketState.CONNECTING
        self.sent: list[str] = []
        self.close_codes: list[int] = []

    async def accept(self) -> None:
        self.application_state = WebSocketState.CONNECTED

    async def send_text(self, text: str) -> None:
        if (
            self.client_state != WebSocketState.CONNECTED
            or self.application_state != WebSocketState.CONNECTED
        ):
            raise RuntimeError("send after close")
        self.sent.append(text)

    async def send_json(self, data) -> None:
        await self.send_text(str(data))

    async def close(self, code: int = 1000) -> None:
        self.close_codes.append(code)
        self.application_state = WebSocketState.DISCONNECTED

    def client_disconnect(self) -> None:
        self.client_state = WebSocketState.DISCONNECTED


class FakeRecorder:
    """WsBlipRecorder stand-in that records every call's arguments."""

    def __init__(self) -> None:
        self._next_id = 0
        self.disconnects: list[dict] = []
        self.reconnects: list[dict] = []
        self.abandons: list[dict] = []

    async def record_disconnect(self, session_id, *, client_id=None,
                                close_code=None, close_reason=None,
                                detected_by):
        self._next_id += 1
        self.disconnects.append({
            "id": self._next_id,
            "session_id": session_id,
            "client_id": client_id,
            "close_code": close_code,
            "close_reason": close_reason,
            "detected_by": detected_by,
        })
        return self._next_id

    async def record_reconnect(self, blip_id, *, flushed_count, lost_count):
        self.reconnects.append({"blip_id": blip_id, "lost_count": lost_count})

    async def record_abandon(self, blip_id, *, lost_count):
        self.abandons.append({"blip_id": blip_id, "lost_count": lost_count})


class RecordingSink:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def notify(self, text: str) -> None:
        self.texts.append(text)


# --- helpers -----------------------------------------------------------------


async def _drain(n: int = 30) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


async def _wait_probe() -> None:
    # Longer than the shortened probe timeout (0.05s) plus the judgement.
    await asyncio.sleep(0.2)
    await _drain()


def _short_probe(monkeypatch) -> None:
    monkeypatch.setattr(websocket_mod, "_REPLACE_PROBE_TIMEOUT_SECONDS", 0.05)


async def _attach(hub: WebSocketHub, ws, session_id: str, **kwargs):
    await hub.register_session(session_id, kwargs.get("target_lang"))
    return await hub.attach(ws, session_id, **kwargs)


async def _teardown(hub: WebSocketHub) -> None:
    tasks = [c.keepalive_task for c in list(hub._conns.values())]
    tasks += list(hub._tasks)
    for task in tasks:
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


def _drops(texts: list[str]) -> list[str]:
    return [t for t in texts if t.startswith(DROP_PREFIXES)]


def _new_hub():
    rec, sink = FakeRecorder(), RecordingSink()
    return WebSocketHub(blip_recorder=rec, alert_sink=sink), rec, sink


async def _two_same_device(hub: WebSocketHub, session_id: str = "s1"):
    """X1 attached, then X2 with the same client_id while X1 is still listed."""
    ws1, ws2 = FakeWS(), FakeWS()
    await _attach(hub, ws1, session_id, client_id=DEV_X)
    await _drain()
    await _attach(hub, ws2, session_id, client_id=DEV_X)
    await _drain()
    return ws1, ws2


# --- AC-31 -------------------------------------------------------------------


# AC-31
async def test_ac31_old_socket_that_answers_probe_is_kept_and_new_gets_attach(
        monkeypatch):
    # Arrange
    _short_probe(monkeypatch)
    hub, rec, sink = _new_hub()
    ws1, ws2 = await _two_same_device(hub)
    # Act
    await hub.on_pong(ws1)
    await _wait_probe()
    # Assert
    assert ws1 in hub._conns
    assert ws2 in hub._conns
    assert ws1.close_codes == []
    assert rec.disconnects == []
    assert rec.reconnects == []
    assert len(sink.texts) == 2
    assert sink.texts[0].startswith("🟢 청취자 접속")
    assert "현재 1명" in sink.texts[0]
    assert sink.texts[1].startswith("🟢 청취자 접속")
    assert "현재 2명" in sink.texts[1]
    assert _drops(sink.texts) == []
    assert hub._conns[ws1].probe is None
    await _teardown(hub)


# AC-31 (boundary): a kept old socket stays in the channel and keeps receiving
async def test_ac31_kept_old_socket_still_receives_broadcasts(monkeypatch):
    # Arrange
    _short_probe(monkeypatch)
    hub, rec, sink = _new_hub()
    ws1, ws2 = await _two_same_device(hub)
    await hub.on_pong(ws1)
    await _wait_probe()
    # Act
    await hub.broadcast_to_session("s1", {"sentence": "m2"})
    await _drain()
    # Assert
    assert "m2" in ws1.sent
    assert "m2" in ws2.sent
    assert hub.listener_count() == 2
    await _teardown(hub)


# AC-31 (boundary): once judged alive, a later real loss is a normal drop again
async def test_ac31_later_loss_of_kept_socket_sends_normal_drop_alert(
        monkeypatch):
    # Arrange
    _short_probe(monkeypatch)
    hub, rec, sink = _new_hub()
    ws1, ws2 = await _two_same_device(hub)
    await hub.on_pong(ws1)
    await _wait_probe()
    # Act
    ws1.client_disconnect()
    await hub.handle_client_disconnect("s1", ws1, close_code=1006)
    await _drain()
    # Assert
    assert len(_drops(sink.texts)) == 1
    assert sink.texts[-1].startswith("🔴")
    assert len(rec.disconnects) == 1
    assert rec.disconnects[0]["detected_by"] == "client_disconnect"
    assert rec.disconnects[0]["close_code"] == 1006
    await _teardown(hub)


# AC-31 (boundary): the new socket's own frame is not the old socket's answer
async def test_ac31_pong_from_new_socket_does_not_keep_silent_old_socket(
        monkeypatch):
    # Arrange
    _short_probe(monkeypatch)
    hub, rec, sink = _new_hub()
    ws1, ws2 = await _two_same_device(hub)
    # Act
    await hub.on_pong(ws2)
    await _wait_probe()
    # Assert
    assert ws1 not in hub._conns
    assert ws1.close_codes == [1000]
    assert sink.texts[-1].startswith("🟢 복귀")
    await _teardown(hub)


# --- AC-32 -------------------------------------------------------------------


# AC-32
async def test_ac32_silent_old_socket_is_retired_after_probe_timeout(
        monkeypatch):
    # Arrange
    _short_probe(monkeypatch)
    hub, rec, sink = _new_hub()
    # Act
    ws1, ws2 = await _two_same_device(hub)
    await _wait_probe()
    # Assert
    assert PING in ws1.sent
    assert ws1.close_codes == [1000]
    assert ws1 not in hub._conns
    assert ws2 in hub._conns
    assert rec.disconnects == [{
        "id": 1,
        "session_id": "s1",
        "client_id": DEV_X,
        "close_code": None,
        "close_reason": None,
        "detected_by": "replaced",
    }]
    assert rec.reconnects == [{"blip_id": 1, "lost_count": 0}]
    assert len(sink.texts) == 2
    assert sink.texts[1].startswith("🟢 복귀")
    assert "현재 1명" in sink.texts[1]
    assert _drops(sink.texts) == []
    assert hub.listener_count() == 1
    await _teardown(hub)


# AC-32 (boundary): late notices for the retired socket stay silent
async def test_ac32_late_notices_after_retirement_send_no_drop_alert(
        monkeypatch):
    # Arrange
    _short_probe(monkeypatch)
    hub, rec, sink = _new_hub()
    ws1, ws2 = await _two_same_device(hub)
    conn1 = hub._conns[ws1]
    await _wait_probe()
    # Act
    ws1.client_disconnect()
    await hub.handle_client_disconnect("s1", ws1, close_code=1006)
    await hub._drop_conn(conn1, detected_by="keepalive_timeout")
    await _drain()
    # Assert
    assert _drops(sink.texts) == []
    assert len(rec.disconnects) == 1
    assert len(sink.texts) == 2
    assert ws2 in hub._conns
    await _teardown(hub)


# AC-32 (boundary): only the same device is probed; other devices get no ping
async def test_ac32_other_device_is_not_probed_or_retired(monkeypatch):
    # Arrange
    _short_probe(monkeypatch)
    hub, rec, sink = _new_hub()
    ws_y = FakeWS()
    await _attach(hub, ws_y, "s1", client_id=DEV_Y)
    # Act
    ws1, ws2 = await _two_same_device(hub)
    await _wait_probe()
    # Assert
    assert PING not in ws_y.sent
    assert ws_y in hub._conns
    assert ws_y.close_codes == []
    assert [d["client_id"] for d in rec.disconnects] == [DEV_X]
    assert "현재 2명" in sink.texts[-1]
    await _teardown(hub)


# AC-32 (boundary): attaches without client_id never probe anyone
async def test_ac32_attach_without_client_id_sends_no_probe_ping():
    # Arrange
    hub, rec, sink = _new_hub()
    ws1, ws2 = FakeWS(), FakeWS()
    await _attach(hub, ws1, "s1")
    # Act
    await _attach(hub, ws2, "s1")
    await _drain()
    # Assert
    assert ws1.sent == []
    assert len(sink.texts) == 2
    assert all(t.startswith("🟢 청취자 접속") for t in sink.texts)
    await _teardown(hub)


# --- AC-33 -------------------------------------------------------------------


# AC-33
async def test_ac33_new_socket_alert_is_held_until_probe_judgement():
    # Arrange
    hub, rec, sink = _new_hub()
    # Act
    ws1, ws2 = await _two_same_device(hub)
    # Assert
    assert len(sink.texts) == 1
    assert sink.texts[0].startswith("🟢 청취자 접속")
    assert "현재 1명" in sink.texts[0]
    assert ws1 in hub._conns
    assert ws2 in hub._conns
    assert ws1.close_codes == []
    assert rec.disconnects == []
    assert hub._conns[ws1].probe is not None
    await _teardown(hub)


# AC-33 (boundary): during the probe both sockets are listed and counted
async def test_ac33_session_gauge_counts_both_sockets_during_probe():
    # Arrange
    sid = "gauge-probe-s1"
    hub, rec, sink = _new_hub()
    # Act
    await _two_same_device(hub, sid)
    # Assert
    value = REGISTRY.get_sample_value(
        "neemba_hub_session_listeners", {"sessionId": sid})
    assert value == 2.0
    await _teardown(hub)


# --- AC-34 -------------------------------------------------------------------


# AC-34
async def test_ac34_new_socket_receives_broadcast_during_probe():
    # Arrange
    hub, rec, sink = _new_hub()
    ws1, ws2 = await _two_same_device(hub)
    # Act
    await hub.broadcast_to_session("s1", {"sentence": "m1"})
    await _drain()
    # Assert
    assert "m1" in ws2.sent
    assert "m1" in ws1.sent
    await _teardown(hub)


# --- AC-35 -------------------------------------------------------------------


# AC-35
async def test_ac35_old_socket_1006_during_probe_is_replaced_without_drop_alert():
    # Arrange
    hub, rec, sink = _new_hub()
    ws1, ws2 = await _two_same_device(hub)
    # Precondition: still probing (P=5.0), the new socket's alert is held
    assert len(sink.texts) == 1
    assert ws1 in hub._conns
    # Act
    ws1.client_disconnect()
    await hub.handle_client_disconnect("s1", ws1, close_code=1006)
    await _drain()
    # Assert
    assert _drops(sink.texts) == []
    assert len(sink.texts) == 2
    assert sink.texts[1].startswith("🟢 복귀")
    assert "현재 1명" in sink.texts[1]
    assert len(rec.disconnects) == 1
    assert rec.disconnects[0]["detected_by"] == "replaced"
    assert rec.disconnects[0]["close_code"] is None
    assert rec.reconnects == [{"blip_id": 1, "lost_count": 0}]
    assert ws1 not in hub._conns
    assert ws2 in hub._conns
    await _teardown(hub)


# --- AC-36 -------------------------------------------------------------------


# AC-36
async def test_ac36_keepalive_drop_during_probe_is_replaced_without_drop_alert():
    # Arrange
    hub, rec, sink = _new_hub()
    ws1, ws2 = await _two_same_device(hub)
    conn1 = hub._conns[ws1]
    # Act
    await hub._drop_conn(conn1, detected_by="keepalive_timeout")
    await _drain()
    # Assert
    assert _drops(sink.texts) == []
    assert len(sink.texts) == 2
    assert sink.texts[1].startswith("🟢 복귀")
    assert len(rec.disconnects) == 1
    assert rec.disconnects[0]["detected_by"] == "replaced"
    assert ws1 not in hub._conns
    assert conn1.probe is None
    await _teardown(hub)


# --- AC-37 -------------------------------------------------------------------


# AC-37
async def test_ac37_ping_send_failure_counts_as_dead_without_waiting():
    # Arrange
    hub, rec, sink = _new_hub()
    ws1 = FakeWS()
    await _attach(hub, ws1, "s1", client_id=DEV_X)
    await _drain()
    ws1.client_disconnect()  # dead, but no notice reaches the hub
    # Act
    ws2 = FakeWS()
    await _attach(hub, ws2, "s1", client_id=DEV_X)
    await _drain()
    # Assert
    assert len(sink.texts) == 2
    assert sink.texts[1].startswith("🟢 복귀")
    assert _drops(sink.texts) == []
    assert ws1 not in hub._conns
    assert ws1.sent == []
    assert [d["detected_by"] for d in rec.disconnects] == ["replaced"]
    await _teardown(hub)


# --- AC-38 -------------------------------------------------------------------


# AC-38
async def test_ac38_open_blip_only_reconnects_at_once_without_probe():
    # Arrange
    hub, rec, sink = _new_hub()
    ws1 = FakeWS()
    await _attach(hub, ws1, "s1", client_id=DEV_X)
    await _drain()
    ws1.client_disconnect()
    await hub.handle_client_disconnect("s1", ws1, close_code=1006)
    await _drain()
    # Act
    ws2 = FakeWS()
    await _attach(hub, ws2, "s1", client_id=DEV_X)
    await _drain()
    # Assert
    assert len(sink.texts) == 3
    assert sink.texts[1].startswith("🔴")
    assert sink.texts[2].startswith("🟢 복귀")
    assert ws1.sent == []
    assert rec.reconnects == [{"blip_id": 1, "lost_count": 0}]
    await _teardown(hub)


# --- AC-39 -------------------------------------------------------------------


# AC-39
async def test_ac39_detach_during_probe_sends_only_session_end(monkeypatch):
    # Arrange
    _short_probe(monkeypatch)
    hub, rec, sink = _new_hub()
    ws1, ws2 = await _two_same_device(hub)
    # Act
    await hub.detach("s1")
    await _wait_probe()
    # Assert
    assert len(sink.texts) == 2
    assert sink.texts[0].startswith("🟢 청취자 접속")
    assert sink.texts[1].startswith("🔚 세션 종료")
    # Two sockets of one device are still counted as two (DESIGN §6)
    assert "청취자 2명 연결 종료" in sink.texts[1]
    assert rec.disconnects == []
    assert rec.abandons == []
    assert rec.reconnects == []
    assert ws1.close_codes == [4410]
    assert ws2.close_codes == [4410]
    assert hub._open_blips == {}
    await _teardown(hub)


# --- AC-40 -------------------------------------------------------------------


# AC-40 (a)
def test_ac40_short_id_keeps_only_ascii_alnum_and_dash_then_cuts_to_8():
    assert short_id("@here") == "here"
    assert short_id("<@123456>") == "123456"
    assert short_id("가나다abc") == "abc"
    assert short_id("5fb2fcee-aaaa") == "5fb2fcee"
    assert short_id("@@@") == ""


# AC-40 (a, order): sanitize first, then cut — 8 chars survive, not 7
def test_ac40_short_id_sanitizes_before_truncating():
    assert short_id("@here-123456") == "here-123"


# AC-40 (b)
def test_ac40_formatted_alerts_never_contain_at_sign():
    # Arrange
    texts = [
        format_attach(session_id="s1", client_id="@here", listeners=1),
        format_reconnect(session_id="s1", client_id="@here",
                         dropped_client_id="@here", duration_s=1.0,
                         lost_count=0, listeners=1),
        format_drop("blip", session_id="s1", client_id="@here",
                    close_code=1006, detected_by="client_disconnect",
                    listeners=0),
    ]
    # Assert
    for text in texts:
        assert "@" not in text
        assert "기기 here" in text


# AC-40 (c)
async def test_ac40_webhook_post_body_disables_all_mentions():
    # Arrange
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(204)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    alerter = DiscordListenerAlerter(WEBHOOK, client=client)
    alerter.notify("line-1")
    # Act
    worker = asyncio.create_task(alerter.run())
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2.0
        while not requests and loop.time() < deadline:
            await asyncio.sleep(0.005)
        # Assert
        assert len(requests) == 1
        body = json.loads(requests[0].content)
        assert body["allowed_mentions"] == {"parse": []}
        assert body["content"] == "[neemba] line-1"
    finally:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        await client.aclose()


# AC-40 (d)
async def test_ac40_hub_attach_with_mention_id_sends_alert_without_at_sign():
    # Arrange
    hub, rec, sink = _new_hub()
    # Act
    await _attach(hub, FakeWS(), "s1", client_id="@everyone")
    await _drain()
    # Assert
    assert len(sink.texts) == 1
    assert "@" not in sink.texts[0]
    assert "기기 everyone" in sink.texts[0]
    await _teardown(hub)


# --- AC-41 -------------------------------------------------------------------


# AC-41
def test_ac41_replace_probe_timeout_is_five_seconds():
    assert websocket_mod._REPLACE_PROBE_TIMEOUT_SECONDS == 5.0
