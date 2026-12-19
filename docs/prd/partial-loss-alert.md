# PRD: 일부 손실 관제 경보 (partial-loss-alert)

작성일: 2026-12-19 · 프로젝트 PRD: 없음 (기능 PRD 단독)

## 1. 개요
시스템이 전 구간을 계속 관찰하다가 이상이 생기면 Discord 로 보고만 하는 관제 구조에서, **문장 일부가 청취자에게 가지 않는 손실**은 지금 아무 경보도 내지 않는다. 기존 sidecar 경보(`infra/monitor/monitor.py`)는 송출이 통째로 멈출 때(heartbeat)와 전송 실패·청취자 0명만 알린다. 문장 몇 개가 조용히 빠지는 경로는 python 로그에만 남는다. 진성의 판단: "일부 손실도 사이드이펙트" — 멈춤과 같이 보고 대상이다.

대상 손실 경로 (`origin/main` 코드 확인):
- ① 번역 실패로 문장 버림 — DeepL 호출 실패 (`services/python/src/separator/kss_separator.py:400-424` `_translate_and_push`, `:345-352` `_push_loop` 옛 분기). 지금은 로그 `translate/push failed, sentence dropped` 만 남는다
- ①′ 전송 실패로 문장 버림 — 번역은 됐으나 `push_to_client` 단계에서 예외 (같은 except 가 함께 잡는다)
- ② 빈 번역 건너뜀 — `services/python/src/ws/websocket.py:560-568` 의 `sentence is None`·`empty sentence`. 지금은 로그만 남는다
- ③ 중복 재송출 차단 — `neemba_separator_duplicate_dropped_total` 카운터는 있으나(`services/python/src/monitoring/metrics.py:233`) 경보가 없다. 청취자 화면은 정상이고(시스템이 막음), STT 가 같은 문장을 다시 보냈다는 **상류 이상 정보**다

## 2. 목표
- 위 ①·①′·②·③ 이 생기면 운영자가 Discord 에서 알 수 있다
- 반복 발생은 기존 카운터 경보와 같은 쿨다운(600초)으로 묶여 알림 1개로 온다

## 3. 사용자 스토리

### US-1: 일부 손실이 생기면 Discord 로 안다
**설명:** 운영자로서, 예배 중 문장 일부가 청취자에게 가지 않으면 Discord 알림으로 알고 싶다. 지금은 송출이 통째로 멈출 때만 알림이 와서 일부 손실은 예배가 끝난 뒤 로그를 열어야 알 수 있기 때문이다.
**수용 기준:**
- [ ] DeepL 호출이 실패해 문장을 버리면 DeepL 실패 카운터가 1 늘고, 다음 sidecar 판정에서 `🚨` 등급의 DeepL 실패 알림 1개가 Discord 로 간다 — 확인: 테스트 + dev 수동(DeepL 키를 무효로 두고 dev 세션에 음성 입력)
- [ ] 번역 후 전송 단계 예외로 문장을 버리면 전송 실패 카운터(DeepL 실패와 별개)가 1 늘고, `🚨` 등급의 전송 실패 알림 1개가 간다 — 확인: 테스트
- [ ] DeepL 실패와 전송 실패는 서로 다른 카운터·다른 알림 문구로 구분된다 (한쪽 발생 시 다른 쪽 카운터는 늘지 않는다) — 확인: 테스트
- [ ] 번역문이 빈 문자열(공백만 포함)이거나 None 이어서 송출을 건너뛰면 빈 번역 카운터가 1 늘고(두 경우 같은 카운터), `🚨` 등급의 빈 번역 알림 1개가 간다 — 확인: 테스트
- [ ] 중복 재송출을 차단하면 `ℹ️` 등급의 정보 알림 1개가 간다. 문구는 손실이 아니라 "STT 가 같은 문장을 다시 보냄(차단됨)" 을 말한다 — 확인: 테스트
- [ ] 같은 종류가 직전 알림 후 600초 안에 다시 생기면 추가 알림이 가지 않고, 600초가 지난 뒤 다음 판정에서 그동안 쌓인 건수를 담은 알림 1개가 간다 (①·①′·②·③ 모두) — 확인: 테스트
- [ ] 세션 활성이 아닐 때 늘어난 건수는 보고하지 않는다 (기존 카운터 규칙의 활성 게이트와 같음, `infra/monitor/monitor.py:383`) — 확인: 테스트
- [ ] prod 배포 후 다음 예배에서 위 알림이 0건이거나, 왔다면 각 알림이 같은 시각 python 로그의 해당 줄(`translate/push failed`·`skip send`·`duplicate re-send dropped`)과 건수가 1:1 로 맞는다 — 확인: 수동 (예배 후 Discord·python 로그 대조)

## 4. 기능 요구사항
- FR-1: 시스템은 DeepL 호출 실패로 버린 문장 수를 세는 카운터를 `/metrics` 에 노출해야 한다
- FR-2: 시스템은 번역 후 전송 단계 예외로 버린 문장 수를 FR-1 과 별개 카운터로 노출해야 한다
- FR-3: FR-1·FR-2 는 문장을 버리는 모든 경로에서 센다 — 언어별 번역 경로(`_translate_and_push`)와 청취자 미연결 구성의 옛 경로(`_push_loop`) 둘 다
- FR-4: 시스템은 송출을 건너뛴 빈 번역(빈 문자열·공백만·None) 수를 카운터 하나로 노출해야 한다
- FR-5: sidecar 는 FR-1·FR-2·FR-4 카운터와 기존 `neemba_separator_duplicate_dropped_total` 의 증가를 각각 별도 규칙으로 보고해야 한다
- FR-6: FR-5 의 네 규칙은 기존 카운터 규칙과 같은 쿨다운(`COUNTER_COOLDOWN_SECONDS`, 600초)과 세션 활성 게이트를 따른다
- FR-7: 중복 차단 규칙의 알림 등급은 `ℹ️`, 나머지 셋은 `🚨` 이다
- FR-8: 기존 로그 줄(`translate/push failed, sentence dropped`·`skip send, …`·`duplicate re-send dropped`)은 그대로 남는다 — 예배 후 1:1 대조의 재료다

## 5. 엣지 정책
- 오류: 카운터 증가·경보 판정 실패가 번역·송출 경로를 막지 않는다 — 기존 관례를 따른다 (`services/python/src/pushClient/pusher.py:162-164` capture 실패 무시)
- 기존 데이터: sidecar 재시작 후 첫 관측은 기준점만 잡고 보고하지 않는다 — 기존 관례를 따른다 (`infra/monitor/monitor.py:380`)
- 범위 밖: 청취자 0명 구간의 STT 이후 단계 → 6장

## 6. 하지 않는 것
- 청취자 0명 구간의 STT 출력·번역 관제 — 이 구간은 STT 입력(`stt_paused`)까지만 본다 (진성 결정)
- 건수 임계값·심각도 구분 — 쿨다운만 둔다. 근거: 9/23~12/13 로컬 python 로그 실측 하루 최대 3~4건, DeepL 실패 0건
- `drop stale broadcast`(`websocket.py:573-576`, 세션 종료 뒤 도착한 번역) — 세션 종료마다 생길 수 있는 정상 경로
- dev 전용 손실 유발 장치(빈 번역 강제 스위치 등) — ②·③·①′ 는 자동 테스트로 확인한다
- 모니터 페이지 화면 변경

## 7. 기술적 고려
- `_translate_and_push` 의 except 는 지금 DeepL 실패와 전송 실패를 한 블록에서 잡는다 — FR-2 를 위해 둘을 구분해야 한다
- 테스트는 `_push_loop` 옛 경로(`listeners` 없음, `services/python/tests/test_kss_separator.py:65`)를, prod 는 언어별 경로(`services/python/main.py:103-108` `listeners=hub`)를 탄다 — 한 경로만 검증하면 다른 경로가 빠진다
- sidecar 규칙 회귀 테스트: `services/python/tests/test_monitor_rules.py`
- 기존 `INFO_COUNTER_RULES` 는 쿨다운이 없다(`monitor.py:221-223`) — FR-6 은 ③ 에도 쿨다운을 요구한다

## 8. 성공 지표
- prod 예배에서 ①·①′·②·③ 알림 건수 = 같은 시간대 python 로그 해당 줄 수 (Discord 채널·`docker logs python`)

## 9. 확정된 결정 (설계 게이트 2026-12-19, sap partial-loss-alert)
- 알림 문구에 언어 코드(`sw`·`en-US`)를 표시한다 — 카운터에 `lang` 라벨을 달고 sidecar 가 라벨 시리즈를 합산·분해한다 (D:193 아니오)
- 알림 문구에 세션 ID 앞 8자리를 표시한다 — 카운터에 `sessionId` 라벨을 단다 (D:194 아니오)
- 옛 경로(`_push_loop`)에서 DeepL 호출이 아닌 단계의 예외(중복 판정·언어 분배 실패 포함)도 전송 실패 카운터로 센다 — `translate/push failed` 로그 줄과 알림의 1:1 대조를 지키기 위해서다 (D:195 예)
- 쿨다운(600초)과 알림은 손실 종류마다 하나로 두고, 세션·언어는 그 알림 문구 안의 내역으로 나눠 적는다 — 두 세션이 같은 10분 창에 잃으면 알림 1개에 두 세션 내역이 함께 온다 (D:333 예)
