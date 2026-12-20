"""Control-room config static checks (grafana-control-room DESIGN §4-5,
AC-15..AC-18, AC-20..AC-22).

perf.json gains a latency panel and a monitor-iframe text panel on the top
row; prod nginx sends monitor.neemba.app/ to the dashboard and serves the
monitor under /monitor/; dev nginx gets the same root redirect plus a
/grafana/ proxy; compose turns off Grafana's HTML sanitizer so the iframe is
not sandboxed. Runtime routing/rendering is out of scope (DESIGN §6 [사실]).
"""
import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
DASHBOARD_PATH = REPO_ROOT / 'infra' / 'grafana' / 'provisioning' / 'dashboards' / 'perf.json'
PROD_NGINX = REPO_ROOT / 'infra' / 'nginx' / 'nginx.conf'
DEV_NGINX = REPO_ROOT / 'infra' / 'nginx' / 'dev' / 'nginx.conf'
COMPOSE_PROD = REPO_ROOT / 'docker-compose.prod.yml'

LATENCY_BUCKET = 'neemba_hub_delivery_latency_seconds_bucket'
EXPECTED_DATASOURCE = {'type': 'prometheus', 'uid': '${DS}'}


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


def monitor_panels(dashboard: dict) -> list[dict]:
    found = []
    for p in iter_panels(dashboard):
        if p.get('type') != 'text':
            continue
        options = p.get('options', {})
        content = options.get('content', '')
        if (options.get('mode') == 'html' and '<iframe' in content
                and 'src="/monitor/"' in content and 'sandbox' not in content):
            found.append(p)
    return found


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


# ---------- AC-16: monitor iframe panel --------------------------------------

# AC-16
def test_ac16_exactly_one_html_text_panel_iframes_the_monitor_without_sandbox():
    # Arrange
    dashboard = load_dashboard()

    # Act
    panels = monitor_panels(dashboard)
    any_iframe = [
        p for p in iter_panels(dashboard)
        if '<iframe' in p.get('options', {}).get('content', '')
    ]

    # Assert
    assert len(panels) == 1
    assert len(any_iframe) == 1
    assert panels[0]['options']['mode'] == 'html'


# ---------- AC-17: layout -----------------------------------------------------

# AC-17
def test_ac17_latency_and_monitor_share_the_top_row_above_every_other_panel():
    # Arrange
    dashboard = load_dashboard()
    latency = latency_panels(dashboard)[0]
    monitor = monitor_panels(dashboard)[0]
    top = dashboard['panels']

    # Act
    lat_pos, mon_pos = latency['gridPos'], monitor['gridPos']
    top_bottom = max(lat_pos['y'] + lat_pos['h'], mon_pos['y'] + mon_pos['h'])
    others = [p for p in top if p['id'] not in (latency['id'], monitor['id'])]
    ordered = sorted(top, key=lambda p: (p['gridPos']['y'], p['gridPos']['x']))

    # Assert
    assert lat_pos['y'] == 0
    assert mon_pos['y'] == 0
    assert lat_pos['x'] < mon_pos['x']
    assert lat_pos['x'] + lat_pos['w'] <= mon_pos['x']
    assert mon_pos['x'] + mon_pos['w'] <= 24
    assert others, 'existing panels disappeared'
    bad = [p['id'] for p in others if p['gridPos']['y'] < top_bottom]
    assert bad == []
    assert [p['id'] for p in ordered[:2]] == [latency['id'], monitor['id']]


# AC-17: existing panels are moved, not dropped or renumbered
def test_ac17_existing_twenty_panels_keep_ids_and_order_and_ids_are_unique():
    # Arrange
    dashboard = load_dashboard()

    # Act
    ids = [p['id'] for p in iter_panels(dashboard)]
    latency_id = latency_panels(dashboard)[0]['id']
    monitor_id = monitor_panels(dashboard)[0]['id']
    old = [p for p in dashboard['panels'] if p['id'] not in (latency_id, monitor_id)]
    old_by_pos = sorted(old, key=lambda p: (p['gridPos']['y'], p['gridPos']['x']))

    # Assert
    assert len(ids) == len(set(ids))
    assert [p['id'] for p in old_by_pos] == list(range(1, 21))
    assert {latency_id, monitor_id} == {21, 22}


# ---------- AC-18: refresh ----------------------------------------------------

# AC-18 ([결정] 2 = 예: keep 30s)
def test_ac18_dashboard_refresh_stays_30s():
    # Arrange / Act
    dashboard = load_dashboard()

    # Assert
    assert dashboard['refresh'] == '30s'


# ---------- AC-20: compose ----------------------------------------------------

# AC-20
def test_ac20_grafana_disables_html_sanitize_with_a_sandbox_reason_comment():
    # Arrange
    block = compose_service_block('grafana')

    # Act
    setting = [ln.strip() for ln in block
               if ln.strip().startswith('GF_PANELS_DISABLE_SANITIZE_HTML')]
    comments = [ln for ln in block if ln.strip().startswith('#')]

    # Assert
    assert setting == ['GF_PANELS_DISABLE_SANITIZE_HTML: "true"']
    assert any('sandbox' in c for c in comments)


# AC-20 boundary: only Grafana gets the flag
def test_ac20_sanitize_flag_appears_only_in_the_grafana_service():
    # Arrange
    text = COMPOSE_PROD.read_text(encoding='utf-8')

    # Act
    occurrences = [ln for ln in text.splitlines()
                   if 'GF_PANELS_DISABLE_SANITIZE_HTML' in ln
                   and not ln.strip().startswith('#')]

    # Assert
    assert len(occurrences) == 1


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
