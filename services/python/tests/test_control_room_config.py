"""Control-room config static checks (grafana-control-room DESIGN §4-5,
AC-15, AC-18, AC-21, AC-22; grafana-control-room-m2 DESIGN §2-4, AC-31..AC-41).

perf.json has a latency panel and a PostgreSQL message table (session picked
by a `session` query variable) on the top row; the table reads through the
provisioned `neemba-pg` datasource as the read-only `grafana_reader` role.
No iframe panel and no GF_PANELS_DISABLE_SANITIZE_HTML. prod nginx sends
monitor.neemba.app/ to the dashboard and serves the monitor under /monitor/;
dev nginx gets the same root redirect plus a /grafana/ proxy. Runtime
routing/rendering is out of scope (DESIGN §6 [사실]).
"""
import copy
import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
DASHBOARD_PATH = REPO_ROOT / 'infra' / 'grafana' / 'provisioning' / 'dashboards' / 'perf.json'
DATASOURCES_DIR = REPO_ROOT / 'infra' / 'grafana' / 'provisioning' / 'datasources'
PG_DATASOURCE_PATH = DATASOURCES_DIR / 'postgres.yml'
PROM_DATASOURCE_PATH = DATASOURCES_DIR / 'prometheus.yml'
PROD_NGINX = REPO_ROOT / 'infra' / 'nginx' / 'nginx.conf'
DEV_NGINX = REPO_ROOT / 'infra' / 'nginx' / 'dev' / 'nginx.conf'
COMPOSE_PROD = REPO_ROOT / 'docker-compose.prod.yml'

LATENCY_BUCKET = 'neemba_hub_delivery_latency_seconds_bucket'
EXPECTED_DATASOURCE = {'type': 'prometheus', 'uid': '${DS}'}
PG_UID = 'neemba-pg'
PG_DATASOURCE = {'type': 'grafana-postgresql-datasource', 'uid': PG_UID}
ALLOWED_SQL_TABLES = {'app.sessions', 'app.translations'}
_TABLE_REF = re.compile(r'\b(?:from|join)\s+([a-zA-Z_][\w.]*)', re.I)


# ---------- helpers -----------------------------------------------------------

def load_dashboard() -> dict:
    return json.loads(DASHBOARD_PATH.read_text(encoding='utf-8'))


def iter_panels(dashboard: dict):
    for panel in dashboard.get('panels', []):
        yield panel
        yield from panel.get('panels', [])


def latency_panels(dashboard: dict) -> list[dict]:
    return [
        p for p in iter_panels(dashboard)
        if p.get('type') == 'timeseries'
        and any(LATENCY_BUCKET in t.get('expr', '') for t in p.get('targets', []))
    ]


def _uid(ds) -> str | None:
    return ds.get('uid') if isinstance(ds, dict) else None


def message_panels(dashboard: dict) -> list[dict]:
    """Panels whose datasource is the provisioned PostgreSQL datasource."""
    return [p for p in iter_panels(dashboard) if _uid(p.get('datasource')) == PG_UID]


def session_variables(dashboard: dict) -> list[dict]:
    return [v for v in dashboard['templating']['list'] if v.get('name') == 'session']


def _variable_sql(variable: dict) -> str:
    query = variable.get('query', '')
    if isinstance(query, dict):
        return query.get('rawSql') or query.get('query') or ''
    return query


def dashboard_sql(dashboard: dict) -> list[str]:
    """Every SQL string: PostgreSQL variable queries + every target rawSql."""
    sql = [
        _variable_sql(v) for v in dashboard['templating']['list']
        if _uid(v.get('datasource')) == PG_UID
    ]
    sql += [
        t['rawSql'] for p in iter_panels(dashboard)
        for t in p.get('targets', []) if 'rawSql' in t
    ]
    return sql


def sql_tables(sql_list: list[str]) -> set[str]:
    return {m.lower() for sql in sql_list for m in _TABLE_REF.findall(sql)}


def datasource_lines(path: Path) -> list[str]:
    return [ln.strip() for ln in path.read_text(encoding='utf-8').splitlines()]


def _strip_comments(text: str) -> str:
    return '\n'.join(line.split('#', 1)[0] for line in text.splitlines())


def _norm(text: str) -> str:
    return re.sub(r'\s+', ' ', text).strip()


def _block_end(text: str, open_brace: int) -> int:
    """Index of the `}` matching the `{` at open_brace."""
    depth = 0
    for i in range(open_brace, len(text)):
        if text[i] == '{':
            depth += 1
        elif text[i] == '}':
            depth -= 1
            if depth == 0:
                return i
    raise AssertionError('unbalanced braces')


def locations(block: str) -> dict[str, str]:
    """`location <spec>` -> normalized body, for top-level locations of a block."""
    found: dict[str, str] = {}
    for m in re.finditer(r'\blocation\s+([^{]+?)\s*\{', block):
        start = m.end() - 1
        end = _block_end(block, start)
        found[_norm(m.group(1))] = _norm(block[start + 1:end])
    return found


def server_block(conf: str, server_name_line: str) -> str:
    """Body of the `server {}` whose server_name line is exactly the given one."""
    for m in re.finditer(r'\bserver\s*\{', conf):
        start = m.end() - 1
        end = _block_end(conf, start)
        body = conf[start + 1:end]
        if re.search(rf'^\s*{re.escape(server_name_line)}\s*$', body, re.M):
            return body
    raise AssertionError(f'no server block with {server_name_line!r}')


def prod_conf() -> str:
    return _strip_comments(PROD_NGINX.read_text(encoding='utf-8'))


def dev_conf() -> str:
    return _strip_comments(DEV_NGINX.read_text(encoding='utf-8'))


def compose_service_block(name: str) -> list[str]:
    """Lines of a top-level compose service, ending before the next line
    indented <= 2 (the next service, its preamble comments, or a top key)."""
    lines = COMPOSE_PROD.read_text(encoding='utf-8').splitlines()
    start = lines.index(f'  {name}:')
    block = [lines[start]]
    for line in lines[start + 1:]:
        if line.strip() and len(line) - len(line.lstrip(' ')) <= 2:
            break
        block.append(line)
    return block


# ---------- AC-15: latency panel ---------------------------------------------

# AC-15
def test_ac15_exactly_one_latency_panel_draws_p50_p95_p99_per_language():
    # Arrange
    dashboard = load_dashboard()

    # Act
    panels = latency_panels(dashboard)

    # Assert
    assert len(panels) == 1
    panel = panels[0]
    exprs = [t['expr'] for t in panel['targets']]
    assert exprs, 'latency panel has no targets'
    for target in panel['targets']:
        assert target['expr'].startswith('histogram_quantile('), target['expr']
        assert 'by (le, lang)' in target['expr'], target['expr']
        assert LATENCY_BUCKET in target['expr'], target['expr']
        assert '{{lang}}' in target.get('legendFormat', ''), target
    quantiles = {
        float(re.match(r'histogram_quantile\(\s*([0-9.]+)\s*,', e).group(1))
        for e in exprs
    }
    assert quantiles == {0.50, 0.95, 0.99}
    assert len(exprs) == 3
    assert panel['fieldConfig']['defaults']['unit'] == 's'
    assert panel['datasource'] == EXPECTED_DATASOURCE


# ---------- AC-31: no iframe / html text panel -------------------------------

# AC-31 (FR-3: the monitor is no longer embedded as an iframe)
def test_ac31_dashboard_has_no_iframe_and_no_html_text_panel():
    # Arrange
    raw = DASHBOARD_PATH.read_text(encoding='utf-8')
    dashboard = json.loads(raw)

    # Act
    html_text_panels = [
        p.get('id') for p in iter_panels(dashboard)
        if p.get('type') == 'text' and p.get('options', {}).get('mode') == 'html'
    ]

    # Assert
    assert '<iframe' not in raw
    assert html_text_panels == []


# ---------- AC-36: session variable -------------------------------------------

# AC-36
def test_ac36_one_session_query_variable_lists_sessions_newest_first_from_neemba_pg():
    # Arrange
    dashboard = load_dashboard()

    # Act
    found = session_variables(dashboard)
    ds_vars = [v for v in dashboard['templating']['list'] if v.get('name') == 'DS']

    # Assert
    assert len(found) == 1, found
    var = found[0]
    sql = _variable_sql(var)
    assert var['type'] == 'query'
    assert var['datasource'] == PG_DATASOURCE
    assert var.get('multi') is False
    assert var.get('includeAll') is False
    assert var['sort'] == 0
    assert var['refresh'] == 2
    assert var.get('current', {}) in ({}, None)
    assert 'FROM app.sessions' in sql
    assert 'ORDER BY started_at DESC' in sql
    assert '__value' in sql
    assert '__text' in sql
    assert len(ds_vars) == 1


# AC-36 boundary: value is the raw session_id, ties broken by session_id, no
# LIMIT (DESIGN §2.5), definition mirrors the query, and it follows DS.
def test_ac36_session_variable_value_is_session_id_with_stable_order_and_no_limit():
    # Arrange
    dashboard = load_dashboard()
    names = [v.get('name') for v in dashboard['templating']['list']]

    # Act
    var = session_variables(dashboard)[0]
    sql = _variable_sql(var)

    # Assert
    assert 'session_id AS __value' in sql
    assert 'ORDER BY started_at DESC, session_id DESC' in sql
    assert not re.search(r'\blimit\b', sql, re.I), sql
    assert var.get('definition') == sql
    assert names.index('session') == names.index('DS') + 1


# ---------- AC-37: message table ----------------------------------------------

# AC-37 ([결정] 2: LIMIT 200)
def test_ac37_single_neemba_pg_table_panel_reads_selected_session_translations():
    # Arrange
    dashboard = load_dashboard()

    # Act
    panels = message_panels(dashboard)

    # Assert
    assert [p.get('id') for p in panels] == [22]
    panel = panels[0]
    assert panel['type'] == 'table'
    assert panel['datasource'] == PG_DATASOURCE
    assert len(panel['targets']) == 1
    target = panel['targets'][0]
    sql = target['rawSql']
    assert target['format'] == 'table'
    assert 'FROM app.translations' in sql
    assert 'session_id = ${session:sqlstring}' in sql
    assert 'ORDER BY created_at DESC' in sql
    assert re.search(r'\bLIMIT 200\b', sql), sql
    for column in ('created_at', 'source_text', 'translated_text'):
        assert column in sql, column


# AC-37 boundary: rows with the same created_at keep a stable order (id DESC),
# and the target itself points at neemba-pg (not ${DS}).
def test_ac37_message_sql_breaks_created_at_ties_by_id_and_target_uses_neemba_pg():
    # Arrange
    panel = message_panels(load_dashboard())[0]

    # Act
    target = panel['targets'][0]

    # Assert
    assert 'ORDER BY created_at DESC, id DESC' in target['rawSql']
    assert target['datasource'] == PG_DATASOURCE
    assert target.get('rawQuery') is True


# ---------- AC-38: SQL touches only the two granted tables --------------------

# AC-38
def test_ac38_dashboard_sql_references_only_sessions_and_translations():
    # Arrange
    dashboard = load_dashboard()

    # Act
    sql = dashboard_sql(dashboard)
    tables = sql_tables(sql)

    # Assert
    assert len(sql) == 2, sql
    assert tables <= ALLOWED_SQL_TABLES, tables
    assert tables == ALLOWED_SQL_TABLES


# AC-38 mutation self-check: a JOIN onto a non-granted table is caught.
def test_ac38_table_check_catches_join_on_ws_blips_and_alembic_subquery():
    # Arrange
    dashboard = load_dashboard()
    mutated = copy.deepcopy(dashboard)
    target = message_panels(mutated)[0]['targets'][0]
    target['rawSql'] = target['rawSql'].replace(
        'FROM app.translations',
        'FROM app.translations JOIN app.ws_blips b ON b.session_id = app.translations.session_id',
    )
    sub = 'SELECT 1 WHERE EXISTS (select 1 from public.alembic_version)'

    # Act
    tables = sql_tables(dashboard_sql(mutated))
    sub_tables = sql_tables([sub])

    # Assert
    assert 'app.ws_blips' in tables
    assert not tables <= ALLOWED_SQL_TABLES
    assert sub_tables == {'public.alembic_version'}


# ---------- AC-39 / AC-40: layout (was AC-17) ---------------------------------

# AC-39 (was AC-17, monitor cell -> message table)
def test_ac39_latency_and_message_table_share_the_top_row_above_every_other_panel():
    # Arrange
    dashboard = load_dashboard()
    latency = latency_panels(dashboard)[0]
    message = message_panels(dashboard)[0]
    top = dashboard['panels']

    # Act
    lat_pos, msg_pos = latency['gridPos'], message['gridPos']
    top_bottom = max(lat_pos['y'] + lat_pos['h'], msg_pos['y'] + msg_pos['h'])
    others = [p for p in top if p['id'] not in (latency['id'], message['id'])]
    ordered = sorted(top, key=lambda p: (p['gridPos']['y'], p['gridPos']['x']))

    # Assert
    assert lat_pos['y'] == 0
    assert msg_pos['y'] == 0
    assert lat_pos['x'] < msg_pos['x']
    assert lat_pos['x'] + lat_pos['w'] <= msg_pos['x']
    assert msg_pos['x'] + msg_pos['w'] <= 24
    assert others, 'existing panels disappeared'
    bad = [p['id'] for p in others if p['gridPos']['y'] < top_bottom]
    assert bad == []
    assert [p['id'] for p in ordered[:2]] == [latency['id'], message['id']]


# AC-40 (was AC-17): existing panels are moved, not dropped or renumbered
def test_ac40_existing_twenty_panels_keep_ids_and_order_and_ids_are_unique():
    # Arrange
    dashboard = load_dashboard()

    # Act
    ids = [p['id'] for p in iter_panels(dashboard)]
    latency_id = latency_panels(dashboard)[0]['id']
    message_id = message_panels(dashboard)[0]['id']
    old = [p for p in dashboard['panels'] if p['id'] not in (latency_id, message_id)]
    old_by_pos = sorted(old, key=lambda p: (p['gridPos']['y'], p['gridPos']['x']))

    # Assert
    assert len(ids) == len(set(ids))
    assert [p['id'] for p in old_by_pos] == list(range(1, 21))
    assert {latency_id, message_id} == {21, 22}


# ---------- AC-41: wrapped cells ----------------------------------------------

# AC-41
def test_ac41_message_table_wraps_cell_text():
    # Arrange
    panel = message_panels(load_dashboard())[0]

    # Act
    cell = panel['fieldConfig']['defaults']['custom']['cellOptions']

    # Assert
    assert cell.get('type') == 'auto'
    assert cell.get('wrapText') is True


# ---------- AC-18: refresh ----------------------------------------------------

# AC-18 ([결정] 2 = 예: keep 30s)
def test_ac18_dashboard_refresh_stays_30s():
    # Arrange / Act
    dashboard = load_dashboard()

    # Assert
    assert dashboard['refresh'] == '30s'


# ---------- AC-32 / AC-35: compose --------------------------------------------

# AC-32 (FR-4: HTML sanitizing stays on)
def test_ac32_compose_never_mentions_disable_sanitize_html():
    # Arrange
    text = COMPOSE_PROD.read_text(encoding='utf-8')

    # Act
    hits = [ln for ln in text.splitlines() if 'GF_PANELS_DISABLE_SANITIZE_HTML' in ln]

    # Assert
    assert hits == []


# AC-35
def test_ac35_grafana_gets_db_name_and_reader_password_with_soft_default_and_no_env_file():
    # Arrange
    block = compose_service_block('grafana')
    text = COMPOSE_PROD.read_text(encoding='utf-8')

    # Act
    stripped = [ln.strip() for ln in block]
    hard_required = [
        ln for ln in text.splitlines()
        if ('POSTGRES_DATABASE' in ln or 'GRAFANA_DB_PASSWORD' in ln) and ':?' in ln
    ]
    env_file_lines = [ln for ln in stripped if ln.startswith('env_file')]

    # Assert
    assert 'POSTGRES_DATABASE: ${POSTGRES_DATABASE:-}' in stripped
    assert 'GRAFANA_DB_PASSWORD: ${GRAFANA_DB_PASSWORD:-}' in stripped
    assert hard_required == []
    assert env_file_lines == []


# AC-35 boundary: the reader password reaches Grafana only (not postgres/python
# via a new compose key) — exactly one compose line sets it.
def test_ac35_reader_password_is_set_only_in_the_grafana_service():
    # Arrange
    lines = COMPOSE_PROD.read_text(encoding='utf-8').splitlines()
    block = compose_service_block('grafana')

    # Act
    setters = [ln.strip() for ln in lines
               if ln.strip().startswith('GRAFANA_DB_PASSWORD:')]
    in_block = [ln.strip() for ln in block
                if ln.strip().startswith('GRAFANA_DB_PASSWORD:')]

    # Assert
    assert setters == ['GRAFANA_DB_PASSWORD: ${GRAFANA_DB_PASSWORD:-}']
    assert in_block == setters


# ---------- AC-33 / AC-34: PostgreSQL datasource provisioning -----------------

# AC-33
def test_ac33_postgres_datasource_file_declares_neemba_pg_as_grafana_reader():
    # Arrange
    assert PG_DATASOURCE_PATH.is_file(), f'missing {PG_DATASOURCE_PATH}'

    # Act
    lines = datasource_lines(PG_DATASOURCE_PATH)

    # Assert
    for expected in (
        'uid: neemba-pg',
        'type: grafana-postgresql-datasource',
        'url: postgres:5432',
        'user: grafana_reader',
        'isDefault: false',
        'editable: false',
        'database: $POSTGRES_DATABASE',
    ):
        assert expected in lines, expected


# AC-34
def test_ac34_password_comes_only_from_env_and_prometheus_stays_the_only_default():
    # Arrange
    pg_lines = datasource_lines(PG_DATASOURCE_PATH)
    files = sorted(p for p in DATASOURCES_DIR.iterdir() if p.is_file())

    # Act
    password_lines = [ln for ln in pg_lines if ln.startswith('password:')]
    defaults = [
        (path.name, ln) for path in files
        for ln in datasource_lines(path) if ln == 'isDefault: true'
    ]

    # Assert
    assert password_lines == ['password: $GRAFANA_DB_PASSWORD']
    assert defaults == [(PROM_DATASOURCE_PATH.name, 'isDefault: true')]


# ---------- AC-21: prod nginx ------------------------------------------------

# AC-21
def test_ac21_monitor_origin_root_redirects_to_dashboard_with_302():
    # Arrange
    block = server_block(prod_conf(), 'server_name monitor.neemba.app;')

    # Act
    locs = locations(block)

    # Assert
    assert '= /' in locs
    assert 'return 302 /grafana/d/neemba-perf;' in locs['= /']


# AC-21
def test_ac21_monitor_page_is_served_under_monitor_path():
    # Arrange
    block = server_block(prod_conf(), 'server_name monitor.neemba.app;')

    # Act
    locs = locations(block)

    # Assert
    assert 'return 301 /monitor/;' in locs['= /monitor']
    assert 'root /var/www/html;' in locs['/monitor/']
    assert 'try_files $uri $uri/ /monitor/index.html;' in locs['/monitor/']


# AC-21
def test_ac21_legacy_root_location_grafana_csp_and_old_redirect_are_kept():
    # Arrange
    conf = prod_conf()
    block = server_block(conf, 'server_name monitor.neemba.app;')
    main = server_block(conf, 'server_name neemba.app www.neemba.app;')

    # Act
    locs = locations(block)
    main_locs = locations(main)

    # Assert
    assert 'root /var/www/html/monitor;' in locs['/']
    assert "frame-ancestors 'self'" in locs['/grafana/']
    assert 'return 301 /grafana/;' in locs['= /grafana']
    assert ('return 301 https://monitor.neemba.app$1$is_args$args;'
            in main_locs['~ ^/monitor(/.*)?$'])


# ---------- AC-22: dev nginx -------------------------------------------------

# AC-22
def test_ac22_dev_has_resolver_and_relative_root_redirect_to_dashboard():
    # Arrange
    conf = dev_conf()
    block = server_block(conf, 'server_name _;')

    # Act
    locs = locations(block)

    # Assert
    assert re.search(r'^\s*resolver\s+127\.0\.0\.11\b', conf, re.M)
    assert 'absolute_redirect off;' in locs['= /']
    assert 'return 302 /grafana/d/neemba-perf;' in locs['= /']


# AC-22
def test_ac22_dev_proxies_grafana_through_a_variable_upstream_with_csp():
    # Arrange
    block = server_block(dev_conf(), 'server_name _;')

    # Act
    locs = locations(block)
    grafana = locs['/grafana/']

    # Assert
    assert 'set $grafana_upstream grafana:3000;' in grafana
    assert 'proxy_pass http://$grafana_upstream;' in grafana
    assert "frame-ancestors 'self'" in grafana


# AC-22
def test_ac22_dev_keeps_existing_monitor_locations():
    # Arrange
    block = server_block(dev_conf(), 'server_name _;')

    # Act
    locs = locations(block)

    # Assert
    assert 'return 301 /monitor/;' in locs['= /monitor']
    assert 'try_files $uri $uri/ /monitor/index.html;' in locs['/monitor']

# ---------- session label & narrow columns (2026-12-21 dev 390px follow-up) ----

# The label shows the short id (8 chars, same as the monitor and Discord alerts)
# and the languages that already have rows, so a sentence shown twice in two
# languages is not mistaken for a duplicate send.
def test_session_label_shows_short_id_and_languages_from_translations():
    # Arrange
    var = session_variables(load_dashboard())[0]

    # Act
    sql = _variable_sql(var)

    # Assert
    assert 'left(session_id::text, 8)' in sql
    assert 'string_agg(DISTINCT t.target_lang' in sql
    assert 'FROM app.translations t WHERE t.session_id = app.sessions.session_id' in sql


# On 390px the time and language columns took the width and pushed the source
# and translation off screen. Time is HH:MM:SS in KST with a fixed width; the
# language column is dropped because the session label already lists languages.
def test_message_table_time_is_hh_mm_ss_narrow_and_has_no_language_column():
    # Arrange
    panel = message_panels(load_dashboard())[0]

    # Act
    sql = panel['targets'][0]['rawSql']
    widths = {
        o['matcher']['options']: {p['id']: p['value'] for p in o['properties']}.get('custom.width')
        for o in panel['fieldConfig']['overrides']
        if o['matcher']['id'] == 'byName'
    }

    # Assert
    assert "to_char(created_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI:SS') AS \"시각\"" in sql
    time_width = widths.get('시각')
    assert time_width is not None and time_width <= 90
    # Grafana's default 150px column minimum made 80 + 150 + 150 overflow 390px.
    min_width = panel['fieldConfig']['defaults']['custom'].get('minWidth')
    assert min_width is not None and min_width <= 120
    assert 'target_lang' not in sql
    assert '언어' not in widths
