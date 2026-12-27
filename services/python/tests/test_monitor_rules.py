"""알림 사이드카 규칙 엔진(infra/monitor/monitor.py evaluate) 테스트.

사이드카는 앱 코드가 아니라 infra 스크립트지만, 규칙·dedup 로직은
순수 함수라 여기(CI python-test)에 편입해 회귀를 막는다.
"""
import importlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[3] / 'infra' / 'monitor'))

import monitor  # noqa: E402
from monitor import evaluate  # noqa: E402

T0 = 1_800_000_000.0


def samples(**over):
    base = {
        'neemba_hub_active_session': 1.0,
        'neemba_hub_last_broadcast_timestamp_seconds': T0 - 10,
        'neemba_hub_send_failed_total': 0.0,
        'neemba_nats_connected': 1.0,
        'neemba_consumer_unparseable_total': 0.0,
        'neemba_stt_paused': 0.0,
        'neemba_ffmpeg_stale_total': 0.0,
        'neemba_publish_buffer_dropped_total': 0.0,
        'neemba_rtmp_auth_enabled': 1.0,
        '_scrape_ok': 1.0,
    }
    base.update(over)
    return base


# AC-12: 아래부터 test_auto_stop_ignores_counter_reset_from_node_restart 까지
# 기존 23건은 heartbeat-alert 변경 후에도 본문·기대값 수정 없이 통과해야 한다
# (회귀 기준 — 구현 전에도 통과한다).
def test_heartbeat_fires_only_while_session_active():
    stale = samples(neemba_hub_last_broadcast_timestamp_seconds=T0 - 300)

    state, alerts = evaluate({}, stale, now=T0)
    assert any('심장박동' in a for a in alerts)

    idle = samples(neemba_hub_active_session=0.0,
                   neemba_hub_last_broadcast_timestamp_seconds=T0 - 300)
    state, alerts = evaluate({}, idle, now=T0)
    assert alerts == []


def test_condition_alert_dedups_then_recovers_with_duration():
    stale = samples(neemba_hub_last_broadcast_timestamp_seconds=T0 - 300)

    state, alerts = evaluate({}, stale, now=T0)
    assert len(alerts) == 1

    # 같은 장애 지속 → 침묵
    state, alerts = evaluate(state, stale, now=T0 + 60)
    assert alerts == []

    # 복구 → 지속시간 포함 1회
    state, alerts = evaluate(state, samples(), now=T0 + 120)
    assert len(alerts) == 1
    assert '복구' in alerts[0]


def test_condition_reminder_after_30min():
    stale = samples(neemba_hub_last_broadcast_timestamp_seconds=T0 - 300)
    state, _ = evaluate({}, stale, now=T0)

    stale2 = samples(neemba_hub_last_broadcast_timestamp_seconds=T0 - 300)
    state, alerts = evaluate(state, stale2, now=T0 + 1801)
    assert len(alerts) == 1
    assert '지속' in alerts[0]


def fresh(now, **over):
    # 심장박동 규칙이 끼어들지 않도록 broadcast 를 now 기준으로 신선하게 유지
    return samples(neemba_hub_last_broadcast_timestamp_seconds=now - 10, **over)


def test_counter_increase_fires_once_then_cooldown_accumulates():
    state, alerts = evaluate({}, fresh(T0), now=T0)
    assert alerts == []

    state, alerts = evaluate(
        state, fresh(T0 + 60, neemba_hub_send_failed_total=2.0), now=T0 + 60)
    assert any('send' in a for a in alerts)

    # 쿨다운 내 추가 증가 → 침묵
    state, alerts = evaluate(
        state, fresh(T0 + 120, neemba_hub_send_failed_total=5.0), now=T0 + 120)
    assert alerts == []

    # 쿨다운 경과 후 → 누적 delta 보고
    state, alerts = evaluate(
        state, fresh(T0 + 800, neemba_hub_send_failed_total=6.0), now=T0 + 800)
    assert len(alerts) == 1 and '4' in alerts[0]


def test_counter_ignored_while_session_inactive():
    state, _ = evaluate({}, samples(), now=T0)
    idle_bump = samples(neemba_hub_active_session=0.0,
                        neemba_hub_send_failed_total=3.0)
    state, alerts = evaluate(state, idle_bump, now=T0 + 60)
    assert alerts == []


def test_auth_disabled_alerts_on_daily_tick_only():
    state, alerts = evaluate(
        {}, fresh(T0, neemba_rtmp_auth_enabled=0.0), now=T0)
    assert any('인증' in a for a in alerts)  # 첫 실행 = 일일 틱

    state, alerts = evaluate(
        state, fresh(T0 + 3600, neemba_rtmp_auth_enabled=0.0), now=T0 + 3600)
    assert alerts == []  # 하루 안 지남 → 침묵

    state, alerts = evaluate(
        state, fresh(T0 + 86401, neemba_rtmp_auth_enabled=0.0), now=T0 + 86401)
    assert len(alerts) == 1  # 다음 일일 틱


def test_daily_tick_not_burned_by_scrape_failure():
    # 부팅 직후 앱 재시작 등으로 첫 틱이 scrape 실패면, 일일 틱을 소모하지
    # 않고 다음 정상 틱에서 daily 규칙(auth)이 발화해야 한다.
    state, alerts = evaluate({}, {'_scrape_ok': 0.0}, now=T0)
    assert alerts == []

    state, alerts = evaluate(
        state, fresh(T0 + 60, neemba_rtmp_auth_enabled=0.0), now=T0 + 60)
    assert any('인증' in a for a in alerts)


def test_scrape_failure_fires_after_two_consecutive_misses():
    state, _ = evaluate({}, samples(), now=T0)  # active 기억됨

    down = {'_scrape_ok': 0.0}
    # 1회 실패는 일시 타임아웃일 수 있음 → 침묵
    state, alerts = evaluate(state, down, now=T0 + 60)
    assert alerts == []
    # 2연속 실패 → 발화
    state, alerts = evaluate(state, down, now=T0 + 120)
    assert any('metrics' in a for a in alerts)

    # 비활성 상태에서 스크레이프 실패 → GHA health-watch 몫, 침묵
    state2, _ = evaluate({}, samples(neemba_hub_active_session=0.0), now=T0)
    state2, alerts = evaluate(state2, down, now=T0 + 60)
    state2, alerts = evaluate(state2, down, now=T0 + 120)
    assert alerts == []


def test_STT가_일시정지_상태면_심장박동_경보가_뜨지_않아야_한다():
    # 세션은 stop 호출 전까지 active 로 남는다 — 방송이 끝나 오디오가 끊긴
    # 상태를 번역 끊김으로 오인하면 안 된다.
    paused = samples(neemba_hub_last_broadcast_timestamp_seconds=T0 - 300,
                     neemba_stt_paused=1.0)

    _, alerts = evaluate({}, paused, now=T0)

    assert not any('심장박동' in a for a in alerts)
    assert any('송출 중단' in a for a in alerts)


# --- sessionId 라벨드 stt_paused (게이지 라벨화 계획) --------------------------
# node 가 세션별 시리즈를 노출하면 fetch_metrics 는 exposition 라인 통째로
# 키를 잡으므로 samples 의 키가 'neemba_stt_paused{sessionId="..."}' 가 된다.

def _stt_series(session_id):
    return f'neemba_stt_paused{{sessionId="{session_id}"}}'


def labelled(paused_by_session, **over):
    s = samples(**over)
    del s['neemba_stt_paused']
    for session_id, value in paused_by_session.items():
        s[_stt_series(session_id)] = value
    return s


def test_일부_세션만_일시정지면_심장박동_경보를_억제하지_않아야_한다():
    # 마이크 세션 하나가 오디오를 잃어도 RTMP 세션이 살아 있으면 번역은
    # 나와야 정상이다 — 전 세션이 멈춘 게 아니면 침묵은 장애다.
    partial = labelled(
        {'rtmp': 0.0, 'mic': 1.0},
        neemba_hub_last_broadcast_timestamp_seconds=T0 - 300)

    _, alerts = evaluate({}, partial, now=T0)

    assert any('심장박동' in a for a in alerts)


def test_모든_세션이_일시정지면_심장박동_경보를_억제해야_한다():
    # 전 세션 무오디오 = 방송 종료 수순. 번역이 없는 게 당연하다.
    all_paused = labelled(
        {'rtmp': 1.0, 'mic': 1.0},
        neemba_hub_last_broadcast_timestamp_seconds=T0 - 300)

    _, alerts = evaluate({}, all_paused, now=T0)

    assert not any('심장박동' in a for a in alerts)


def test_stt_시리즈가_하나도_없으면_심장박동_억제가_없어야_한다():
    # 라벨드 게이지는 세션이 없으면 시리즈가 0줄이다. 세션이 활성인데 첫
    # 번역이 영영 안 오는 경우를 빈 시리즈의 공허참(all)으로 삼키면 안 된다.
    no_series = labelled(
        {}, neemba_hub_last_broadcast_timestamp_seconds=T0 - 300)

    _, alerts = evaluate({}, no_series, now=T0)

    assert any('심장박동' in a for a in alerts)


def test_어느_세션이든_일시정지면_송출_중단_정보_알림이_떠야_한다():
    partial = labelled(
        {'rtmp': 0.0, 'mic': 1.0},
        neemba_hub_last_broadcast_timestamp_seconds=T0 - 10)

    _, alerts = evaluate({}, partial, now=T0)

    assert any('송출 중단' in a for a in alerts)


def test_ffmpeg_정체는_유예_안에서는_보고하지_않아야_한다():
    state, _ = evaluate({}, fresh(T0), now=T0)

    state, alerts = evaluate(
        state, fresh(T0 + 60, neemba_ffmpeg_stale_total=4.0), now=T0 + 60)

    assert not any('ffmpeg' in a for a in alerts)


def test_유예_중_STT가_멈추면_ffmpeg_정체를_폐기해야_한다():
    state, _ = evaluate({}, fresh(T0), now=T0)
    state, _ = evaluate(
        state, fresh(T0 + 60, neemba_ffmpeg_stale_total=4.0), now=T0 + 60)

    state, alerts = evaluate(
        state,
        fresh(T0 + 120, neemba_ffmpeg_stale_total=4.0, neemba_stt_paused=1.0),
        now=T0 + 120)

    assert not any('ffmpeg' in a for a in alerts)

    # 오디오가 돌아와도 폐기된 delta 가 되살아나면 안 된다
    state, alerts = evaluate(
        state, fresh(T0 + 300, neemba_ffmpeg_stale_total=4.0), now=T0 + 300)
    assert not any('ffmpeg' in a for a in alerts)


def test_유예_중_다른_세션만_일시정지면_ffmpeg_정체를_폐기하지_않아야_한다():
    # 계획 §4 함정: any-of 억제였다면 마이크 세션의 pause 가 RTMP 세션의
    # 진짜 수신 정체 경보까지 삼킨다. 전 세션 pause 일 때만 방송 종료로 본다.
    state, _ = evaluate({}, fresh(T0), now=T0)
    state, _ = evaluate(
        state, fresh(T0 + 60, neemba_ffmpeg_stale_total=4.0), now=T0 + 60)

    partial = labelled(
        {'rtmp': 0.0, 'mic': 1.0},
        neemba_hub_last_broadcast_timestamp_seconds=T0 + 180 - 10,
        neemba_ffmpeg_stale_total=4.0)
    state, alerts = evaluate(state, partial, now=T0 + 180)

    assert any('ffmpeg' in a for a in alerts)


def test_유예_중_모든_세션이_일시정지면_ffmpeg_정체를_폐기해야_한다():
    state, _ = evaluate({}, fresh(T0), now=T0)
    state, _ = evaluate(
        state, fresh(T0 + 60, neemba_ffmpeg_stale_total=4.0), now=T0 + 60)

    all_paused = labelled(
        {'rtmp': 1.0, 'mic': 1.0},
        neemba_hub_last_broadcast_timestamp_seconds=T0 + 120 - 10,
        neemba_ffmpeg_stale_total=4.0)
    state, alerts = evaluate(state, all_paused, now=T0 + 120)

    assert not any('ffmpeg' in a for a in alerts)


def test_STT가_정상인데_ffmpeg_정체가_유예를_넘기면_보고해야_한다():
    state, _ = evaluate({}, fresh(T0), now=T0)
    state, _ = evaluate(
        state, fresh(T0 + 60, neemba_ffmpeg_stale_total=4.0), now=T0 + 60)

    # 증가가 멈춰도 유예가 지나면 붙들고 있던 delta 를 보고한다
    state, alerts = evaluate(
        state, fresh(T0 + 180, neemba_ffmpeg_stale_total=4.0), now=T0 + 180)

    stale_alert = next((a for a in alerts if 'ffmpeg' in a), None)
    assert stale_alert is not None
    assert '4' in stale_alert
AUTO_STOP = 'neemba_session_stopped_total{reason="publisher_done"}'


def test_auto_stop_alerts_even_after_session_went_inactive():
    # 자동 종료는 세션이 닫힌 뒤에 관측된다 — COUNTER_RULES 의 활성 게이트를
    # 통과할 수 없으므로 info 규칙이 따로 있어야 한다.
    state, alerts = evaluate({}, samples(**{AUTO_STOP: 0.0}), now=T0)
    assert alerts == []

    stopped = samples(neemba_hub_active_session=0.0, **{AUTO_STOP: 1.0})
    state, alerts = evaluate(state, stopped, now=T0 + 60)
    assert any('자동 종료' in a for a in alerts)


NO_PUBLISHER_STOP = 'neemba_session_stopped_total{reason="no_publisher"}'


def test_no_publisher_stop_is_reported_separately():
    # 2026-08-24 인시던트: 방송 없이 열린 세션이 스스로 닫힌다. 이걸 알리지
    # 않으면 운영자가 받는 유일한 신호가 stt_paused 시리즈 소멸로 인한
    # '✅ 복구' 뿐인데, 그건 "오디오가 돌아왔다"로 읽힌다.
    state, alerts = evaluate({}, samples(**{NO_PUBLISHER_STOP: 0.0}), now=T0)
    assert alerts == []

    stopped = samples(neemba_hub_active_session=0.0, **{NO_PUBLISHER_STOP: 1.0})
    state, alerts = evaluate(state, stopped, now=T0 + 60)

    alert = next((a for a in alerts if '방송 없음' in a), None)
    assert alert is not None
    # 정상 종료 문구와 섞이면 안 된다 — '방송 종료'는 실제 방송이 끝났다는 뜻이다.
    assert '방송 종료' not in alert


def test_no_publisher_stop_does_not_fire_the_normal_stop_rule():
    # 두 규칙이 같은 메트릭 이름을 라벨만 달리 쓴다. 라벨을 흘리면 방송 없이
    # 닫힌 세션이 '방송 종료' 로 보고돼 §운영 휴리스틱이 무너진다.
    state, alerts = evaluate(
        {}, samples(**{AUTO_STOP: 0.0, NO_PUBLISHER_STOP: 0.0}), now=T0)
    assert alerts == []

    stopped = samples(neemba_hub_active_session=0.0,
                      **{AUTO_STOP: 0.0, NO_PUBLISHER_STOP: 1.0})
    state, alerts = evaluate(state, stopped, now=T0 + 60)
    assert not any('방송 종료' in a for a in alerts)


NO_AUDIO_STOP = 'neemba_session_stopped_total{reason="no_audio"}'


def test_소리가_없어_닫히면_전용_알림만_한_번_보내야_한다():
    # Arrange
    zero = {AUTO_STOP: 0.0, NO_PUBLISHER_STOP: 0.0, NO_AUDIO_STOP: 0.0}
    state, alerts = evaluate({}, samples(**zero), now=T0)
    assert alerts == []
    stopped = samples(neemba_hub_active_session=0.0,
                      **{**zero, NO_AUDIO_STOP: 1.0})

    # Act
    state, first = evaluate(state, stopped, now=T0 + 60)
    state, second = evaluate(state, stopped, now=T0 + 120)

    # Assert
    assert len(first) == 1
    assert '소리가 1시간 없어 세션을 정리' in first[0]
    assert first[0].startswith('ℹ️')
    assert '방송 종료' not in first[0]
    assert '방송 없음' not in first[0]
    assert second == []


@pytest.mark.parametrize('metric', [AUTO_STOP, NO_PUBLISHER_STOP])
def test_다른_사유로_닫히면_소리_없음_알림이_나가지_않아야_한다(metric):
    state, _ = evaluate({}, samples(**{metric: 0.0, NO_AUDIO_STOP: 0.0}), now=T0)

    _, alerts = evaluate(
        state,
        samples(neemba_hub_active_session=0.0,
                **{metric: 1.0, NO_AUDIO_STOP: 0.0}),
        now=T0 + 60)

    assert len(alerts) == 1
    assert '소리가 1시간 없어' not in alerts[0]


def test_auto_stop_does_not_repeat_without_a_new_increase():
    state, _ = evaluate({}, samples(**{AUTO_STOP: 0.0}), now=T0)
    state, alerts = evaluate(state, samples(**{AUTO_STOP: 1.0}), now=T0 + 60)
    assert len(alerts) == 1

    state, alerts = evaluate(state, samples(**{AUTO_STOP: 1.0}), now=T0 + 120)
    assert alerts == []


def test_auto_stop_ignores_counter_reset_from_node_restart():
    state, _ = evaluate({}, samples(**{AUTO_STOP: 3.0}), now=T0)
    state, alerts = evaluate(state, samples(**{AUTO_STOP: 0.0}), now=T0 + 60)
    assert alerts == []


# --- heartbeat-alert: 세션 시작 직후 오탐 제거 ---------------------------------
# 2026-11-22: 세션 시작 2초 뒤 tick 에서 "44977초째 번역 없음" 이 울렸다.
# 판정이 세션 시작 시각을 안 보고 now - last_broadcast 만 봤기 때문이다.
# monitor 가 관측한 비활성→활성 전이 시각(state['_active_since'])으로 gap 을 자른다.

OLD_BROADCAST = T0 - 44977  # 전날 예배의 마지막 번역


def _hb(alerts):
    return [a for a in alerts if '심장박동' in a]


def _idle(**over):
    return samples(neemba_hub_active_session=0.0, **over)


def _live_old(**over):
    return samples(neemba_hub_last_broadcast_timestamp_seconds=OLD_BROADCAST,
                   **over)


# AC-1
def test_first_active_tick_after_idle_tick_does_not_fire_heartbeat():
    # Arrange
    state, _ = evaluate({}, _idle(
        neemba_hub_last_broadcast_timestamp_seconds=OLD_BROADCAST), now=T0)

    # Act
    state, alerts = evaluate(state, _live_old(), now=T0 + 60)

    # Assert
    assert _hb(alerts) == []
    assert state['_active_since'] == T0 + 60


# AC-2
def test_heartbeat_gap_is_measured_from_observed_session_start():
    # Arrange
    state, _ = evaluate({}, _idle(
        neemba_hub_last_broadcast_timestamp_seconds=OLD_BROADCAST), now=T0)
    state, _ = evaluate(state, _live_old(), now=T0 + 60)
    state, alerts_180 = evaluate(state, _live_old(), now=T0 + 60 + 180)

    # Act
    state, alerts = evaluate(state, _live_old(), now=T0 + 60 + 240)

    # Assert
    assert _hb(alerts_180) == []  # 180 > 180 은 거짓
    hb = _hb(alerts)
    assert len(hb) == 1
    assert '240초째' in hb[0]
    assert '44977' not in hb[0]


# AC-3
def test_unobserved_transition_keeps_last_broadcast_judgement():
    # Arrange — 빈 state = 활성 중 첫 부팅: 전이를 못 봤다 (확정 결정 2)
    stale = samples(neemba_hub_last_broadcast_timestamp_seconds=T0 - 300)

    # Act
    state, alerts = evaluate({}, stale, now=T0)

    # Assert
    assert len(_hb(alerts)) == 1
    assert '300초째' in _hb(alerts)[0]
    assert state['_active_since'] == 0.0


# AC-4
def test_idle_tick_resets_active_since_and_next_session_restarts_it():
    # Arrange
    state, _ = evaluate({}, _idle(), now=T0)
    state, _ = evaluate(state, _live_old(), now=T0 + 60)
    assert state['_active_since'] == T0 + 60

    # Act
    state, _ = evaluate(state, _idle(
        neemba_hub_last_broadcast_timestamp_seconds=OLD_BROADCAST), now=T0 + 600)
    idle_since = state['_active_since']
    state, alerts = evaluate(state, _live_old(), now=T0 + 660)

    # Assert
    assert idle_since == 0.0
    assert state['_active_since'] == T0 + 660
    assert _hb(alerts) == []


# AC-5
def test_scrape_failure_tick_keeps_active_since():
    # Arrange
    state, _ = evaluate({}, _idle(), now=T0)
    state, _ = evaluate(state, _live_old(), now=T0 + 60)

    # Act
    state, _ = evaluate(state, {'_scrape_ok': 0.0}, now=T0 + 120)
    since_after_failure = state['_active_since']
    state, alerts = evaluate(state, _live_old(), now=T0 + 180)

    # Assert
    assert since_after_failure == T0 + 60
    assert state['_active_since'] == T0 + 60
    assert _hb(alerts) == []


# --- heartbeat-alert: 세션별 청취자 0명 알림 -----------------------------------
# python 허브가 세션별 시리즈 neemba_hub_session_listeners{sessionId} 와
# neemba_hub_undelivered_total{sessionId} 를 낸다. fetch_metrics 는 exposition
# 라인을 통째로 키로 쓰므로 samples 키는 아래 L()/U() 꼴이다.

S1 = 'alpha-session-1'   # 앞 8자 'alpha-se'
S2 = 'bravo-session-2'   # 앞 8자 'bravo-se'


def L(sid):
    return f'neemba_hub_session_listeners{{sessionId="{sid}"}}'


def U(sid):
    return f'neemba_hub_undelivered_total{{sessionId="{sid}"}}'


def sess(now, listeners=None, undelivered=None, **over):
    """세션별 시리즈가 붙은 samples. broadcast 는 신선하게(심장박동 비개입)."""
    s = fresh(now, **over)
    for sid, v in (listeners or {}).items():
        s[L(sid)] = float(v)
    for sid, v in (undelivered or {}).items():
        s[U(sid)] = float(v)
    return s


def _nl(alerts):
    return [a for a in alerts if '청취자 0명' in a]


def _recovered(alerts):
    return [a for a in alerts if 'no_listeners 복구' in a]


def _run(state, ticks):
    """ticks = [(now, samples)] 를 차례로 evaluate. (state, [alerts...])."""
    out = []
    for now, s in ticks:
        state, alerts = evaluate(state, s, now=now)
        out.append(alerts)
    return state, out


def _zero_ticks(start, steps, sid=S1, u0=0, inc=1, **over):
    """sid 가 0명인 채 매 60초 U 가 inc 씩 느는 tick 들 (start 포함 steps 개)."""
    return [(start + 60 * i,
             sess(start + 60 * i, {sid: 0}, {sid: u0 + inc * i}, **over))
            for i in range(steps)]


def _armed_state(sids=(S1,), undelivered=None, now=T0 - 60):
    """State after one active tick that observed >=1 listener on each sid.

    monitor-alert-arming: a zero-listener interval only opens for sessions that
    have had a listener at least once, so scenarios that expect the alert start
    from this arming tick.
    """
    state, _ = evaluate({}, sess(now, {sid: 1 for sid in sids}, undelivered),
                        now=now)
    return state


@pytest.fixture
def n300(monkeypatch):
    # Pins the threshold the pre-arming tests were written against ('300초째').
    monkeypatch.setattr(monitor, 'NO_LISTENER_SECONDS', 300)


@pytest.fixture
def n600(monkeypatch):
    # Pins the new default so a CI env value cannot move the expectations.
    monkeypatch.setattr(monitor, 'NO_LISTENER_SECONDS', 600)


# AC-6
def test_zero_listeners_under_threshold_does_not_alert(n300):
    # Arrange — T0 ~ T0+240 (0명 구간 240초)
    ticks = _zero_ticks(T0, 5)

    # Act
    _, outs = _run(_armed_state(undelivered={S1: 0}), ticks)

    # Assert
    assert all(_nl(a) == [] for a in outs)


# AC-7
def test_zero_listeners_over_threshold_with_drops_alerts_once(n300):
    # Arrange — T0 ~ T0+300, U 0→5
    ticks = _zero_ticks(T0, 6)

    # Act
    state, outs = _run(_armed_state(undelivered={S1: 0}), ticks)
    state, next_alerts = evaluate(
        state, sess(T0 + 360, {S1: 0}, {S1: 6}), now=T0 + 360)

    # Assert
    assert all(_nl(a) == [] for a in outs[:-1])
    fired = _nl(outs[-1])
    assert len(fired) == 1
    assert S1[:8] in fired[0]
    assert '5건' in fired[0]
    assert '300초째' in fired[0]
    assert _hb(outs[-1]) == []
    assert _nl(next_alerts) == []


# AC-8
def test_listener_return_recovers_and_next_zero_interval_restarts(n300):
    # Arrange — 발화까지
    state, _ = _run(_armed_state(undelivered={S1: 0}), _zero_ticks(T0, 6))

    # Act
    state, back = evaluate(
        state, sess(T0 + 360, {S1: 1}, {S1: 5}), now=T0 + 360)
    state, outs_again = _run(state, _zero_ticks(T0 + 420, 5, u0=6))  # ~T0+660
    state, at_300 = evaluate(
        state, sess(T0 + 720, {S1: 0}, {S1: 11}), now=T0 + 720)

    # Assert
    assert len(_recovered(back)) == 1
    assert _nl(back) == []
    assert all(_nl(a) == [] for a in outs_again)  # 재시작 후 240초
    fired = _nl(at_300)
    assert len(fired) == 1 and '5건' in fired[0]


# AC-9
def test_global_listener_gauge_alone_never_fires_no_listeners():
    # Arrange — 구버전 python: 세션별 시리즈 없음
    ticks = [(T0 + 60 * i,
              fresh(T0 + 60 * i, neemba_hub_listeners=0.0,
                    neemba_hub_undelivered_total=float(i)))
             for i in range(8)]

    # Act
    _, outs = _run({}, ticks)

    # Assert
    assert all(_nl(a) == [] for a in outs)


# AC-10
def test_heartbeat_suppressed_while_only_session_has_no_listeners():
    # Arrange
    s = sess(T0, {S1: 0}, {S1: 0})
    # sess() 는 broadcast 를 신선하게 두므로 묵힌다
    s['neemba_hub_last_broadcast_timestamp_seconds'] = T0 - 300

    # Act
    _, alerts = evaluate({}, s, now=T0)

    # Assert
    assert _hb(alerts) == []


# AC-11
def test_zero_listeners_while_inactive_does_not_alert(n300):
    # Arrange
    ticks = _zero_ticks(T0, 8, neemba_hub_active_session=0.0)

    # Act
    _, outs = _run(_armed_state(undelivered={S1: 0}), ticks)

    # Assert
    assert all(_nl(a) == [] for a in outs)


# AC-13
def test_zero_listeners_without_dropped_translation_does_not_alert(n300):
    # Arrange — U 가 구간 내내 3 그대로
    ticks = _zero_ticks(T0, 8, u0=3, inc=0)

    # Act
    _, outs = _run(_armed_state(undelivered={S1: 3}), ticks)

    # Assert
    assert all(_nl(a) == [] for a in outs)


# AC-13
def test_zero_listeners_without_undelivered_series_does_not_alert(n300):
    # Arrange — U 키 자체가 없음
    ticks = [(T0 + 60 * i, sess(T0 + 60 * i, {S1: 0})) for i in range(8)]

    # Act
    _, outs = _run(_armed_state(), ticks)

    # Assert
    assert all(_nl(a) == [] for a in outs)


# AC-14
def test_undelivered_counter_reset_rebases_without_alert(n300):
    # Arrange — 50 에서 python 재시작으로 2 로 리셋, 이후 2→5
    values = [50, 50, 2, 3, 4, 5]
    ticks = [(T0 + 60 * i, sess(T0 + 60 * i, {S1: 0}, {S1: v}))
             for i, v in enumerate(values)]

    # Act
    _, outs = _run(_armed_state(undelivered={S1: 50}), ticks)

    # Assert
    assert all(_nl(a) == [] for a in outs[:-1])
    fired = _nl(outs[-1])
    assert len(fired) == 1
    assert '3건' in fired[0]


# AC-15
def test_evaluate_does_not_inject_keys_into_caller_samples():
    # Arrange
    state, _ = _run({}, _zero_ticks(T0, 5))
    s = sess(T0 + 300, {S1: 0}, {S1: 5})
    keys_before = set(s)

    # Act
    evaluate(state, s, now=T0 + 300)

    # Assert
    assert set(s) == keys_before
    assert '_active_since' not in s
    assert '_no_listener_offenders' not in s


# AC-16
def test_one_unattended_session_alerts_even_when_another_has_listeners(n300):
    # Arrange — 전역 합계라면 2 라서 못 잡는 경우
    ticks = [(T0 + 60 * i,
              sess(T0 + 60 * i, {S1: 2, S2: 0}, {S1: 0, S2: i}))
             for i in range(6)]

    # Act
    _, outs = _run(_armed_state((S1, S2), {S1: 0, S2: 0}), ticks)

    # Assert
    fired = _nl(outs[-1])
    assert len(fired) == 1
    assert S2[:8] in fired[0]
    assert S1[:8] not in fired[0]
    assert '5건' in fired[0]


# AC-17
def test_heartbeat_not_suppressed_when_some_session_has_listeners():
    # Arrange
    s = sess(T0, {S1: 2, S2: 0}, {S1: 0, S2: 0})
    s['neemba_hub_last_broadcast_timestamp_seconds'] = T0 - 300

    # Act
    _, alerts = evaluate({}, s, now=T0)

    # Assert
    assert len(_hb(alerts)) == 1


# AC-18
def test_undelivered_of_other_session_does_not_count(n300):
    # Arrange — s1: 0명 360초지만 U 불변. s2: T0+120 부터 0명(240초), U 증가
    ticks = []
    for i in range(7):
        now = T0 + 60 * i
        listeners, undelivered = {S1: 0}, {S1: 7}
        if i >= 2:
            listeners[S2] = 0
            undelivered[S2] = (i - 2) * 3
        ticks.append((now, sess(now, listeners, undelivered)))

    # Act
    _, outs = _run(_armed_state((S1, S2), {S1: 7, S2: 0}), ticks)

    # Assert
    assert all(_nl(a) == [] for a in outs)


# AC-19
def test_session_series_disappearing_recovers_and_clears_tracking(n300):
    # Arrange — s1 발화까지
    state, outs = _run(_armed_state(undelivered={S1: 0}), _zero_ticks(T0, 6))
    assert len(_nl(outs[-1])) == 1

    # Act — 세션 해제로 s1 시리즈가 /metrics 에서 사라짐
    state, alerts = evaluate(state, fresh(T0 + 360), now=T0 + 360)

    # Assert
    assert len(_recovered(alerts)) == 1
    assert S1 not in state.get('_listeners_zero', {})


# AC-20
def test_sessions_crossing_together_are_reported_in_one_alert(n300):
    # Arrange — s1 +5, s2 +10 (같은 tick 에 함께 300초)
    ticks = [(T0 + 60 * i,
              sess(T0 + 60 * i, {S1: 0, S2: 0}, {S1: i, S2: 2 * i}))
             for i in range(6)]

    # Act
    _, outs = _run(_armed_state((S1, S2), {S1: 0, S2: 0}), ticks)

    # Assert
    fired = _nl(outs[-1])
    assert len(fired) == 1
    assert S1[:8] in fired[0]
    assert S2[:8] in fired[0]
    assert '15건' in fired[0]


# --- 설계 경계 (검증 기준 밖) --------------------------------------------------

def test_zero_interval_base_filled_when_undelivered_appears_later(n300):
    # Arrange — 0명 첫 tick 에 U 키가 없으면 base=None, 다음 tick 의 값으로 채움
    ticks = [(T0, sess(T0, {S1: 0}))]
    ticks += [(T0 + 60 * i, sess(T0 + 60 * i, {S1: 0}, {S1: i - 1}))
              for i in range(1, 6)]  # U: 0,1,2,3,4

    # Act
    _, outs = _run(_armed_state(), ticks)

    # Assert
    fired = _nl(outs[-1])
    assert len(fired) == 1
    assert '4건' in fired[0]


def test_scrape_failure_inside_zero_interval_keeps_interval_start(n300):
    # Arrange
    ticks = _zero_ticks(T0, 4)  # ~T0+180
    ticks.append((T0 + 240, {'_scrape_ok': 0.0}))
    ticks.append((T0 + 300, sess(T0 + 300, {S1: 0}, {S1: 5})))

    # Act
    state, outs = _run(_armed_state(undelivered={S1: 0}), ticks)

    # Assert
    fired = _nl(outs[-1])
    assert len(fired) == 1
    assert '300초째' in fired[0] and '5건' in fired[0]


def test_going_inactive_clears_zero_interval_tracking():
    # Arrange
    state, _ = _run(_armed_state(undelivered={S1: 0}), _zero_ticks(T0, 3))
    assert S1 in state['_listeners_zero']

    # Act
    state, _ = evaluate(state, _idle(), now=T0 + 180)

    # Assert
    assert state['_listeners_zero'] == {}


def test_empty_session_series_does_not_suppress_heartbeat():
    # Arrange — 세션별 시리즈 0개: all-of 공허참으로 억제하면 안 된다
    s = samples(neemba_hub_last_broadcast_timestamp_seconds=T0 - 300,
                neemba_hub_listeners=0.0)

    # Act
    _, alerts = evaluate({}, s, now=T0)

    # Assert
    assert len(_hb(alerts)) == 1


def test_session_series_parser_ignores_unlabelled_and_created_keys():
    # Arrange
    from monitor import UNDELIVERED, _session_series
    s = {
        U(S1): 4.0,
        'neemba_hub_undelivered_total': 99.0,
        f'neemba_hub_undelivered_created{{sessionId="{S1}"}}': 1.8e9,
        f'neemba_hub_undelivered_total_created{{sessionId="{S2}"}}': 1.8e9,
        L(S2): 0.0,
    }

    # Act
    got = _session_series(s, UNDELIVERED)

    # Assert
    assert got == {S1: 4.0}


def test_created_series_does_not_inflate_dropped_count(n300):
    # Arrange — Counter 의 _created 시리즈(타임스탬프 값)가 섞여 들어와도
    ticks = []
    for now, s in _zero_ticks(T0, 6):
        s[f'neemba_hub_undelivered_created{{sessionId="{S1}"}}'] = T0 - 5
        ticks.append((now, s))

    # Act
    _, outs = _run(_armed_state(undelivered={S1: 0}), ticks)

    # Assert
    fired = _nl(outs[-1])
    assert len(fired) == 1 and '5건' in fired[0]


# --- monitor-alert-arming: no_listeners 무장 · active 게이트 복구 ----------------
# 정본 docs/prd/monitor-alert-arming.md. 청취자를 한 번이라도 관측한 세션
# (state['_listeners_seen'])만 0명 구간을 연다. 기본 임계값은 600초.
# nats_down(gate 'active') 은 세션이 비활성이어도 발화 중이면 복구만 판정한다.

def _nats(alerts):
    return [a for a in alerts if 'NATS 연결 끊김' in a]


def _idle_fresh(now, **over):
    return fresh(now, neemba_hub_active_session=0.0, **over)


def _seen_then_zero(zero_ticks):
    """T0: S1 1 listener (U 0); T0+60*i (i=1..zero_ticks): 0 listeners, U=i."""
    return [(T0, sess(T0, {S1: 1}, {S1: 0}))] + [
        (T0 + 60 * i, sess(T0 + 60 * i, {S1: 0}, {S1: i}))
        for i in range(1, zero_ticks + 1)]


def _nats_down_then_idle():
    """Active tick at T0 (daily consumed), nats_down fires at T0+60."""
    state, _ = evaluate({}, fresh(T0), now=T0)
    state, alerts = evaluate(
        state, fresh(T0 + 60, neemba_nats_connected=0.0), now=T0 + 60)
    assert len(_nats(alerts)) == 1
    return state


# AC-21
def test_never_seen_session_with_zero_listeners_900s_does_not_alert(n600):
    # Arrange — 앱을 열기 전 구간: 청취자를 한 번도 관측 못 함, 매 틱 폐기 +1
    ticks = [(T0 + 60 * i, sess(T0 + 60 * i, {S1: 0}, {S1: i}))
             for i in range(16)]  # T0 ~ T0+900

    # Act
    state, outs = _run({}, ticks)

    # Assert
    assert all(_nl(a) == [] for a in outs)
    assert state['_listeners_zero'] == {}
    assert state['_listeners_seen'] == {}


# AC-22
def test_seen_session_zero_for_600s_with_drops_alerts_once(n600):
    # Arrange
    ticks = _seen_then_zero(12)  # 0명 T0+60 ~ T0+720

    # Act
    state, outs = _run({}, ticks)

    # Assert
    assert all(_nl(a) == [] for a in outs[:11])  # ~T0+600 (0명 540초)
    fired = _nl(outs[11])                          # T0+660 (0명 600초)
    assert len(fired) == 1
    assert '600초째' in fired[0]
    assert '10건' in fired[0]
    assert S1[:8] in fired[0]
    assert _nl(outs[12]) == []                     # T0+720 dedup
    assert state['_listeners_seen'] == {S1: T0}


# AC-23
def test_seen_session_zero_for_599s_does_not_alert_but_600s_does(n600):
    # Arrange
    head = [(T0, sess(T0, {S1: 1}, {S1: 0})),
            (T0 + 1, sess(T0 + 1, {S1: 0}, {S1: 0}))]

    # Act
    state_599, outs_599 = _run(
        {}, head + [(T0 + 600, sess(T0 + 600, {S1: 0}, {S1: 5}))])
    _, outs_600 = _run(
        {}, head + [(T0 + 601, sess(T0 + 601, {S1: 0}, {S1: 5}))])

    # Assert
    assert _nl(outs_599[-1]) == []
    fired = _nl(outs_600[-1])
    assert len(fired) == 1
    assert '600초째' in fired[0] and '5건' in fired[0]
    assert state_599['_listeners_seen'] == {S1: T0}


# AC-24
def test_threshold_defaults_to_600_when_env_is_unset(monkeypatch):
    # Arrange
    monkeypatch.delenv('MONITOR_NO_LISTENER_THRESHOLD', raising=False)

    try:
        # Act
        importlib.reload(monitor)
        got = monitor.NO_LISTENER_SECONDS

        # Assert
        assert got == 600
    finally:
        monkeypatch.undo()
        importlib.reload(monitor)


# AC-24
def test_threshold_env_value_overrides_default(monkeypatch):
    # Arrange
    monkeypatch.setenv('MONITOR_NO_LISTENER_THRESHOLD', '420')

    try:
        # Act
        importlib.reload(monitor)
        got = monitor.NO_LISTENER_SECONDS

        # Assert
        assert got == 420
    finally:
        monkeypatch.undo()
        importlib.reload(monitor)


# AC-25
def test_nats_recovery_is_reported_after_session_went_inactive():
    # Arrange — 활성 중 발화, daily 는 T0 에 이미 소비됨
    state = _nats_down_then_idle()

    # Act
    state, still_down = evaluate(
        state, _idle_fresh(T0 + 120, neemba_nats_connected=0.0), now=T0 + 120)
    state, back = evaluate(
        state, _idle_fresh(T0 + 180, neemba_nats_connected=1.0), now=T0 + 180)

    # Assert
    assert still_down == []
    assert back == ['✅ nats_down 복구 (지속 2분 0초)']
    assert state['nats_down']['active'] is False


# AC-26
def test_nats_down_while_inactive_does_not_fire_new_alert():
    # Arrange — 비활성 틱에서 daily 소비
    state, _ = evaluate({}, _idle_fresh(T0), now=T0)

    # Act
    state, alerts = evaluate(
        state, _idle_fresh(T0 + 60, neemba_nats_connected=0.0), now=T0 + 60)

    # Assert
    assert _nats(alerts) == []
    assert alerts == []
    assert state['nats_down']['active'] is False


# AC-27
def test_no_listeners_recovers_on_session_end_and_clears_seen(n600):
    # Arrange — 0명 600초 발화 (T0+660)
    state, outs = _run({}, _seen_then_zero(11))
    assert len(_nl(outs[-1])) == 1

    # Act — 세션 종료: 비활성 + 세션별 시리즈 소멸
    state, alerts = evaluate(state, _idle_fresh(T0 + 720), now=T0 + 720)

    # Assert
    assert _recovered(alerts) == ['✅ no_listeners 복구 (지속 1분 0초)']
    assert state['_listeners_seen'] == {}
    assert state['_listeners_zero'] == {}
    assert state['no_listeners']['active'] is False


# AC-28
def test_nats_down_while_inactive_sends_no_reminder():
    # Arrange
    state = _nats_down_then_idle()

    # Act — 발화 1801초 뒤, 비활성 + 여전히 끊김
    state, alerts = evaluate(
        state, _idle_fresh(T0 + 1861, neemba_nats_connected=0.0), now=T0 + 1861)

    # Assert
    assert alerts == []
    assert state['nats_down']['active'] is True
    assert state['nats_down']['last_alert'] == T0 + 60


# AC-29
def test_scrape_failure_while_inactive_does_not_recover_nats_down():
    # Arrange
    state = _nats_down_then_idle()
    state, _ = evaluate(
        state, _idle_fresh(T0 + 120, neemba_nats_connected=0.0), now=T0 + 120)

    # Act
    state, failed = evaluate(state, {'_scrape_ok': 0.0}, now=T0 + 180)
    state, back = evaluate(
        state, _idle_fresh(T0 + 240, neemba_nats_connected=1.0), now=T0 + 240)

    # Assert
    assert failed == []
    assert back == ['✅ nats_down 복구 (지속 3분 0초)']


# AC-29
def test_scrape_failure_keeps_nats_down_active():
    # Arrange
    state = _nats_down_then_idle()

    # Act
    state, alerts = evaluate(state, {'_scrape_ok': 0.0}, now=T0 + 120)

    # Assert
    assert alerts == []
    assert state['nats_down']['active'] is True


# AC-30 (i)
def test_series_vanishing_while_active_keeps_seen_and_drops_zero_entry(n600):
    # Arrange
    state, _ = evaluate({}, sess(T0, {S1: 1}, {S1: 0}), now=T0)

    # Act — python 재시작 등으로 S1 시리즈가 잠깐 빠짐 (세션은 활성)
    state, _ = evaluate(state, fresh(T0 + 60), now=T0 + 60)

    # Assert
    assert state['_listeners_seen'] == {S1: T0}
    assert S1 not in state['_listeners_zero']


# AC-30 (ii)
def test_series_returning_at_zero_listeners_alerts_after_600s(n600):
    # Arrange
    state, _ = evaluate({}, sess(T0, {S1: 1}, {S1: 0}), now=T0)
    state, _ = evaluate(state, fresh(T0 + 60), now=T0 + 60)
    ticks = [(T0 + 60 * i, sess(T0 + 60 * i, {S1: 0}, {S1: i}))
             for i in range(2, 14)]  # 0명 T0+120 ~ T0+780

    # Act
    state, outs = _run(state, ticks)

    # Assert
    assert all(_nl(a) == [] for a in outs[:10])  # ~T0+660 (0명 540초)
    fired = _nl(outs[10])                          # T0+720 (0명 600초)
    assert len(fired) == 1
    assert '600초째' in fired[0] and '10건' in fired[0]
    assert _nl(outs[11]) == []
    assert state['_listeners_seen'] == {S1: T0}


# AC-30 (iii)
def test_seen_kept_after_series_vanished_is_cleared_on_inactive_tick(n600):
    # Arrange
    state, _ = evaluate({}, sess(T0, {S1: 1}, {S1: 0}), now=T0)
    state, _ = evaluate(state, fresh(T0 + 60), now=T0 + 60)
    assert state['_listeners_seen'] == {S1: T0}

    # Act
    state, _ = evaluate(state, _idle_fresh(T0 + 120), now=T0 + 120)

    # Assert
    assert state['_listeners_seen'] == {}


# AC-30 (iv)
def test_scrape_failure_keeps_seen(n600):
    # Arrange
    state, _ = evaluate({}, sess(T0, {S1: 1}, {S1: 0}), now=T0)

    # Act
    state, _ = evaluate(state, {'_scrape_ok': 0.0}, now=T0 + 60)

    # Assert
    assert state['_listeners_seen'] == {S1: T0}


# --- monitor-alert-arming 경계 (검증 기준 밖) ------------------------------------

def test_seen_keeps_first_observation_time_on_later_listener_ticks(n600):
    # Arrange
    ticks = [(T0, sess(T0, {S1: 1}, {S1: 0})),
             (T0 + 60, sess(T0 + 60, {S1: 3}, {S1: 0})),
             (T0 + 120, sess(T0 + 120, {S1: 1}, {S1: 0}))]

    # Act
    state, _ = _run({}, ticks)

    # Assert
    assert state['_listeners_seen'] == {S1: T0}


def test_only_seen_session_is_reported_when_both_have_zero_listeners(n600):
    # Arrange — S1 은 T0 에 청취자 관측, S2 는 끝까지 한 번도 없음
    ticks = [(T0, sess(T0, {S1: 1, S2: 0}, {S1: 0, S2: 0}))] + [
        (T0 + 60 * i, sess(T0 + 60 * i, {S1: 0, S2: 0}, {S1: i, S2: 2 * i}))
        for i in range(1, 12)]

    # Act
    state, outs = _run({}, ticks)

    # Assert
    fired = _nl(outs[11])  # T0+660
    assert len(fired) == 1
    assert S1[:8] in fired[0]
    assert S2[:8] not in fired[0]
    assert '10건' in fired[0]
    assert set(state['_listeners_zero']) == {S1}
    assert set(state['_listeners_seen']) == {S1}


def test_zero_interval_starts_after_first_listener_not_at_session_start(n600):
    # Arrange — T0~T0+300 미관측 0명(폐기 증가), T0+360 첫 청취자, T0+420 부터 0명
    ticks = [(T0 + 60 * i, sess(T0 + 60 * i, {S1: 0}, {S1: i}))
             for i in range(6)]
    ticks.append((T0 + 360, sess(T0 + 360, {S1: 1}, {S1: 6})))
    ticks += [(T0 + 60 * i, sess(T0 + 60 * i, {S1: 0}, {S1: i}))
              for i in range(7, 18)]  # T0+420 ~ T0+1020

    # Act
    state, outs = _run({}, ticks)

    # Assert
    assert all(_nl(a) == [] for a in outs[:-1])  # ~T0+960 (0명 540초)
    fired = _nl(outs[-1])                          # T0+1020 (0명 600초)
    assert len(fired) == 1
    assert '600초째' in fired[0] and '10건' in fired[0]
    assert state['_listeners_seen'] == {S1: T0 + 360}


def test_next_session_must_rearm_after_inactive_tick(n600):
    # Arrange — 이전 세션에서 무장 → 비활성 → 새 세션은 청취자 미관측
    state, _ = evaluate({}, sess(T0, {S1: 1}, {S1: 0}), now=T0)
    state, _ = evaluate(state, _idle_fresh(T0 + 60), now=T0 + 60)
    ticks = [(T0 + 60 * i, sess(T0 + 60 * i, {S1: 0}, {S1: i}))
             for i in range(2, 18)]  # 0명 900초

    # Act
    state, outs = _run(state, ticks)

    # Assert
    assert all(_nl(a) == [] for a in outs)
    assert state['_listeners_seen'] == {}
    assert state['_listeners_zero'] == {}


def test_legacy_state_without_seen_drops_open_zero_interval(n600):
    # Arrange — 배포 전 state.json: 900초 열린 0명 구간, _listeners_seen 키 없음
    legacy = {'_listeners_zero': {S1: {'since': T0 - 900, 'base': 0.0}},
              '_last_known_active': True, '_last_daily': T0}

    # Act
    state, alerts = evaluate(legacy, sess(T0, {S1: 0}, {S1: 50}), now=T0)

    # Assert
    assert _nl(alerts) == []
    assert state['_listeners_zero'] == {}
    assert state['_listeners_seen'] == {}


def test_nats_recovery_while_inactive_does_not_touch_other_active_gate_rules():
    # Arrange — nats_down 이 발화한 적 없으면 비활성 틱에 아무 것도 판정하지 않는다
    state, _ = evaluate({}, fresh(T0), now=T0)

    # Act
    state, alerts = evaluate(
        state, _idle_fresh(T0 + 60, neemba_nats_connected=1.0), now=T0 + 60)

    # Assert
    assert alerts == []
    assert state['nats_down'] == {'active': False, 'since': 0.0,
                                  'last_alert': 0.0}
