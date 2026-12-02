"""#691 Phase 3 PR1: s7e691a1b2c3 adds and removes cameras.stream_config.

Runs on SQLite (temp file) in the normal backend suite. Set
``ARGUS_PG_MIGRATION_TEST_URL`` to a THROWAWAY Postgres database to run the
same round trip there (the test drops and recreates its ``public`` schema).
The CI postgres-migrations job also runs upgrade / downgrade -1 / upgrade on
Postgres, which exercises this revision while it is head.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa

BACKEND_DIR = Path(__file__).resolve().parents[1]
BEFORE = "r6e757a1b2c3"
TARGET = "s7e691a1b2c3"
PG_URL = os.environ.get("ARGUS_PG_MIGRATION_TEST_URL")


def _alembic(url: str, *args: str) -> str:
    env = dict(os.environ)
    env["DATABASE_URL"] = url
    env.setdefault("ENCRYPTION_KEY", "YhLHon9m3QOhb394b-Qa761Vgj9ij3oLlT-moS2oRcg=")
    env.setdefault("JWT_SECRET_KEY", "test-secret-not-for-production")
    env["PYTHONPATH"] = str(BACKEND_DIR)
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    return proc.stdout


def _columns(url: str) -> set:
    engine = sa.create_engine(url)
    try:
        return {c["name"] for c in sa.inspect(engine).get_columns("cameras")}
    finally:
        engine.dispose()


def _version(url: str) -> str:
    engine = sa.create_engine(url)
    try:
        with engine.connect() as conn:
            return conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar()
    finally:
        engine.dispose()


def _round_trip(url: str) -> None:
    _alembic(url, "upgrade", BEFORE)
    assert "stream_config" not in _columns(url)

    _alembic(url, "upgrade", TARGET)
    assert "stream_config" in _columns(url)
    assert _version(url) == TARGET

    engine = sa.create_engine(url)
    try:
        with engine.begin() as conn:
            nullable = {
                c["name"]: c["nullable"] for c in sa.inspect(conn).get_columns("cameras")
            }["stream_config"]
            assert nullable is True
    finally:
        engine.dispose()

    _alembic(url, "downgrade", BEFORE)
    assert "stream_config" not in _columns(url)
    assert _version(url) == BEFORE

    _alembic(url, "upgrade", "head")
    assert "stream_config" in _columns(url)


def test_single_alembic_head():
    out = _alembic("sqlite:///:memory:", "heads")
    heads = [line for line in out.splitlines() if line.strip()]
    assert len(heads) == 1, heads
    assert heads[0].startswith(TARGET) or "(head)" in heads[0]


def test_round_trip_sqlite(tmp_path):
    _round_trip(f"sqlite:///{tmp_path / 'stream_config.db'}")


@pytest.mark.skipif(not PG_URL, reason="ARGUS_PG_MIGRATION_TEST_URL not set")
def test_round_trip_postgres():
    engine = sa.create_engine(PG_URL)
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("DROP SCHEMA public CASCADE"))
            conn.execute(sa.text("CREATE SCHEMA public"))
    finally:
        engine.dispose()
    _round_trip(PG_URL)
