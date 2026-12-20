"""grafana_reader: read-only DB login for the control-room dashboard

Revision ID: 0005_grafana_reader
Revises: 0004_client_diagnostics
Create Date: 2026-12-20

Grafana is reachable by anonymous Viewers who can send arbitrary SQL through
its query API, so the database itself is the boundary: this role gets SELECT on
two tables and nothing else.

A migration runs once. If GRAFANA_DB_PASSWORD is not in the environment at that
moment, the role is left without a password, and adding the variable later does
NOT apply it — set it by hand (``\\password grafana_reader``).
"""
import os
from typing import Final, Mapping, Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0005_grafana_reader"
down_revision: Union[str, Sequence[str], None] = "0004_client_diagnostics"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ROLE: Final = "grafana_reader"
READABLE_TABLES: Final = ("app.sessions", "app.translations")
PASSWORD_ENV: Final = "GRAFANA_DB_PASSWORD"
PASSWORD_SETTING: Final = "neemba.grafana_reader_password"


def role_statements() -> list[str]:
    """Idempotent upgrade SQL: create the role if absent, then grant."""
    # Roles are cluster-wide, not per database, so it may already exist.
    create = f"""
    DO $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ROLE}') THEN
            CREATE ROLE {ROLE} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
        END IF;
    END
    $$
    """
    return [
        create,
        f"GRANT USAGE ON SCHEMA app TO {ROLE}",
        f"GRANT SELECT ON {', '.join(READABLE_TABLES)} TO {ROLE}",
    ]


def drop_statements() -> list[str]:
    """Downgrade SQL: remove the role's grants, then the role, if present."""
    return [
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ROLE}') THEN
                DROP OWNED BY {ROLE};
                DROP ROLE {ROLE};
            END IF;
        END
        $$
        """
    ]


def reader_password(environ: Mapping[str, str]) -> str | None:
    """The stripped password from the environment; None when missing or blank."""
    return environ.get(PASSWORD_ENV, "").strip() or None


def set_reader_password(bind: sa.engine.Connection, password: str) -> None:
    """Give the role a login password inside the caller's transaction."""
    # ALTER ROLE takes no bind parameters. The value travels as a bound,
    # transaction-local setting and the server quotes it with quote_literal.
    bind.execute(
        sa.text("SELECT set_config(:name, :pw, true)"),
        {"name": PASSWORD_SETTING, "pw": password},
    )
    bind.execute(sa.text(f"""
    DO $$
    BEGIN
        EXECUTE 'ALTER ROLE {ROLE} LOGIN PASSWORD '
            || quote_literal(current_setting('{PASSWORD_SETTING}'));
    END
    $$
    """))


def upgrade() -> None:
    """Upgrade schema."""
    for statement in role_statements():
        op.execute(statement)
    password = reader_password(os.environ)
    if password is not None:
        set_reader_password(op.get_bind(), password)


def downgrade() -> None:
    """Downgrade schema."""
    for statement in drop_statements():
        op.execute(statement)
