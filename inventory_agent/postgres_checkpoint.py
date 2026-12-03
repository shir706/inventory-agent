"""Persistent Postgres checkpoint connection helpers for Stage 3."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit
from typing import Any

from psycopg.conninfo import make_conninfo
from psycopg_pool import ConnectionPool

EXPECTED_CHECKPOINT_MIGRATION = 9


def validate_session_pooler_uri(db_uri: str) -> None:
    """Require SSL and Supavisor session pooling (port 5432), without echoing URI."""
    try:
        parsed = urlsplit(db_uri)
        query = parse_qs(parsed.query)
        port = parsed.port
    except Exception as exc:
        raise ValueError("SUPABASE_DB_URI must be a valid PostgreSQL URI") from exc
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise ValueError("SUPABASE_DB_URI must use postgres:// or postgresql://")
    if not parsed.hostname or not parsed.hostname.endswith(".pooler.supabase.com") or port != 5432:
        raise ValueError("Use the Supabase session pooler hostname on port 5432")
    if query.get("sslmode", [""])[-1] not in {"require", "verify-ca", "verify-full"}:
        raise ValueError("SUPABASE_DB_URI must include sslmode=require (or stronger)")
    if not parsed.username or not parsed.password or not parsed.path.strip("/"):
        raise ValueError("SUPABASE_DB_URI must include database login details")


def connect_checkpoint_store(db_uri: str) -> tuple[ConnectionPool, int]:
    """Open a persistent pool, apply checkpoint search_path, and verify frozen DDL.

    This deliberately never calls PostgresSaver.setup(); the pre-applied DDL must
    already exist and have the expected migration rows 0 through 9.
    """
    validate_session_pooler_uri(db_uri)
    conninfo = make_conninfo(db_uri, options="-c search_path=inventory_checkpoints")
    pool = ConnectionPool(
        conninfo=conninfo,
        min_size=1,
        max_size=4,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0, "connect_timeout": 10},
    )
    try:
        pool.open(wait=True, timeout=15)
        with pool.connection(timeout=10) as conn:
            versions = conn.execute(
                "SELECT v FROM checkpoint_migrations ORDER BY v"
            ).fetchall()
            values = [int(row[0]) for row in versions]
            if values != list(range(EXPECTED_CHECKPOINT_MIGRATION + 1)):
                raise RuntimeError(
                    "Checkpoint schema migration mismatch: expected frozen versions 0 through 9; "
                    "no runtime upgrade was attempted."
                )
            required = conn.execute(
                "SELECT to_regclass('inventory_checkpoints.checkpoints'), "
                "to_regclass('inventory_checkpoints.checkpoint_blobs'), "
                "to_regclass('inventory_checkpoints.checkpoint_writes')"
            ).fetchone()
            if any(value is None for value in required):
                raise RuntimeError("The pre-applied inventory checkpoint tables are incomplete")
            conn.execute("SELECT 1").fetchone()
        return pool, EXPECTED_CHECKPOINT_MIGRATION
    except Exception:
        pool.close()
        raise


def close_checkpoint_pool(pool: Any | None) -> None:
    """Close all persistent PostgreSQL connections when the notebook session ends."""
    if pool is not None:
        pool.close()
