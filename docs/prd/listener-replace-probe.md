# 같은 기기 재접속 시 옛 소켓 생존 확인 후 교체 (listener-replace-probe)

작성 2026-11-29 · 요구사항 정본 (사람 결정 + 실측·코드 확인). 선행: `docs/prd/listener-alert-exact-match.md` (같은 브랜치 계열, 커밋 0bc9faf)

## 배경
- listener-alert-exact-match 결정 3: 같은 (sessionId, clientId) 의 새 접속이 오면 명부에 남은 옛 소켓을 **무조건** 교체(1000 close, `detected_by='replaced'`)한다 — `WebSocketHub._take_replaced_conns_locked` (`services/python/src/ws/websocket.py`). 옛 소켓이 half-open(끊겼는데 서버가 모름)이라는 가정이다.
- PR #122 `/code-review high` (2026-11-29) important 2건:
  1. 옛 소켓이 **살아 있어도** 교체한다 — 생존 여부(`last_pong_time`)를 보지 않는다. 같은 installId 소켓 2개가 살아 있으면 서로 1000 으로 닫는 핑퐁이 생기고 청취자 자막이 끊긴다.
  2. `clientId` 는 무인증 /ws 쿼리 값인데 Discord 메시지에 앞 8자(`short_id`)가 그대로 들어가고 payload 에 `allowed_mentions` 가 없어 `clientId=@here` 로 운영자 채널 전체 멘션이 가능하다 (`services/python/src/ws/listener_alert.py` `_post` 의 `json={"content": content}`).
- 서버가 가진 생존 신호: 30초 ping(`_PING_INTERVAL_SECONDS`), 소켓별 `last_pong_time`(`on_pong`), 60초 무 pong 시 drop. 앱(mvp)은 JSON `{"type":"ping"}` 에 `{"type":"pong"}` 으로 답한다(mvp `lib/ws_client.dart` 429-437, 코드 확인).
- 마지막 pong 이 최근(30초 주기 안)이면 "막 죽음" 과 "살아 있음" 을 서버가 구분할 수 없다. 사람 판단: 예배 중 알림 오분류는 허용 불가.
- 실측 (prod 2026-11-29, 기기 잠금 시험, clientId 5fb2fcee): 06:02:56 서버 ping 후 pong 없음 → 06:03:06 1006 로 drop → 06:08:36 재접속 때 명부에 옛 소켓 없음. 06:09:06 ping→pong 0.08초.

## 확정 결정 (사람, 2026-11-29)
1. **B안 — 같은 (sessionId, clientId) 의 옛 소켓이 명부에 있으면 pong 나이와 무관하게 항상 생존 확인(probe)한다.** 마지막 pong 시각만으로 죽음을 단정하지 않는다.
2. probe: 옛 소켓에 ping 1회를 보내고 P초 안에 그 소켓의 pong(=`last_pong_time` 갱신)이 오는지 본다. **P = 5초** 시작값(추정 — 실측 근거는 pong 왕복 0.08초 1건). 상수 1개로 둔다.
3. **새 소켓은 probe 와 무관하게 즉시 명부에 올리고 자막을 받는다.** probe 동안 같은 기기 소켓 2개가 함께 받는 것(중복 수신)은 받아들인다.
4. probe 결과
   - pong 없음(또는 ping 전송 실패·이미 닫힘) → 지금과 같은 교체: 옛 소켓을 명부에서 내리고 `replaced` blip 을 열자마자 새 소켓으로 닫고, 1000 close, "🟢 복귀" 1건.
   - pong 있음 → 옛 소켓을 그대로 둔다. 새 소켓은 "🟢 청취자 접속" 1건.
5. **새 소켓의 알림(접속/복귀)은 probe 판정이 끝날 때까지 보내지 않는다.** 판정 후 정확히 1건.
6. probe 중 옛 소켓이 스스로 끊기면(끊김 통지·keepalive drop) 그 "🔴" 알림은 내지 않고 결정 4 의 "pong 없음" 으로 처리한다 — 이미 돌아온 기기에 뒤늦은 🔴 가 오지 않아야 한다(선행 PRD 결정 3 의 목표 유지).
7. 이미 열린 같은 clientId 의 blip 이 있고 명부에 옛 소켓이 없으면 probe 없이 즉시 "🟢 복귀" (현행 그대로).
8. Discord 전송 payload 에 `"allowed_mentions": {"parse": []}` 를 넣고, 메시지에 넣는 clientId 조각은 영문·숫자·`-` 만 남긴다.

## 설계 게이트 결정 (사람, 2026-11-29 — DESIGN.md 77271a68d55b)
- D:219 예 — probe 대기 중 세션이 끝나면(detach) 새 소켓의 접속/복귀 알림과 replaced blip 을 만들지 않고 "🔚 세션 종료" 1건만 낸다.
- D:220 예 — probe 표시는 옛 소켓의 `_Conn.probe` 필드. attach 는 probe 를 기다리지 않고 즉시 반환한다(ping·P초 대기·close 는 락 밖 별도 태스크, 명부 변경·blip·매칭은 판정 시점 락 안).

## 실물 확인 결과 (dev, 2026-11-29 16:55~16:59 KST, 테스트 WS 클라이언트 · Discord 는 prod 채널)
- D:223 같은 clientId 살아 있는 소켓 2개: 옛 소켓이 probe 에 즉시 pong, 둘 다 104초 유지, "🟢 청취자 접속" 2건.
- D:224 옛 소켓 무응답 후 재접속: probe 시작 5.0초 뒤 옛 소켓 1000 close, "🟢 복귀 … 끊긴 시간 0초" 1건, 80초간 뒤늦은 🔴 0건, ws_blips `replaced` 행 reconnected.
- D:225 `clientId=@here`: 메시지에 "기기 here" 로 찍히고 멘션 없음. 단 정화가 `@` 를 먼저 지워 Discord `allowed_mentions` 자체의 차단은 이 시험으로 검증되지 않았다.

## 설계에서 정할 것 ([결정] 으로 묻는다)
- probe 대기 중 세션이 종료(detach)될 때의 처리
- probe 중인 소켓 표시 방법(필드 등)과 락 안/밖 경계 — 기존 "close 는 락 밖" 원칙 유지

## 완료 조건
- 단위 테스트로 고정: 살아 있는 옛 소켓 → 교체 안 함·"접속" 1건 / 죽은 옛 소켓 → P초 뒤 교체·"복귀" 1건·replaced blip / probe 중 옛 소켓 자체 drop → 🔴 없음·"복귀" 1건 / 열린 blip 만 있음 → probe 없이 즉시 "복귀" / `clientId=@here` → payload 에 allowed_mentions parse [] 이고 메시지에 `@` 없음.
- 기존 테스트 전부 통과 (`.sap/config` TEST_CMDS).
- dev 실물(사람 확인): 테스트 WS 클라이언트로 같은 clientId 소켓 2개가 살아 있을 때 둘 다 유지·Discord "접속" / 옛 소켓을 pong 안 하게 만든 뒤 재접속 시 약 5초 뒤 "복귀" 1건·뒤늦은 🔴 없음.

## 하지 않는 것
- 앱(mvp) 수정 · 스키마 변경 · monitor 사이드카 변경
- 코드 리뷰 nit 6건 (clientId 소유 증명, recorder 없는 hub 분류, 기존 한국어 주석, classify_drop 독스트링, 복귀 문구 중복 id, PRD 번호 순서)
- 화면 꺼짐 중 백그라운드 재생(앱 영역)
