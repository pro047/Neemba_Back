"""Grafana 성능 대시보드(infra/grafana/provisioning/dashboards/perf.json) 정적 회귀 테스트.

대시보드는 앱 코드가 아니지만 패널의 PromQL 이 참조하는 지표 이름은 앱 코드
(src/monitoring/metrics.py · services/node/src/monitoring/metrics.ts)와 계약이다.
이름이 한쪽에서 바뀌면 Grafana 는 조용히 빈 그래프를 그린다 — 그 단절을 여기서
잡는다. Grafana 런타임 렌더링은 이 테스트 범위 밖이다(perf-grafana-dashboard DESIGN §6).

python 쪽 허용 지표는 하드코딩하지 않고 prometheus_client REGISTRY 에서 읽는다
(metrics 모듈 임포트 시 등록). node 쪽은 TS 라 상수 목록으로 둔다.
"""
import copy
import json
import re
from collections.abc import Iterator
from pathlib import Path

from prometheus_client import REGISTRY

import src.monitoring.metrics  # noqa: F401  — registers neemba_* collectors on REGISTRY

REPO_ROOT = Path(__file__).resolve().parents[3]
DASHBOARD_PATH = REPO_ROOT / "infra" / "grafana" / "provisioning" / "dashboards" / "perf.json"
GITIGNORE_PATH = REPO_ROOT / ".gitignore"
GITIGNORE_EXCEPTION_LINE = "!infra/grafana/provisioning/dashboards/*.json"

EXPECTED_DATASOURCE = {"type": "prometheus", "uid": "${DS}"}
PG_DATASOURCE = {"type": "grafana-postgresql-datasource", "uid": "neemba-pg"}

# Keep in sync with services/node/src/monitoring/metrics.ts (6 custom metrics)
# plus the collectDefaultMetrics event-loop series the dashboard uses.
NODE_METRIC_NAMES: frozenset[str] = frozenset({
    "neemba_stt_paused",
    "neemba_ffmpeg_stale_total",
    "neemba_publish_buffer_dropped_total",
    "neemba_publish_buffer_size",
    "neemba_rtmp_auth_enabled",
    "neemba_session_stopped_total",
    "nodejs_eventloop_lag_p50_seconds",
    "nodejs_eventloop_lag_p99_seconds",
    "nodejs_eventloop_lag_mean_seconds",
})
# Process/platform collectors exposed by both prometheus_client and prom-client,
# plus Prometheus's own `up`.
PROCESS_METRIC_NAMES: frozenset[str] = frozenset({
    "process_cpu_seconds_total",
    "process_resident_memory_bytes",
    "process_open_fds",
    "process_max_fds",
    "python_gc_collections_total",
    "up",
})
# nginx-prometheus-exporter — only the series the dashboard actually uses.
# Metrics the dashboard must reference somewhere (DESIGN §5 T7).
REQUIRED_EXPR_METRICS: frozenset[str] = frozenset({
    "neemba_event_loop_lag_seconds_bucket",
    "neemba_translate_duration_seconds_bucket",
    "neemba_sentence_queue_depth",
    "neemba_publish_buffer_size",
    "neemba_consumer_unparseable_total",
    "neemba_hub_listeners",
    "process_cpu_seconds_total",
})

_METRIC_TOKEN = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
_CANDIDATE_PREFIXES = ("neemba_", "nodejs_", "process_", "python_", "nginx_")


def load_dashboard() -> dict:
    return json.loads(DASHBOARD_PATH.read_text(encoding="utf-8"))


def iter_panels(dashboard: dict) -> Iterator[dict]:
    """Yield every panel, flattening panels nested inside (collapsed) rows."""
    for panel in dashboard.get("panels", []):
        yield panel
        yield from panel.get("panels", [])


def iter_targets(dashboard: dict) -> Iterator[tuple[dict, dict]]:
    """Yield (panel, target) for Prometheus targets only (those with `expr`).

    The control-room message table (grafana-control-room-m2 AC-42) carries a
    PostgreSQL `rawSql` target with no `expr`; it is outside the metric-name
    contract and is checked by test_control_room_config.py instead.
    """
    for panel in iter_panels(dashboard):
        for target in panel.get("targets", []):
            if "expr" in target:
                yield panel, target


def is_message_table(panel: dict) -> bool:
    """The single allowed non-Prometheus panel (grafana-control-room-m2 AC-43)."""
    return panel.get("type") == "table" and panel.get("datasource") == PG_DATASOURCE


def datasource_violations(dashboard: dict) -> tuple[list, list, list]:
    """(non-Prometheus panels, panels off ${DS}, targets off ${DS}).

    Exactly one message table may be off ${DS}; it and its targets are
    excluded from the second and third lists, every other one is reported.
    """
    non_row = [p for p in iter_panels(dashboard) if p.get("type") != "row"]
    non_prom = [p for p in non_row if p.get("datasource") != EXPECTED_DATASOURCE]
    allowed = [p for p in non_prom if is_message_table(p)]
    exempt_id = allowed[0].get("id") if len(non_prom) == 1 and len(allowed) == 1 else None
    panel_violations = [
        (p.get("id"), p.get("datasource"))
        for p in non_prom if p.get("id") != exempt_id
    ]
    target_violations = [
        (p.get("id"), t.get("refId"), t.get("datasource"))
        for p in non_row if p.get("id") != exempt_id
        for t in p.get("targets", [])
        if t.get("datasource") != EXPECTED_DATASOURCE
    ]
    return non_prom, panel_violations, target_violations


def metric_names_in(expr: str) -> set[str]:
    """Tokens that look like metric names from the scraped jobs.

    Function names (rate, sum, histogram_quantile, increase, time, by, le),
    label names (job) and label values (python, node) never carry one of the
    candidate prefixes, so they are excluded by construction.
    """
    return {
        tok for tok in _METRIC_TOKEN.findall(expr)
        if tok == "up" or tok.startswith(_CANDIDATE_PREFIXES)
    }


# Exposition suffixes per metric family type (listener-target-lang D-11).
# A labelled collector has no samples until its first labels() child exists,
# so the sample list alone would depend on test order; the family name plus
# these suffixes does not.
_EXPOSITION_SUFFIXES: dict[str, tuple[str, ...]] = {
    "counter": ("_total", "_created"),
    "gauge": ("",),
    "histogram": ("_bucket", "_count", "_sum", "_created"),
}


def python_metric_names() -> set[str]:
    """Names prometheus_client would expose for the neemba_* collectors.

    Built from REGISTRY.collect(): each family name with its type's exposition
    suffixes, plus whatever samples are present — a rename in metrics.py breaks
    this test the same way it would break the dashboard. The bare family name
    of a counter/histogram is never added (it is not a valid selector).
    """
    names: set[str] = set()
    for metric in REGISTRY.collect():
        if not metric.name.startswith("neemba_"):
            continue
        for suffix in _EXPOSITION_SUFFIXES.get(metric.type, ()):
            names.add(metric.name + suffix)
        for sample in metric.samples:
            names.add(sample.name)
    return names


def allowed_metric_names() -> set[str]:
    return python_metric_names() | NODE_METRIC_NAMES | PROCESS_METRIC_NAMES


def unknown_metric_names(dashboard: dict) -> dict[str, set[str]]:
    """expr -> metric tokens not in the allow-list (empty dict when all known)."""
    allowed = allowed_metric_names()
    unknown: dict[str, set[str]] = {}
    for _, target in iter_targets(dashboard):
        expr = target["expr"]
        bad = metric_names_in(expr) - allowed
        if bad:
            unknown[expr] = bad
    return unknown


# --- T1 ------------------------------------------------------------------------

def test_dashboard_file_exists_and_parses_as_json_object():
    assert DASHBOARD_PATH.is_file(), f"missing {DASHBOARD_PATH}"

    dashboard = load_dashboard()

    assert isinstance(dashboard, dict)


# --- T2 ------------------------------------------------------------------------

def test_dashboard_has_provisioning_keys_with_null_id_and_fixed_uid():
    dashboard = load_dashboard()

    assert dashboard["id"] is None
    assert dashboard["uid"] == "neemba-perf"
    for key in ("title", "panels", "schemaVersion", "templating"):
        assert key in dashboard, f"missing top-level key {key!r}"
    schema_version = dashboard["schemaVersion"]
    assert isinstance(schema_version, int) and not isinstance(schema_version, bool)
    assert schema_version >= 36


# --- T3 ------------------------------------------------------------------------

def test_templating_has_exactly_one_prometheus_datasource_variable_named_DS():
    dashboard = load_dashboard()

    ds_vars = [
        v for v in dashboard["templating"]["list"]
        if v.get("name") == "DS" and v.get("type") == "datasource" and v.get("query") == "prometheus"
    ]

    assert len(ds_vars) == 1, f"expected one DS datasource variable, got {ds_vars}"


# --- T4 ------------------------------------------------------------------------

# AC-43: every non-row panel/target is on ${DS} except exactly one neemba-pg
# message table (grafana-control-room-m2).
def test_every_non_row_panel_and_target_uses_the_DS_template_datasource():
    dashboard = load_dashboard()
    non_row_panels = [p for p in iter_panels(dashboard) if p.get("type") != "row"]
    assert non_row_panels, "dashboard has no non-row panels"

    non_prom, panel_violations, target_violations = datasource_violations(dashboard)

    assert [(p.get("id"), p.get("type"), p.get("datasource")) for p in non_prom] == [
        (22, "table", PG_DATASOURCE)
    ], f"expected exactly the neemba-pg message table off ${{DS}}: {non_prom}"
    assert panel_violations == [], f"panels not on {EXPECTED_DATASOURCE}: {panel_violations}"
    assert target_violations == [], f"targets not on {EXPECTED_DATASOURCE}: {target_violations}"


def _sql_table_panel(panel_id: int, uid: str = "neemba-pg") -> dict:
    ds = {"type": "grafana-postgresql-datasource", "uid": uid}
    return {
        "id": panel_id, "type": "table", "datasource": ds,
        "gridPos": {"x": 0, "y": 99, "w": 12, "h": 8},
        "targets": [{"refId": "A", "datasource": ds, "format": "table",
                     "rawSql": "SELECT 1 FROM app.translations"}],
    }


# AC-43 mutation self-check: a second SQL panel, a third datasource, or a
# Prometheus panel switched off ${DS} must each be reported.
def test_ac43_datasource_check_rejects_second_sql_panel_third_datasource_and_stray_prometheus():
    # Arrange
    dashboard = load_dashboard()
    second_sql = copy.deepcopy(dashboard)
    second_sql["panels"].append(_sql_table_panel(901))
    third_ds = copy.deepcopy(dashboard)
    third_ds["panels"].append(_sql_table_panel(902, uid="other-pg"))
    stray = copy.deepcopy(dashboard)
    prom_panel = next(
        p for p in iter_panels(stray)
        if p.get("type") != "row" and p.get("id") not in (21, 22)
    )
    stray_id = prom_panel["id"]
    prom_panel["datasource"] = {"type": "prometheus", "uid": "hardcoded"}
    stray_target = copy.deepcopy(dashboard)
    t_panel = next(p for p in stray_target["panels"] if p.get("id") == 21)
    t_panel["targets"][0]["datasource"] = {"type": "prometheus", "uid": "hardcoded"}

    # Act
    _, second_panels, _ = datasource_violations(second_sql)
    _, third_panels, _ = datasource_violations(third_ds)
    _, stray_panels, _ = datasource_violations(stray)
    _, _, stray_targets = datasource_violations(stray_target)

    # Assert
    assert {pid for pid, _ in second_panels} == {22, 901}
    assert {pid for pid, _ in third_panels} == {22, 902}
    assert stray_id in {pid for pid, _ in stray_panels}
    assert [(pid, ref) for pid, ref, _ in stray_targets] == [(21, "A")]

    # The unmutated dashboard reports nothing (the check is not always-red).
    assert datasource_violations(dashboard)[1:] == ([], [])


# --- T5 ------------------------------------------------------------------------

def test_panel_ids_are_unique_integers():
    dashboard = load_dashboard()

    ids = [p.get("id") for p in iter_panels(dashboard)]

    assert ids, "dashboard has no panels"
    non_int = [i for i in ids if not isinstance(i, int) or isinstance(i, bool)]
    assert non_int == [], f"non-integer panel ids: {non_int}"
    assert len(set(ids)) == len(ids), f"duplicate panel ids: {sorted(i for i in ids if ids.count(i) > 1)}"


# --- T6 ------------------------------------------------------------------------

def test_every_metric_name_in_expr_is_a_known_scraped_metric():
    dashboard = load_dashboard()

    unknown = unknown_metric_names(dashboard)

    assert unknown == {}, "unknown metric names in expr:\n" + "\n".join(
        f"  {expr!r}: {sorted(bad)}" for expr, bad in unknown.items()
    )


def test_metric_allowlist_check_rejects_typo_in_expr():
    # Mutation self-check (DESIGN §5): prove T6 has teeth without editing perf.json.
    dashboard = load_dashboard()
    typo = "neemba_translate_duration_second_bucket"  # missing 's'
    mutated = copy.deepcopy(dashboard)
    first_target = next(t for _, t in iter_targets(mutated) if "neemba_translate_duration_seconds_bucket" in t["expr"])
    first_target["expr"] = first_target["expr"].replace("neemba_translate_duration_seconds_bucket", typo)

    unknown = unknown_metric_names(mutated)

    assert any(typo in bad for bad in unknown.values()), f"typo {typo!r} was not reported: {unknown}"


def test_metric_name_extractor_ignores_functions_labels_and_grafana_variables():
    expr = 'histogram_quantile(0.99, sum(rate(neemba_x_bucket{job="python"}[$__rate_interval])) by (le)) + process_cpu_seconds_total{job="node"} + up'

    names = metric_names_in(expr)

    assert names == {"neemba_x_bucket", "process_cpu_seconds_total", "up"}


def test_python_metric_names_come_from_registry_with_exposition_suffixes():
    names = python_metric_names()

    # Histogram expands to _bucket/_count/_sum, Counter to _total, Gauge stays bare.
    assert {
        "neemba_event_loop_lag_seconds_bucket",
        "neemba_event_loop_lag_seconds_count",
        "neemba_translate_duration_seconds_bucket",
        "neemba_translate_duration_seconds_count",
        "neemba_hub_send_failed_total",
        "neemba_sentence_queue_depth",
    } <= names
    # Bare histogram/counter names are NOT valid PromQL selectors and must not be allowed.
    assert "neemba_event_loop_lag_seconds" not in names
    assert "neemba_hub_send_failed" not in names


# AC-24: labelled channel collectors are allowed even before any child exists
def test_python_metric_names_include_childless_labelled_channel_metrics():
    # Act
    names = python_metric_names()

    # Assert
    assert {
        "neemba_hub_channel_listeners",
        "neemba_hub_channel_undelivered_total",
        "neemba_hub_channel_send_failed_total",
    } <= names
    assert "neemba_hub_channel_undelivered" not in names
    assert "neemba_hub_channel_send_failed" not in names


# --- AC-24 ---------------------------------------------------------------------

_CHANNEL_METRICS = (
    "neemba_hub_channel_listeners",
    "neemba_hub_channel_undelivered_total",
    "neemba_hub_channel_send_failed_total",
)


# AC-24: one panel shows the three channel metrics split by language
def test_ac24_one_panel_shows_channel_metrics_summed_by_lang():
    # Arrange
    dashboard = load_dashboard()

    # Act
    matching = [
        p for p in iter_panels(dashboard)
        if all(
            any(m in t.get("expr", "") for t in p.get("targets", []))
            for m in _CHANNEL_METRICS
        )
    ]

    # Assert
    assert len(matching) == 1, f"expected one language panel, got {[p.get('id') for p in matching]}"
    panel = matching[0]
    for metric in _CHANNEL_METRICS:
        targets = [t for t in panel["targets"] if metric in t["expr"]]
        assert targets, metric
        for t in targets:
            assert t["expr"].startswith("sum by (lang) ("), t["expr"]
            assert "{{lang}}" in t.get("legendFormat", ""), t
    assert panel.get("datasource") == EXPECTED_DATASOURCE


# --- T7 ------------------------------------------------------------------------

def test_required_metrics_all_appear_somewhere_in_dashboard_exprs():
    dashboard = load_dashboard()

    referenced: set[str] = set()
    for _, target in iter_targets(dashboard):
        referenced |= metric_names_in(target["expr"])

    missing = REQUIRED_EXPR_METRICS - referenced
    assert missing == set(), f"required metrics not referenced by any panel: {sorted(missing)}"


# --- T8 ------------------------------------------------------------------------

def test_one_timeseries_panel_overlays_python_loop_lag_with_python_cpu():
    dashboard = load_dashboard()

    matching = [
        p for p in iter_panels(dashboard)
        if p.get("type") == "timeseries"
        and any("neemba_event_loop_lag_seconds_bucket" in t.get("expr", "") for t in p.get("targets", []))
        and any('process_cpu_seconds_total{job="python"}' in t.get("expr", "") for t in p.get("targets", []))
    ]

    assert matching, "no timeseries panel combines neemba_event_loop_lag_seconds_bucket with process_cpu_seconds_total{job=\"python\"}"


# --- T9 ------------------------------------------------------------------------

_BY_CLAUSE = re.compile(r"\bby\s*\(([^)]*)\)")


def _by_clause_keeps_le(expr: str) -> bool:
    """True when some `by (...)` clause lists `le` (alone or with other labels).

    `by (le)` and `by (le, lang)` both keep the bucket boundary that
    histogram_quantile needs; `by (lang)` drops it and yields no data.
    """
    for clause in _BY_CLAUSE.findall(expr):
        labels = {label.strip() for label in clause.split(",")}
        if "le" in labels:
            return True
    return False


def bad_bucket_exprs(exprs: list[str]) -> list[str]:
    """_bucket exprs that are not histogram_quantile(... by (le[, ...]))."""
    return [
        e for e in exprs
        if "_bucket" in e
        and (not e.startswith("histogram_quantile(") or not _by_clause_keeps_le(e))
    ]


def test_bucket_exprs_use_histogram_quantile_over_sum_by_le():
    dashboard = load_dashboard()
    bucket_exprs = [t["expr"] for _, t in iter_targets(dashboard) if "_bucket" in t["expr"]]
    assert bucket_exprs, "dashboard has no _bucket exprs"

    bad = bad_bucket_exprs(bucket_exprs)

    assert bad == [], f"_bucket exprs that do not use histogram_quantile(... by (le[, ...])): {bad}"


# AC-19: the widened T9 accepts `by (le, lang)` but still rejects a by clause
# without `le` and a bare rate over buckets (mutation self-check).
def test_ac19_bucket_check_accepts_le_with_lang_and_rejects_missing_le_or_quantile():
    # Arrange
    good_by_le = (
        "histogram_quantile(0.95, sum(rate(x_bucket[$__rate_interval])) by (le))"
    )
    good_by_le_lang = (
        "histogram_quantile(0.95, sum(rate(x_bucket[$__rate_interval])) by (le, lang))"
    )
    no_le = "histogram_quantile(0.95, sum(rate(x_bucket[5m])) by (lang))"
    no_quantile = "rate(x_bucket[5m])"
    plain_sum_by_lang = "sum(rate(x_bucket[5m])) by (lang)"

    # Act
    bad = bad_bucket_exprs(
        [good_by_le, good_by_le_lang, no_le, no_quantile, plain_sum_by_lang])

    # Assert
    assert bad == [no_le, no_quantile, plain_sum_by_lang]

    # The real dashboard with one target mutated to drop `le` must be reported.
    dashboard = load_dashboard()
    mutated = copy.deepcopy(dashboard)
    target = next(t for _, t in iter_targets(mutated) if "_bucket" in t["expr"])
    target["expr"] = plain_sum_by_lang
    mutated_bad = bad_bucket_exprs(
        [t["expr"] for _, t in iter_targets(mutated)])
    assert mutated_bad == [plain_sum_by_lang]


# --- AC-42 ---------------------------------------------------------------------

# AC-42: the real dashboard carries exactly one PostgreSQL rawSql target (the
# message table) and iter_targets yields only the Prometheus `expr` targets.
def test_ac42_iter_targets_skips_the_message_table_sql_target():
    # Arrange
    dashboard = load_dashboard()
    all_targets = [
        (p.get("id"), t) for p in iter_panels(dashboard) for t in p.get("targets", [])
    ]

    # Act
    yielded = list(iter_targets(dashboard))
    sql_targets = [(pid, t) for pid, t in all_targets if "rawSql" in t]

    # Assert
    assert [pid for pid, _ in sql_targets] == [22]
    assert all("expr" not in t for _, t in sql_targets)
    assert len(yielded) == len(all_targets) - 1
    assert all("expr" in t for _, t in yielded)
    assert all(p.get("id") != 22 for p, _ in yielded)


# AC-42: with SQL targets mixed in, the T6 and AC-19 mutation checks still
# catch a typo / a dropped `le`, and the SQL text itself is never metric-checked.
def test_ac42_metric_and_bucket_mutations_still_caught_with_sql_targets_present():
    # Arrange
    dashboard = load_dashboard()
    mutated = copy.deepcopy(dashboard)
    mutated["panels"].append({
        "id": 903, "type": "table", "datasource": PG_DATASOURCE,
        "gridPos": {"x": 0, "y": 99, "w": 12, "h": 8},
        "targets": [{"refId": "A", "datasource": PG_DATASOURCE, "format": "table",
                     "rawSql": "SELECT neemba_not_a_metric_bucket FROM app.translations"}],
    })
    typo = "neemba_translate_duration_second_bucket"
    typo_target = next(
        t for _, t in iter_targets(mutated)
        if "neemba_translate_duration_seconds_bucket" in t["expr"]
    )
    typo_target["expr"] = typo_target["expr"].replace(
        "neemba_translate_duration_seconds_bucket", typo)
    no_le = "sum(rate(x_bucket[5m])) by (lang)"
    bucket_target = next(
        t for _, t in iter_targets(mutated)
        if "_bucket" in t["expr"] and t is not typo_target
    )
    bucket_target["expr"] = no_le

    # Act
    unknown = unknown_metric_names(mutated)
    bad = bad_bucket_exprs([t["expr"] for _, t in iter_targets(mutated)])

    # Assert
    assert any(typo in names for names in unknown.values()), unknown
    assert not any("neemba_not_a_metric_bucket" in names for names in unknown.values())
    assert no_le in bad
    assert unknown_metric_names(dashboard) == {}


# --- T10-----------------------------------------------------------------------

def test_gitignore_has_exception_line_for_grafana_dashboard_json():
    lines = GITIGNORE_PATH.read_text(encoding="utf-8").splitlines()

    assert GITIGNORE_EXCEPTION_LINE in lines, (
        f"{GITIGNORE_EXCEPTION_LINE!r} missing from .gitignore — perf.json would be dropped from commits"
    )
