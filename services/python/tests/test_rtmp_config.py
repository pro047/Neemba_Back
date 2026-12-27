"""RTMP ingest config static checks (infra/rtmp/nginx.conf).

2026-12-25 outage guard: when OBS vanishes without a FIN/RST, nginx-rtmp
keeps the dead publisher in the slot and rejects every reconnect with
"already publishing". drop_idle_publisher is the only thing that frees it.
Runtime behaviour (drop after 30s, silent stream kept) is out of scope here.
"""
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
RTMP_CONF = REPO_ROOT / 'infra' / 'rtmp' / 'nginx.conf'


def live_block() -> str:
    """Body of `application live`, comments stripped (it has no nested blocks)."""
    conf = re.sub(r'#.*', '', RTMP_CONF.read_text(encoding='utf-8'))
    match = re.search(r'\bapplication\s+live\s*\{([^{}]*)\}', conf)
    assert match, 'application live block not found'
    return match.group(1)


def test_live_application_drops_idle_publisher_after_30s():
    values = re.findall(r'\bdrop_idle_publisher\s+(\S+?)\s*;', live_block())
    assert values == ['30s']
