"""Sidecar partial-loss rules (partial-loss-alert DESIGN §3-5).

Four new COUNTER_RULES judge on the unlabelled totals (existing cooldown,
active gate and first-observation baseline), and the alert text carries a
'<session 8 chars> <lang> N건' breakdown accumulated from the labelled detail
series under the same conditions.

Detail keys are written the way fetch_metrics keys them: the whole exposition
token, labels in alphabetical order (`{lang="…",sessionId="…"}`).
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[3] / 'infra' / 'monitor'))

import monitor  # noqa: E402
from monitor import evaluate  # noqa: E402

T0 = 1_800_000_000.0
COOLDOWN = 600

TF = 'neemba_separator_translate_failed_total'
TFD = 'neemba_separator_translate_failed_detail_total'
PF = 'neemba_separator_push_failed_total'
PFD = 'neemba_separator_push_failed_detail_total'
EMPTY = 'neemba_hub_empty_translation_skipped_total'
EMPTYD = 'neemba_hub_empty_translation_skipped_detail_total'
DUP = 'neemba_separator_duplicate_dropped_total'
DUPD = 'neemba_separator_duplicate_dropped_detail_total'

S0 = '00aa11bb-0000-4000-8000-000000000000'
S1 = 'aaaaaaaa-1111-4111-8111-111111111111'
S2 = 'bbbbbbbb-2222-4222-8222-222222222222'

# (rule name, total metric, detail metric, distinguishing word, leading emoji, has lang label)
RULES = [
    pytest.param('translate_failed', TF, TFD, 'DeepL', '🚨', True, id='translate_failed'),
    pytest.param('push_failed', PF, PFD, '송출 단계', '🚨', True, id='push_failed'),
    pytest.param('empty_translation', EMPTY, EMPTYD, '빈 번역', '🚨', True,
                 id='empty_translation'),
    pytest.param('duplicate_dropped', DUP, DUPD, '다시 보냄', 'ℹ️', False,
                 id='duplicate_dropped'),
]
WORDS = ['DeepL', '송출 단계', '빈 번역', '다시 보냄']


def snap(now: float, values: dict | None = None, *, active: bool = True) -> dict:
    s = {
        'neemba_hub_active_session': 1.0 if active else 0.0,
        # fresh broadcast so the heartbeat rule stays out of the way
        'neemba_hub_last_broadcast_timestamp_seconds': now - 10,
        'neemba_hub_send_failed_total': 0.0,
        'neemba_nats_connected': 1.0,
        'neemba_consumer_unparseable_total': 0.0,
        'neemba_stt_paused': 0.0,
        'neemba_ffmpeg_stale_total': 0.0,
        'neemba_publish_buffer_dropped_total': 0.0,
        'neemba_rtmp_auth_enabled': 1.0,
        '_scrape_ok': 1.0,
    }
    s.update(values or {})
    return s


def key(detail_metric: str, sid: str, lang: str | None) -> str:
    if lang is None:
        return f'{detail_metric}{{sessionId="{sid}"}}'
    return f'{detail_metric}{{lang="{lang}",sessionId="{sid}"}}'


def frag(sid: str, lang: str | None, n: int) -> str:
    head = sid[:8] if sid else '세션없음'
    return f'{head} {n}건' if lang is None else f'{head} {lang} {n}건'


def picked(alerts: list[str], word: str) -> list[str]:
    return [a for a in alerts if word in a]


# ---------- configuration -----------------------------------------------------

# AC-7
def test_counter_detail_maps_each_new_rule_to_its_detail_metric():
    # Arrange
    expected = {
        'translate_failed': TFD,
        'push_failed': PFD,
        'empty_translation': EMPTYD,
        'duplicate_dropped': DUPD,
    }

    # Act
    rules = {name: metric for name, metric, _ in monitor.COUNTER_RULES}

    # Assert
    assert monitor.COUNTER_DETAIL == expected
    assert rules['translate_failed'] == TF
    assert rules['push_failed'] == PF
    assert rules['empty_translation'] == EMPTY
    assert rules['duplicate_dropped'] == DUP


# ---------- first alert -------------------------------------------------------

# AC-7
@pytest.mark.parametrize('name, total, detail, word, emoji, has_lang', RULES)
def test_first_increase_after_baseline_sends_one_alert_with_breakdown(
        name, total, detail, word, emoji, has_lang):
    # Arrange
    lang = 'sw' if has_lang else None
    state, alerts0 = evaluate({}, snap(T0, {total: 0.0}), now=T0)

    # Act
    state, alerts = evaluate(
        state, snap(T0 + 60, {total: 1.0, key(detail, S1, lang): 1.0}),
        now=T0 + 60)

    # Assert
    assert alerts0 == []
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.startswith(emoji)
    assert word in alert
    assert [w for w in WORDS if w in alert] == [word]
    assert '1건' in alert
    assert f'[{frag(S1, lang, 1)}]' in alert
    assert S1 not in alert, 'only the first 8 chars of the session id'


# AC-8
def test_only_deepl_failure_alerts_with_deepl_not_push_stage():
    # Arrange
    state, _ = evaluate({}, snap(T0, {TF: 0.0, PF: 0.0}), now=T0)

    # Act
    state, alerts = evaluate(
        state, snap(T0 + 60, {TF: 1.0, PF: 0.0, key(TFD, S1, 'sw'): 1.0}),
        now=T0 + 60)

    # Assert
    assert len(picked(alerts, 'DeepL')) == 1
    assert picked(alerts, '송출 단계') == []


# AC-8
def test_only_push_failure_alerts_with_push_stage_not_deepl():
    # Arrange
    state, _ = evaluate({}, snap(T0, {TF: 0.0, PF: 0.0}), now=T0)

    # Act
    state, alerts = evaluate(
        state, snap(T0 + 60, {TF: 0.0, PF: 1.0, key(PFD, S1, 'sw'): 1.0}),
        now=T0 + 60)

    # Assert
    assert len(picked(alerts, '송출 단계')) == 1
    assert picked(alerts, 'DeepL') == []


# AC-8
def test_duplicate_alert_is_informational_without_siren():
    # Arrange
    state, _ = evaluate({}, snap(T0, {DUP: 0.0}), now=T0)

    # Act
    state, alerts = evaluate(
        state, snap(T0 + 60, {DUP: 1.0, key(DUPD, S1, None): 1.0}),
        now=T0 + 60)

    # Assert
    dup = picked(alerts, '다시 보냄')
    assert len(dup) == 1
    assert dup[0].startswith('ℹ️')
    assert '🚨' not in dup[0]


# ---------- cooldown ----------------------------------------------------------

# AC-9
@pytest.mark.parametrize('name, total, detail, word, emoji, has_lang', RULES)
def test_increases_within_cooldown_are_reported_once_after_it_with_breakdown(
        name, total, detail, word, emoji, has_lang):
    # Arrange
    l1 = 'sw' if has_lang else None
    l2 = 'en-US' if has_lang else None
    state, _ = evaluate({}, snap(T0, {total: 0.0}), now=T0)
    state, first = evaluate(
        state, snap(T0 + 60, {total: 1.0, key(detail, S0, l1): 1.0}),
        now=T0 + 60)
    after_first = {total: 3.0, key(detail, S0, l1): 1.0,
                   key(detail, S1, l1): 1.0, key(detail, S2, l2): 1.0}

    # Act
    state, silent = evaluate(state, snap(T0 + 120, after_first), now=T0 + 120)
    state, second = evaluate(state, snap(T0 + 60 + COOLDOWN, after_first),
                             now=T0 + 60 + COOLDOWN)

    # Assert
    assert len(first) == 1
    assert silent == []
    assert len(second) == 1
    alert = second[0]
    assert word in alert
    assert '2건' in alert
    assert frag(S1, l1, 1) in alert
    assert frag(S2, l2, 1) in alert
    assert S0[:8] not in alert, 'already reported in the first alert'


# ---------- active gate -------------------------------------------------------

# AC-10
@pytest.mark.parametrize('name, total, detail, word, emoji, has_lang', RULES)
def test_increase_while_inactive_never_leaks_into_a_later_breakdown(
        name, total, detail, word, emoji, has_lang):
    # Arrange
    lang = 'sw' if has_lang else None
    state, _ = evaluate({}, snap(T0, {total: 0.0}), now=T0)
    inactive = {total: 1.0, key(detail, S0, lang): 1.0}

    # Act
    state, a1 = evaluate(state, snap(T0 + 60, inactive, active=False),
                         now=T0 + 60)
    state, a2 = evaluate(state, snap(T0 + 120, inactive), now=T0 + 120)
    state, a3 = evaluate(
        state, snap(T0 + 180, {**inactive, total: 2.0,
                                  key(detail, S1, lang): 1.0}),
        now=T0 + 180)

    # Assert
    assert a1 == []
    assert a2 == []
    assert len(a3) == 1
    assert word in a3[0]
    assert f'[{frag(S1, lang, 1)}]' in a3[0]
    assert S0[:8] not in a3[0]
    assert '미상' not in a3[0]


# ---------- baseline / restart ------------------------------------------------

# AC-11
def test_first_observation_from_empty_state_is_baseline_for_total_and_detail():
    # Arrange
    old = {TF: 50.0, key(TFD, S0, 'sw'): 50.0}

    # Act
    state, a1 = evaluate({}, snap(T0, old), now=T0)
    state, a2 = evaluate(
        state, snap(T0 + 60, {**old, TF: 51.0, key(TFD, S1, 'sw'): 1.0}),
        now=T0 + 60)

    # Assert
    assert a1 == []
    assert len(a2) == 1
    assert f'[{frag(S1, "sw", 1)}]' in a2[0]
    assert S0[:8] not in a2[0]


# AC-11
def test_python_restart_tick_neither_alerts_nor_leaks_into_next_breakdown():
    # Arrange
    state, _ = evaluate({}, snap(T0, {TF: 5.0, key(TFD, S0, 'sw'): 5.0}),
                        now=T0)

    # Act: python restarted — total 5 -> 1, old series gone, a new one at 1
    state, restart = evaluate(
        state, snap(T0 + 60, {TF: 1.0, key(TFD, S1, 'sw'): 1.0}), now=T0 + 60)
    state, later = evaluate(
        state, snap(T0 + 60 + COOLDOWN + 60, {TF: 2.0, key(TFD, S1, 'sw'): 2.0}),
        now=T0 + 60 + COOLDOWN + 60)

    # Assert
    assert restart == []
    assert len(later) == 1
    assert 'DeepL' in later[0]
    assert f'[{frag(S1, "sw", 1)}]' in later[0]
    assert S0[:8] not in later[0]
    assert '미상' not in later[0]


# AC-11 (boundary): a state.json written before this feature has no new rule keys
def test_state_from_before_the_feature_starts_new_rules_at_baseline():
    # Arrange
    old_state = {
        'send_failed': {'last_value': 0.0, 'last_alert': 0.0,
                        'unreported': 0.0, 'pending_since': 0.0},
        '_last_known_active': True,
    }
    values = {PF: 7.0, key(PFD, S0, 'sw'): 7.0}

    # Act
    state, a1 = evaluate(old_state, snap(T0, values), now=T0)
    state, a2 = evaluate(
        state, snap(T0 + 60, {**values, PF: 8.0, key(PFD, S1, 'sw'): 1.0}),
        now=T0 + 60)

    # Assert
    assert a1 == []
    assert state['push_failed']['last_series'] == {
        f'{S0}|sw': 7.0, f'{S1}|sw': 1.0}
    assert len(a2) == 1
    assert f'[{frag(S1, "sw", 1)}]' in a2[0]


# boundary: a failed scrape between ticks neither resets nor double counts
def test_failed_scrape_tick_is_skipped_and_next_ok_tick_reports_the_delta():
    # Arrange
    state, _ = evaluate({}, snap(T0, {EMPTY: 0.0}), now=T0)
    state, failed = evaluate(state, {'_scrape_ok': 0.0}, now=T0 + 60)

    # Act
    state, alerts = evaluate(
        state, snap(T0 + 120, {EMPTY: 1.0, key(EMPTYD, S1, 'sw'): 1.0}),
        now=T0 + 120)

    # Assert
    assert failed == []
    assert len(alerts) == 1
    assert f'[{frag(S1, "sw", 1)}]' in alerts[0]


# ---------- breakdown text ----------------------------------------------------

# AC-15
def test_total_increase_without_detail_series_reports_unknown_session_and_lang():
    # Arrange
    state, _ = evaluate({}, snap(T0, {TF: 0.0}), now=T0)

    # Act
    state, alerts = evaluate(state, snap(T0 + 60, {TF: 1.0}), now=T0 + 60)

    # Assert
    assert len(alerts) == 1
    assert '[세션·언어 미상 1건]' in alerts[0]


# AC-16
def test_language_and_all_language_series_of_one_session_are_listed_separately():
    # Arrange
    state, _ = evaluate({}, snap(T0, {PF: 0.0}), now=T0)

    # Act
    state, alerts = evaluate(
        state, snap(T0 + 60, {PF: 2.0, key(PFD, S1, 'sw'): 1.0,
                                 key(PFD, S1, '*'): 1.0}),
        now=T0 + 60)

    # Assert
    assert len(alerts) == 1
    assert '2건' in alerts[0]
    assert f'{S1[:8]} sw 1건' in alerts[0]
    assert f'{S1[:8]} 전 언어 1건' in alerts[0]


# AC-16
def test_empty_session_id_label_is_shown_as_no_session():
    # Arrange
    state, _ = evaluate({}, snap(T0, {EMPTY: 0.0}), now=T0)

    # Act
    state, alerts = evaluate(
        state, snap(T0 + 60, {EMPTY: 1.0, key(EMPTYD, '', 'sw'): 1.0}),
        now=T0 + 60)

    # Assert
    assert len(alerts) == 1
    assert '[세션없음 sw 1건]' in alerts[0]


# AC-15 / AC-16
@pytest.mark.parametrize('by, unreported, expected', [
    ({'bbbbbbbb2222|*': 1.0, 'aaaaaaaa1111|sw': 2.0}, 4.0,
     'aaaaaaaa sw 2건, bbbbbbbb 전 언어 1건, 세션·언어 미상 1건'),
    ({'|sw': 1.0}, 1.0, '세션없음 sw 1건'),
    ({'cccccccc3333|': 1.0}, 1.0, 'cccccccc 1건'),
    ({}, 0.0, ''),
    ({}, 2.0, '세션·언어 미상 2건'),
    ({'aaaaaaaa1111|sw': 2.0}, 1.0, 'aaaaaaaa sw 2건'),
], ids=['mixed', 'no-session', 'no-lang', 'empty', 'only-unknown', 'detail-exceeds-total'])
def test_format_detail_renders_breakdown(by, unreported, expected):
    # Arrange: inputs above

    # Act
    text = monitor._format_detail(by, unreported)

    # Assert
    assert text == expected


# ---------- label parsing -----------------------------------------------------

# AC-17
def test_label_series_is_label_order_independent_and_ignores_other_keys():
    # Arrange
    samples = {
        f'{TFD}{{lang="sw",sessionId="s-1"}}': 1.0,
        f'{TFD}{{sessionId="s-2",lang="en-US"}}': 2.0,
        'neemba_separator_translate_failed_detail_created{lang="sw",sessionId="s-1"}':
            1.7e9,
        TF: 3.0,
        f'{PFD}{{lang="sw",sessionId="s-9"}}': 5.0,
        'neemba_hub_active_session': 1.0,
    }

    # Act
    series = monitor._label_series(samples, TFD)

    # Assert
    assert series == {'s-1|sw': 1.0, 's-2|en-US': 2.0}


# AC-17
def test_label_series_without_lang_label_uses_empty_lang():
    # Arrange
    samples = {
        f'{DUPD}{{sessionId="s-3"}}': 4.0,
        f'{DUPD}{{sessionId=""}}': 1.0,
        DUP: 5.0,
    }

    # Act
    series = monitor._label_series(samples, DUPD)

    # Assert
    assert series == {'s-3|': 4.0, '|': 1.0}


# ---------- existing rules untouched -------------------------------------------

# AC-7 (regression): existing counter texts are not changed by the detail argument
def test_existing_send_failed_alert_text_is_unchanged():
    # Arrange
    state, _ = evaluate({}, snap(T0), now=T0)

    # Act
    state, alerts = evaluate(
        state, snap(T0 + 60, {'neemba_hub_send_failed_total': 1.0,
                                 TF: 0.0}),
        now=T0 + 60)

    # Assert
    assert alerts == ['🚨 WS send 실패 1건 발생 (누적 1)']
    assert 'last_series' in state['translate_failed']
