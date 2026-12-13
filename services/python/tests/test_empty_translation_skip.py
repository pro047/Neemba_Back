"""빈 번역은 청취자에게 보내지 않고, DB·모니터 캡처는 남긴다 (2026-12-13 prod 사례).

12/13 주일예배 02:00:43Z 에 DeepL 이 `살라고 했다고 합니다.` 를 빈 문자열로
돌려줬고, 허브가 그대로 보내 앱 자막 목록에 내용 없는 줄이 생겼다. 허브는
`None` 만 걸렀다.

원인(같은 원문·같은 context 8문장으로 DeepL 직접 호출, 3/3 재현): STT 가 한
문장을 `땅과.` / `자유롭게.` / `살라고 했다고 합니다.` 로 쪼갰고, 직전 조각의
번역(`setting them free`)이 이미 뜻을 담고 있어 context 를 본 DeepL 이 남은
조각을 비웠다. context 에서 직전 조각만 빼면 `to live on it.`, context 없이는
`buy it` 으로 오역한다 — context 를 끄는 것은 해법이 아니다.

막는 곳은 허브다 — pusher 는 broadcast 가 돌아온 뒤 캡처를 따로 하므로, 허브가
return 으로 건너뛰어도 DB 행은 남아 원인 추적 근거가 보존된다.
"""
import pytest

from deepl import TextResult
from src.pushClient.pusher import Pusher
from src.ws.websocket import WebSocketHub
from tests.test_capture_db import RecordingMonitorHub
from tests.test_ws_multi_listener import FakeWS, _attach, _drain, _teardown


@pytest.mark.parametrize(
    "sentence",
    ["", "   ", "\n", TextResult("", "KO", 0)],
    ids=["empty", "spaces", "newline", "empty-textresult"],
)
async def test_blank_sentence_is_not_sent_to_listeners(sentence):
    # Arrange
    hub = WebSocketHub()
    ws = FakeWS()
    await _attach(hub, ws, "s-blank")
    await _drain()

    # Act
    await hub.broadcast_to_session("s-blank", {"sentence": sentence})
    await hub.broadcast_to_session("s-blank", {"sentence": "next"})
    await _drain()

    # Assert
    assert ws.sent == ["next"], "빈 문장은 건너뛰고 다음 문장은 그대로 나가야 한다"
    await _teardown(hub)


async def test_blank_sentence_skip_is_logged(capsys):
    # Arrange
    hub = WebSocketHub()
    ws = FakeWS()
    await _attach(hub, ws, "s-blank-log")
    await _drain()
    capsys.readouterr()

    # Act
    await hub.broadcast_to_session("s-blank-log", {"sentence": "  "})
    await _drain()

    # Assert
    out = capsys.readouterr().out
    assert "hub: skip send, empty sentence" in out
    assert "hub: broadcast:" not in out, "집계 패턴(hub: broadcast:)과 섞이면 안 된다"
    await _teardown(hub)


async def test_blank_translation_is_still_captured():
    # Arrange
    hub = WebSocketHub()
    ws = FakeWS()
    await _attach(hub, ws, "s-blank-cap")
    await _drain()
    monitor = RecordingMonitorHub()
    pusher = Pusher(hub, monitor_hub=monitor, db_pool=None)

    # Act
    await pusher.push_to_client(
        TextResult("", "KO", 0),
        7,
        source_text="살라고 했다고 합니다.",
        session_id="s-blank-cap",
    )
    await _drain()

    # Assert
    assert ws.sent == []
    assert len(monitor.broadcasts) == 1, "허브가 건너뛰어도 캡처는 실행돼야 한다"
    _, payload = monitor.broadcasts[0]
    assert payload["sourceText"] == "살라고 했다고 합니다."
    assert payload["translatedText"] == ""
    await _teardown(hub)
