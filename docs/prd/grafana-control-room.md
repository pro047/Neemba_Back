# PRD: 관제 화면 — Grafana 메인 + 세션 메시지 패널 + 처리 지연 패널 (grafana-control-room)

작성일: 2026-12-20 · 프로젝트 PRD: 없음 (기능 PRD 단독)

## 1. 개요
예배 중 운영자는 자막 흐름(모니터 페이지)과 시스템 상태(Grafana)를 **두 탭을 오가며** 본다. 진성의 목표: "탭 왔다갔다 안 하고 자막이랑 지연을 같이 보려고". 진성의 판단: 관제에는 Grafana 대시보드가 더 맞으므로 **Grafana 를 메인, 모니터를 그 안의 서브**로 둔다.

그런데 지금 Grafana(`perf.json` 20패널)에는 **처리 지연을 보여주는 패널이 없다**(실측 2026-12-20). 시간 관련 패널은 DeepL 왕복(4번, 번역 호출 1회분)과 무자막 구간(18번, 침묵이지 지연이 아님)뿐이다.

이 기능은 세 가지를 한 마일스톤으로 묶는다:
- 진입점: `monitor.neemba.app/` 을 열면 Grafana 관제 대시보드가 뜬다
- 메시지: 그 대시보드 안에서 세션을 드롭다운으로 고르면 그 세션의 원문·번역 메시지가 표로 보인다 (Grafana 기본 기능 — 대시보드 변수 + PostgreSQL 데이터소스, iframe 없음)
- 지연: **문장 오디오의 끝이 서버에 도착한 시각 → 그 문장의 번역이 청취자에게 송출된 시각**을 언어별로 보여준다. 진성의 이유: "데이터가 들어와서 처리 중인 상태를 봐야" 한다 — 문장 오디오의 처음부터 재면 발화 길이(예: 12/18 기도문 한 문장 29.3초)가 섞여 시스템 이상이 아닌데도 값이 커진다

## 2. 목표
- 운영자가 브라우저 탭 하나(PC·폰)에서 처리 지연·시계열·세션 자막 메시지(새로고침 주기 지연)를 함께 본다
- 처리 지연이 커지면 패널에서 언어별로 보인다

## 3. 사용자 스토리

### US-1: 루트 주소로 관제 대시보드에 들어간다
**설명:** 운영자로서, `monitor.neemba.app/` 을 열면 바로 관제 대시보드를 보고 싶다. 관제의 메인 화면이 Grafana 이기 때문이다.
**수용 기준:**
- [ ] `https://monitor.neemba.app/` 을 열면 Basic Auth 1회 뒤 Grafana `neemba-perf` 대시보드가 뜬다 (Grafana 홈이나 로그인 화면이 아니다) — 확인: 수동 (dev 실물 · prod 배포 후)
- [ ] 모니터 페이지는 새 하위 경로에서 지금과 같은 기능(세션 목록·검색·끊김 뷰, 실시간 자막)으로 단독으로도 열린다 — 확인: 수동 (dev 실물)
- [ ] `https://neemba.app/monitor` 옛 링크는 지금처럼 `monitor.neemba.app` 으로 넘어가고, 결과적으로 관제 대시보드에 도달한다 — 확인: 수동 (`curl -I` 로 리다이렉트 체인)
- [ ] `monitor.neemba.app/grafana/` 경로와 Grafana 정적 자원·API 는 지금처럼 동작한다 — 확인: 수동 (dev 실물)

### US-2: 대시보드 안에서 세션을 골라 자막 메시지를 본다
**설명:** 운영자로서, 관제 대시보드 안에서 세션을 드롭다운으로 고르고 그 세션의 원문·번역 메시지를 보고 싶다. 탭을 오가지 않기 위해서다. 관제 화면에서는 실시간(WebSocket)까지는 필요 없고 대시보드 새로고침 주기의 지연을 받아들인다 (진성 결정 2026-12-20).
**수용 기준:**
- [ ] `neemba-perf` 대시보드 상단에 세션 선택 드롭다운(대시보드 변수)이 있고, 항목은 `app.sessions` 의 세션이 시작 시각 최근 순이다 — 확인: 테스트 (`perf.json` 정적 검사) + 수동 (dev 실물)
- [ ] 드롭다운 기본값은 가장 최근에 시작한 세션이다 — 확인: 테스트 + 수동
- [ ] 메시지 표 패널이 선택한 세션의 `app.translations` 행을 최신순으로 보여주고, 각 행에 시각·원문·번역·대상 언어가 있다 — 확인: 테스트 (쿼리 정적 검사) + 수동 (dev 실물)
- [ ] 메시지 표는 대시보드 새로고침 때마다 새 행을 반영한다 — 확인: 수동 (dev 세션에 음성 입력 후 새로고침 주기 안에 행이 늘어나는지)
- [ ] 대시보드에 모니터 페이지 iframe 패널이 없고, prod·dev Grafana 에 `GF_PANELS_DISABLE_SANITIZE_HTML` 설정이 없다 (이전 주행이 넣은 것을 걷어낸다) — 확인: 테스트
**실패 시:**
- 세션이 하나도 없으면 드롭다운은 비고 메시지 표는 "데이터 없음"을 보인다 — 오류 화면이 아니다

### US-2b: Grafana 의 DB 접속 계정은 두 테이블만 읽는다
**설명:** 운영자로서, Grafana 가 DB 를 읽게 하되 Grafana 를 통해 다른 데이터를 읽거나 쓸 수 없게 하고 싶다. Grafana 는 데이터소스로 임의의 SQL 을 보낼 수 있어서(`/api/ds/query`) 계정 권한이 실제 경계이기 때문이다 (진성 결정 2026-12-20).
**수용 기준:**
- [ ] Grafana 전용 DB 계정이 있고 권한은 `app.sessions`·`app.translations` SELECT 뿐이다 — 이 계정으로 다른 테이블 SELECT·아무 테이블 INSERT/UPDATE/DELETE·DDL 이 거부된다 — 확인: 테스트 (테스트 DB 에서 그 계정으로 시도) 또는 수동 (dev DB)
- [ ] Grafana 의 PostgreSQL 데이터소스는 provisioning 파일로 들어오고 이 계정을 쓴다. 비밀번호는 파일에 하드코딩하지 않고 환경 변수로 받는다 — 확인: 테스트 (provisioning 정적 검사)
- [ ] 계정 비밀번호 환경 변수가 없으면 무관한 서비스 배포까지 막히지 않는다 (`${VAR:?}` 로 compose 전체 파싱을 깨지 않는다 — 핸드오프 §2 큐 14번 ③ 의 함정) — 확인: 테스트 또는 수동
- [ ] dev 에서 Grafana 익명 Viewer 로 `/api/ds/query` 에 `DELETE`·다른 테이블 `SELECT` 를 보내면 DB 권한 오류로 실패한다 — 확인: 수동 (dev 실물)

### US-3: 처리 지연을 언어별로 본다
**설명:** 운영자로서, 말이 끝난 뒤 번역 자막이 청취자에게 나가기까지 걸린 시간을 언어별로 보고 싶다. 처리 중 어디가 밀리는지 예배 중에 알아채기 위해서다.
**수용 기준:**
- [ ] 문장 하나가 어떤 언어의 청취자 1명 이상에게 송출되면, 그 (문장, 언어)에 대해 "송출 시각 − 문장 오디오 끝의 도착 시각" 이 지연 지표에 **정확히 1회** 기록된다. 같은 언어 청취자가 여러 명이어도 1회다 — 확인: 테스트
- [ ] 지연 지표에는 언어 라벨이 있어 `sw`·`en-US` 등 언어마다 따로 집계된다 — 확인: 테스트
- [ ] 그 언어의 청취자가 0명이라 송출되지 않은 문장은 기록되지 않는다 — 확인: 테스트
- [ ] STT 스트림이 회전(약 285초마다, `services/node/src/usecases/StreamOrchestrator.ts:56`)해 오디오 오프셋이 0 으로 돌아가도, 회전 직전·직후 문장의 기록값이 회전 때문에 튀지 않는다 — 확인: 테스트
- [ ] 오디오 끝 시각을 모르는 메시지(필드 없음 — 예: 배포 직후 큐에 남은 옛 메시지)는 기록하지 않고, 송출은 지금처럼 된다 — 확인: 테스트
- [ ] STT 어댑터는 v2 응답의 `resultEndOffset` 을 밀리초로 읽어 넘긴다 (SDK 형식의 응답 객체를 넣어 확인) — 확인: 테스트
- [ ] 어댑터 수정 뒤에도 같은 STT 결과 열(interim·final 순서·글자 동일)에 대해 node 가 publish 하는 문장 열은 수정 전과 같다 — 중복 제거 키 변화로 문장이 늘거나 쪼개지지 않는다 — 확인: 테스트
- [ ] 대시보드 맨 위 줄에 지연 패널이 있고 언어마다 선이 그려진다 — 확인: 테스트 (`perf.json` 정적 검사, 지표 이름 계약은 `test_perf_dashboard.py`) + 수동 (dev 실물)

### US-4: PC 와 폰 둘 다에서 읽힌다
**설명:** 운영자로서, PC 로도 폰으로도 같은 관제 화면을 보고 싶다.
**수용 기준:**
- [ ] 넓은 화면(PC)에서 지연 패널과 메시지 표가 맨 위 줄에 있고, 나머지 시계열이 한 화면에 함께 보인다 — 확인: 수동 (dev 실물, 1280px 스크린샷)
- [ ] 좁은 화면(폰)에서 패널이 세로로 쌓일 때 순서는 **지연 패널 → 메시지 표 → 나머지**다 — 확인: 수동 (dev 실물, 390px 폭 스크린샷)
- [ ] 좁은 화면에서 메시지 표의 원문·번역이 잘리지 않고 줄바꿈되어 읽힌다 — 확인: 수동

## 4. 기능 요구사항
- FR-1: `monitor.neemba.app/` 요청은 Grafana `neemba-perf` 대시보드로 이어져야 한다
- FR-2: 모니터 페이지는 새 하위 경로에서 제공되며, 모니터가 쓰는 API(`/api/monitor/`)·WebSocket(`/ws/monitor`)은 그대로 동작해야 한다
- FR-3: `neemba-perf` 대시보드는 세션 선택 변수(`app.sessions`, 최근 순)와, 선택한 세션의 `app.translations` 를 최신순으로 보여주는 표 패널을 가져야 한다 — iframe 은 쓰지 않는다
- FR-4: Grafana 는 `app.sessions`·`app.translations` SELECT 만 가진 전용 DB 계정으로 PostgreSQL 데이터소스를 provisioning 해야 한다. `GF_PANELS_DISABLE_SANITIZE_HTML` 은 두지 않는다
- FR-5: node 는 publish 하는 문장마다 그 문장 오디오 끝의 도착 시각(벽시계)을 python 이 읽을 수 있게 실어야 한다 — STT 스트림 회전을 넘어 단조로워야 한다
- FR-6: python 은 문장을 언어별 청취자에게 송출할 때 (문장, 언어)당 1회 지연을 언어 라벨과 함께 `/metrics` 히스토그램에 기록해야 한다
- FR-7: 지연 기록 실패나 시각 누락은 번역·송출을 막지 않아야 한다
- FR-8: 대시보드 배치는 넓은 화면에서 지연 패널과 메시지 표를 맨 위 줄에, 좁은 화면에서 지연 → 메시지 표 → 나머지 순서가 되도록 잡아야 한다

## 5. 엣지 정책
- 오류: 지연 계산·기록 실패는 무시하고 송출을 계속한다 — 기존 지표 경로 관례와 같다(partial-loss-alert PRD §5)
- 빈 상태: 활성 세션이 없거나 청취자가 0명이면 지연 패널은 데이터 없음(선 끊김)이다. 0 으로 그리지 않는다
- 권한 거부: 사람 인증은 지금처럼 nginx Basic Auth 한 곳이다. DB 쪽 경계는 Grafana 전용 계정의 SELECT 2개 테이블 권한이다(US-2b). 앱 내장 웹뷰에서는 401 이 그대로 뜨는 기존 제약이 남는다(핸드오프 §2 큐 14번) — 폰은 Chrome/Safari 로 연다
- 기존 데이터: 배포 직후 JetStream 에 남은 옛 형식 메시지는 지연 기록 없이 송출만 된다(US-3)
- 범위 밖: 발화→RTMP 도착 구간, 송출→앱 화면 표시 구간 → 6장

## 6. 하지 않는 것
- 지연 Discord 경보 — 지연을 한 번도 실측하지 않아 임계값 근거가 없다 (진성 결정 2026-12-20, 10장)
- 서버가 볼 수 없는 구간: ① 발화→RTMP 도착 ④ 송출→앱 화면 표시
- 청취자 0명 구간의 지연 (진성 결정 2026-12-20)
- 모니터 페이지 기능·화면 변경 — 경로만 옮긴다. 실시간(WebSocket) 자막은 `/monitor/` 단독 페이지에 그대로 남는다
- Grafana 플러그인(패널·앱·커뮤니티 HTML 플러그인) — 새 빌드 도구·제3자 의존성
- 관제 화면의 실시간 자막 — 새로고침 주기 지연을 받아들인다 (진성 결정 2026-12-20)
- 새 의존성(Loki 등)이나 차트 라이브러리 — 모니터의 의존성 0 결정(D7, `docs/grafana-prod-plan.md` §5)을 유지한다
- Grafana 계정·권한 체계 변경 (익명 Viewer 유지)

## 7. 화면·사용 흐름
- 운영자: `monitor.neemba.app` 접속 → Basic Auth → 관제 대시보드. 상단 세션 드롭다운 · 맨 위 줄 지연(언어별)·메시지 표 · 기존 시계열
- 실시간 자막이 필요하면 `/monitor/` 단독 페이지를 연다
- 경위: 1차 주행은 모니터를 iframe 으로 담았으나 dev 실물에서 iframe 이 150px 로 잘렸고(텍스트 패널의 `markdown-html` div 가 높이를 내용에 맞춤, 2026-12-20 실측), 진성이 iframe 대신 Grafana 기본 기능(변수 + 표)으로 바꾸기로 했다

## 8. 기술적 고려
- **이전 주행(`cfa14a5`)이 이 브랜치에 넣은 것 중 걷어낼 것**: 모니터 iframe 텍스트 패널, `docker-compose.prod.yml` 의 `GF_PANELS_DISABLE_SANITIZE_HTML` 과 그 주석, 이를 단언하는 테스트. 루트 리다이렉트·`/monitor/` 이동·지연 지표·어댑터 수정은 그대로 쓴다
- 메시지·세션 SQL 의 정본: 모니터가 쓰는 쿼리(`services/python/src/repository/implementation/monitor_query_repository.py:104-116` — 세션 목록·번역 열). 테이블은 `app` 스키마다(핸드오프 §2 큐 18번 dev 실물)
- prod postgres 가 Grafana 와 같은 Docker 네트워크·호스트에 있는지 미확인 — 설계에서 확인한다
- DB 역할 생성 방식(alembic 마이그레이션 / 초기화 SQL / 수동 1회)은 설계에서 정한다. 역할은 클러스터 수준 객체라 스키마 마이그레이션과 성격이 다르다
- **아래 sandbox 실측은 iframe 안을 버린 근거 기록으로만 남는다**
- **sandbox 실측 (2026-12-20, `grafana/grafana:11.5.1` = prod 이미지 `docker-compose.prod.yml:317`)**: nginx Basic Auth + 서브패스 Grafana + 같은 출처 iframe 구성에서, 기본값은 iframe 에 `sandbox="" credentialless="" referrerpolicy="no-referrer"` 를 붙여 스크립트가 돌지 않았다(`STATIC ONLY`). `GF_PANELS_DISABLE_SANITIZE_HTML=true` 에서는 태그가 그대로 남고 스크립트 실행·인증 필요한 같은 출처 `fetch` 200 · WebSocket 시도까지 됐다. 실제 `/ws/monitor` 연결은 미측정
- `disable_sanitize_html` 은 **모든 텍스트 패널**의 HTML 정화를 끈다. 지금 대시보드는 provisioning 파일로만 들어오고 익명은 Viewer(`docker-compose.prod.yml:329-330`)라 패널 내용을 쓸 수 있는 쪽이 리포 커밋·admin 뿐이다. Editor 계정이 생기거나 외부 데이터를 HTML 로 그리는 패널이 생기면 이 전제가 깨진다
- nginx: 모니터 서버 블록의 `location /`(`infra/nginx/nginx.conf:306-310`)이 지금 모니터 정적 페이지다. `/grafana/`(`:260`)에는 `frame-ancestors 'self'`(`:279`)가 있다. `neemba.app/monitor…` 은 `monitor.neemba.app$1` 로 301(`:82-86`). dev nginx 는 `infra/nginx/dev/nginx.conf`
- Grafana 는 `GF_SERVER_ROOT_URL=https://monitor.neemba.app/grafana/`·`SERVE_FROM_SUB_PATH`(`docker-compose.prod.yml:326-327`)로 서브패스에서 돈다. `docker-compose.dev.yml` 은 gitignore 라 dev 반영은 작업자 맥에만 남는다(핸드오프 §2 큐 14번 ④)
- 모니터 정적 자원은 상대 경로(`index.html:9` `style.css`, `:142` `app.js`)다. API·WS URL 이 절대 경로인지는 설계에서 확인한다
- **오디오 끝 시각 재료 — 지금은 항상 0 이다 (2026-12-20 impl BLOCKED 로 발견, 코드 확인)**: 어댑터가 SDK v2 응답에 없는 `result.resultEndTimeMs` 를 읽는다(`services/node/src/adapters/googleSttV2.ts:56,72`). v2 의 실제 필드는 `resultEndOffset`(`google.protobuf.IDuration`, `@google-cloud/speech` `protos.d.ts` v2 `IStreamingRecognitionResult`)이고, 없는 필드를 `toMillis(undefined)` 가 0 으로 바꾼다(`googleSttV2.ts:11-12`). **이 기능은 어댑터가 `resultEndOffset` 을 읽도록 고치는 것을 범위에 포함한다** (진성 결정 2026-12-20). 고친 값은 **STT 스트림 시작 기준 오디오 오프셋**이고 스트림 회전(`StreamOrchestrator.ts:56`, 285초) 때마다 0 으로 돌아간다. 오디오가 실시간 속도로 들어온다는 전제로 벽시계로 바꾼다(추정 — RTMP 라이브)
- **어댑터 수정의 부수 효과 — 설계에서 반드시 다룬다**: 이 값은 interim 중복 제거 키 `${sessionId} : ${segmentId} : ${endTimeMilliseconds}`(`services/node/src/sessions/createSentenceSession.ts:32`)에 들어간다. 지금은 늘 0 이라 키가 사실상 (세션, segment)이고 같은 글자의 interim 이 걸러진다(`:36`). 실제 오프셋이 들어오면 결과마다 키가 달라져 이 거름이 약해진다 — 자막 중복·쪼개짐으로 이어지는지는 미측정이다
- node→python 메시지 `PublishEvent`(`services/node/src/ports/transcriptPublisher.ts:1-11`)에는 지금 `createdAt`(publish 시각, `InterimChunkOrchestratotr.ts:165`)만 있다 — node·python 사이 메시지 계약 변경이다
- 문장 경계는 node 가 interim 에서 확정한다(sentence-boundary-latch). interim 의 `resultEndTimeMs` 는 경계 뒤 글자까지 포함할 수 있어 값이 약간 작게(늦게 시작) 나올 수 있다(추정)
- python 송출 지점: `broadcast_to_session`(`services/python/src/ws/websocket.py:504`). 언어별 번역 경로와 옛 경로가 따로 있다(partial-loss-alert PRD §7) — 한 경로만 검증하면 다른 경로가 빠진다
- 마이크 세션이 RTMP 와 같은 STT·publish 경로를 타는지는 확인하지 않았다 — 설계에서 확인하고, 다르면 두 경로 모두 FR-5 를 만족해야 한다
- 대시보드 회귀 테스트: `services/python/tests/test_perf_dashboard.py` (지표 이름 계약 · node 지표 목록 상수 `NODE_METRIC_NAMES`)
- 운영 런북: `.claude/skills/watch-service/SKILL.md` 등이 `monitor.neemba.app` 을 모니터 주소로 안내한다 (10장)

## 9. 성공 지표
- dev 실물: 대시보드 한 화면(1280px·390px)에서 지연 패널·세션 메시지 표·시계열이 함께 보이는 스크린샷
- prod 예배: 지연 패널에 언어별 선이 그려지고, 문장 5개를 골라 node 로그의 확정 시각과 python `hub: broadcast` 시각 차이가 패널 값 범위와 어긋나지 않는다 (같은 시스템의 기록끼리 대조라 독립 근거는 아니다 — 하한 확인용)

## 10. 결정 필요
- 지연 패널은 기존 DeepL 패널 관례대로 p50·p95·p99 를 그리나? — 아니오면 설계가 다른 집계를 제안한다
- 대시보드 자동 새로고침을 지금 값 30초(`perf.json` `refresh`)로 두나? — 아니오면 스크레이프 간격인 15초로 줄인다
- `watch-service` 스킬·런북의 모니터 주소 갱신을 이 기능에 포함하나? — 아니오면 갱신 전까지 런북이 루트 주소를 모니터로 안내한다
- (prod 실측 후) 지연이 임계를 넘으면 Discord 경보를 낼까?
- 메시지 표의 행 수 상한(최근 N 행)을 둘까? — 아니오면 세션 전체 행을 읽어 긴 세션에서 쿼리·렌더 비용이 커진다
