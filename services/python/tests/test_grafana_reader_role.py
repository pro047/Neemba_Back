"""grafana_reader read-only role (grafana-control-room-m2 DESIGN §2.2-2.4, §4.1,
AC-44..AC-52).

Static checks load migration 0005 straight from its file (no DB needed).
Test-DB checks use the shared `_pg_server` / `pg_pool` fixtures (skipped when
docker is unavailable): each test sets a known password through
`set_reader_password` as the superuser, then logs in as grafana_reader with
asyncpg and probes what the role may and may not do.
"""
from __future__ import annotations

import importlib.util
import inspect
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SERVICE_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = SERVICE_ROOT / "migrations" / "versions" / "0005_grafana_reader.py"

ROLE = "grafana_reader"
EXPECTED_GRANTS = [
    "GRANT USAGE ON SCHEMA app TO grafana_reader",
    "GRANT SELECT ON app.sessions, app.translations TO grafana_reader",
]
KNOWN_PASSWORD = "reader-test-pw"


# ---------- helpers -----------------------------------------------------------

def load_migration() -> ModuleType:
    assert MIGRATION_PATH.is_file(), f"missing {MIGRATION_PATH}"
    spec = importlib.util.spec_from_file_location("migration_0005_grafana_reader", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _norm(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip().rstrip(";").strip()


def _alembic(env: dict, *args: str, extra: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=SERVICE_ROOT,
        env={**os.environ, **env, **(extra or {})},
        capture_output=True, text=True, check=False,
    )


def _sync_url(env: dict) -> str:
    return (
        f"postgresql+psycopg://{env['POSTGRES_USER']}:{env['POSTGRES_PASSWORD']}"
        f"@{env['POSTGRES_HOST']}:{env['POSTGRES_PORT']}/{env['POSTGRES_DATABASE']}"
    )


def set_password_as_superuser(env: dict, password: str) -> None:
    import sqlalchemy

    module = load_migration()
    engine = sqlalchemy.create_engine(_sync_url(env))
    try:
        with engine.begin() as conn:
            module.set_reader_password(conn, password)
    finally:
        engine.dispose()


async def _connect(env: dict, *, user: str | None = None, password: str | None = None):
    import asyncpg

    return await asyncpg.connect(
        host=env["POSTGRES_HOST"], port=int(env["POSTGRES_PORT"]),
        user=user or env["POSTGRES_USER"],
        password=password if password is not None else env["POSTGRES_PASSWORD"],
        database=env["POSTGRES_DATABASE"],
    )


async def _superuser_fetchval(env: dict, sql: str, *args):
    conn = await _connect(env)
    try:
        return await conn.fetchval(sql, *args)
    finally:
        await conn.close()


async def _role_exists(env: dict) -> bool:
    return await _superuser_fetchval(env, "SELECT count(*) FROM pg_roles WHERE rolname = $1", ROLE) == 1


async def _counts(env: dict) -> tuple[int, int]:
    conn = await _connect(env)
    try:
        return (
            await conn.fetchval("SELECT count(*) FROM app.sessions"),
            await conn.fetchval("SELECT count(*) FROM app.translations"),
        )
    finally:
        await conn.close()


async def _seed(pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO app.sessions (session_id) VALUES ($1)", "sess-reader-1")
        await conn.execute(
            "INSERT INTO app.translations (session_id, source_text, translated_text, target_lang) "
            "VALUES ($1, $2, $3, $4)",
            "sess-reader-1", "안녕하세요", "Hello", "en",
        )


# ---------- AC-44: role_statements / revision (static) -----------------------

# AC-44
def test_ac44_role_statements_grant_only_usage_and_select_on_two_tables():
    # Arrange
    module = load_migration()

    # Act
    statements = [_norm(s) for s in module.role_statements()]
    joined = " ".join(statements)
    grants = [s for s in statements if s.upper().startswith("GRANT")]

    # Assert
    assert len(statements) == 3, statements
    assert statements[1:] == EXPECTED_GRANTS
    assert grants == EXPECTED_GRANTS
    assert len(re.findall(r"\bGRANT\b", joined, re.I)) == 2
    for privilege in ("ALL", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "CREATE"):
        for grant in grants:
            assert not re.search(rf"\b{privilege}\b", grant, re.I), (privilege, grant)
    assert "PASSWORD" not in joined.upper()


# AC-44: statement 1 is an idempotent DO block creating a locked-down LOGIN role
def test_ac44_create_role_is_guarded_by_pg_roles_and_locked_down():
    # Arrange
    module = load_migration()

    # Act
    create = _norm(module.role_statements()[0])

    # Assert
    assert create.upper().startswith("DO ")
    assert "pg_roles" in create
    assert re.search(r"\bCREATE ROLE grafana_reader\b", create)
    for attr in ("LOGIN", "NOSUPERUSER", "NOCREATEDB", "NOCREATEROLE", "NOREPLICATION"):
        assert re.search(rf"\b{attr}\b", create), attr


# AC-44: revision chain and public constants
def test_ac44_revision_follows_0004_and_constants_match_design():
    # Arrange / Act
    module = load_migration()

    # Assert
    assert module.revision == "0005_grafana_reader"
    assert module.down_revision == "0004_client_diagnostics"
    assert module.ROLE == "grafana_reader"
    assert tuple(module.READABLE_TABLES) == ("app.sessions", "app.translations")
    assert module.PASSWORD_ENV == "GRAFANA_DB_PASSWORD"
    assert module.PASSWORD_SETTING == "neemba.grafana_reader_password"


# AC-44 (downgrade side): drop is guarded and drops owned objects before the role
def test_ac44_drop_statements_drop_owned_then_role_only_if_present():
    # Arrange
    module = load_migration()

    # Act
    joined = " ".join(_norm(s) for s in module.drop_statements())

    # Assert
    assert "pg_roles" in joined
    owned = joined.find("DROP OWNED BY grafana_reader")
    role = joined.find("DROP ROLE grafana_reader")
    assert owned != -1 and role != -1, joined
    assert owned < role


# AC-44 (§2.4): set_reader_password never builds SQL with '%' and binds the value
def test_ac44_set_reader_password_uses_bound_setting_and_quote_literal_without_percent():
    # Arrange
    module = load_migration()

    # Act
    source = inspect.getsource(module.set_reader_password)

    # Assert
    assert "%" not in source
    assert "set_config" in source
    assert ":pw" in source
    assert "quote_literal" in source
    assert "current_setting" in source


# ---------- AC-45: reader_password (static) ----------------------------------

# AC-45
def test_ac45_reader_password_is_none_when_missing_or_blank_and_stripped_otherwise():
    # Arrange
    module = load_migration()

    # Act
    missing = module.reader_password({})
    blank = module.reader_password({"GRAFANA_DB_PASSWORD": "  "})
    empty = module.reader_password({"GRAFANA_DB_PASSWORD": ""})
    given = module.reader_password({"GRAFANA_DB_PASSWORD": "pw"})
    padded = module.reader_password({"GRAFANA_DB_PASSWORD": "  pw \n"})
    other_key = module.reader_password({"POSTGRES_PASSWORD": "pw"})

    # Assert
    assert missing is None
    assert blank is None
    assert empty is None
    assert given == "pw"
    assert padded == "pw"
    assert other_key is None


# ---------- AC-46..AC-50: test DB --------------------------------------------

# AC-46
async def test_ac46_reader_can_select_sessions_and_translations_rows(pg_pool, _pg_server):
    # Arrange
    env = _pg_server
    await _seed(pg_pool)
    set_password_as_superuser(env, KNOWN_PASSWORD)
    conn = await _connect(env, user=ROLE, password=KNOWN_PASSWORD)

    try:
        # Act
        sessions = await conn.fetchval("SELECT count(*) FROM app.sessions")
        translations = await conn.fetchval("SELECT count(*) FROM app.translations")
        row = await conn.fetchrow(
            "SELECT session_id, translated_text FROM app.translations WHERE session_id = $1",
            "sess-reader-1",
        )
    finally:
        await conn.close()

    # Assert
    assert sessions == 1
    assert translations == 1
    assert (row["session_id"], row["translated_text"]) == ("sess-reader-1", "Hello")


# AC-47
@pytest.mark.parametrize("table", ["app.ws_blips", "app.client_diagnostics", "public.alembic_version"])
async def test_ac47_reader_cannot_select_other_tables(pg_pool, _pg_server, table):
    import asyncpg

    # Arrange
    env = _pg_server
    set_password_as_superuser(env, KNOWN_PASSWORD)
    conn = await _connect(env, user=ROLE, password=KNOWN_PASSWORD)

    try:
        # Act / Assert
        with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
            await conn.fetchval(f"SELECT count(*) FROM {table}")
    finally:
        await conn.close()


# AC-48
@pytest.mark.parametrize("sql", [
    "INSERT INTO app.sessions (session_id) VALUES ('evil')",
    "UPDATE app.sessions SET ended_at = now()",
    "DELETE FROM app.sessions",
    "TRUNCATE app.sessions",
    "INSERT INTO app.translations (session_id, source_text, translated_text) VALUES ('evil', 'a', 'b')",
    "UPDATE app.translations SET translated_text = 'x'",
    "DELETE FROM app.translations",
    "TRUNCATE app.translations",
])
async def test_ac48_reader_cannot_write_or_truncate_and_row_counts_stay(pg_pool, _pg_server, sql):
    import asyncpg

    # Arrange
    env = _pg_server
    await _seed(pg_pool)
    set_password_as_superuser(env, KNOWN_PASSWORD)
    before = await _counts(env)
    conn = await _connect(env, user=ROLE, password=KNOWN_PASSWORD)

    try:
        # Act / Assert
        with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
            await conn.execute(sql)
    finally:
        await conn.close()

    # Assert
    assert before == (1, 1)
    assert await _counts(env) == before


# AC-49
@pytest.mark.parametrize("sql", [
    "CREATE TABLE app.evil (x int)",
    "CREATE TABLE public.evil (x int)",
    "DROP TABLE app.translations",
    "ALTER TABLE app.sessions ADD COLUMN x int",
])
async def test_ac49_reader_cannot_run_ddl(pg_pool, _pg_server, sql):
    import asyncpg

    # Arrange
    env = _pg_server
    set_password_as_superuser(env, KNOWN_PASSWORD)
    conn = await _connect(env, user=ROLE, password=KNOWN_PASSWORD)

    try:
        # Act / Assert
        with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
            await conn.execute(sql)
    finally:
        await conn.close()

    # Assert — nothing was created or dropped
    assert await _superuser_fetchval(env, "SELECT to_regclass('app.evil')::text") is None
    assert await _superuser_fetchval(env, "SELECT to_regclass('public.evil')::text") is None
    assert await _superuser_fetchval(env, "SELECT to_regclass('app.translations')::text") == "app.translations"
    assert await _superuser_fetchval(
        env,
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = 'app' AND table_name = 'sessions' AND column_name = 'x'",
    ) == 0


# AC-50
async def test_ac50_password_with_quotes_and_semicolon_logs_in_and_wrong_one_is_rejected(pg_pool, _pg_server):
    import asyncpg

    # Arrange
    env = _pg_server
    tricky = "p'w;-- \"x"

    # Act
    set_password_as_superuser(env, tricky)
    conn = await _connect(env, user=ROLE, password=tricky)
    try:
        who = await conn.fetchval("SELECT current_user")
    finally:
        await conn.close()

    # Assert
    assert who == ROLE
    with pytest.raises(asyncpg.exceptions.InvalidPasswordError):
        await _connect(env, user=ROLE, password="p'w;-- \"y")
    assert await _role_exists(env)


# ---------- AC-51 / AC-52: migration up/down on the test DB ------------------

# AC-51
async def test_ac51_downgrade_removes_role_and_upgrade_restores_select(pg_pool, _pg_server):
    # Arrange
    env = _pg_server
    await _seed(pg_pool)
    try:
        # Act
        down = _alembic(env, "downgrade", "0004_client_diagnostics")

        # Assert (downgraded)
        assert down.returncode == 0, down.stderr
        assert not await _role_exists(env)

        # Act
        up = _alembic(env, "upgrade", "head")

        # Assert (upgraded)
        assert up.returncode == 0, up.stderr
        assert await _role_exists(env)
        set_password_as_superuser(env, KNOWN_PASSWORD)
        conn = await _connect(env, user=ROLE, password=KNOWN_PASSWORD)
        try:
            assert await conn.fetchval("SELECT count(*) FROM app.sessions") == 1
            assert await conn.fetchval("SELECT count(*) FROM app.translations") == 1
        finally:
            await conn.close()
    finally:
        # protect other tests sharing the container
        _alembic(env, "upgrade", "head")


# AC-51 (§2.2 step 3): upgrade with GRAFANA_DB_PASSWORD sets it; blank leaves
# the role without a password.
async def test_ac51_upgrade_sets_password_from_env_and_leaves_none_when_blank(pg_pool, _pg_server):
    # Arrange
    env = _pg_server
    try:
        # Act — blank env
        assert _alembic(env, "downgrade", "0004_client_diagnostics").returncode == 0
        blank_up = _alembic(env, "upgrade", "head", extra={"GRAFANA_DB_PASSWORD": "  "})

        # Assert — role exists, no password stored
        assert blank_up.returncode == 0, blank_up.stderr
        assert await _superuser_fetchval(
            env, "SELECT rolpassword IS NULL FROM pg_authid WHERE rolname = $1", ROLE) is True

        # Act — env password
        assert _alembic(env, "downgrade", "0004_client_diagnostics").returncode == 0
        env_up = _alembic(env, "upgrade", "head", extra={"GRAFANA_DB_PASSWORD": "from-env-pw"})

        # Assert — that password logs in
        assert env_up.returncode == 0, env_up.stderr
        conn = await _connect(env, user=ROLE, password="from-env-pw")
        try:
            assert await conn.fetchval("SELECT current_user") == ROLE
        finally:
            await conn.close()
    finally:
        _alembic(env, "upgrade", "head")


# AC-52
async def test_ac52_upgrade_succeeds_when_role_already_exists(pg_pool, _pg_server):
    # Arrange
    env = _pg_server
    try:
        down = _alembic(env, "downgrade", "0004_client_diagnostics")
        assert down.returncode == 0, down.stderr
        su = await _connect(env)
        try:
            await su.execute(f"CREATE ROLE {ROLE}")
        finally:
            await su.close()

        # Act
        up = _alembic(env, "upgrade", "head")

        # Assert
        assert up.returncode == 0, up.stderr
        assert await _role_exists(env)
        assert await _superuser_fetchval(
            env, "SELECT has_table_privilege($1, 'app.translations', 'SELECT')", ROLE) is True
        assert await _superuser_fetchval(
            env, "SELECT has_table_privilege($1, 'app.translations', 'INSERT')", ROLE) is False
    finally:
        _alembic(env, "upgrade", "head")
