"""connect_db takes an advisory lock before creating extensions and tables, so the api,
setup and worker processes starting together on a fresh database take turns instead of
failing with "duplicate key"."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import pytest

from app.core import database


class _FakeConn:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def execute(self, statement, params=None):
        self.log.append(str(statement))
        if params is not None:
            self.log.append(f"params={params}")
        return MagicMock()

    async def run_sync(self, fn):
        self.log.append("create_all")


class _FakeEngine:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    @asynccontextmanager
    async def begin(self):
        yield _FakeConn(self.log)


@pytest.fixture
def fake_engine(monkeypatch):
    log: list[str] = []
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_session_factory", None)
    monkeypatch.setattr(database, "_db_proxy", None)
    monkeypatch.setattr(database, "create_async_engine", lambda *a, **k: _FakeEngine(log))
    monkeypatch.setattr(database, "async_sessionmaker", lambda *a, **k: MagicMock())
    yield log
    database._engine = None
    database._session_factory = None
    database._db_proxy = None


async def test_advisory_lock_is_taken_before_schema_creation(fake_engine):
    await database.connect_db()

    log = fake_engine
    assert "pg_advisory_xact_lock" in log[0]
    assert log[1] == f"params={{'key': {database.SCHEMA_INIT_LOCK_KEY}}}"
    first_extension = next(i for i, s in enumerate(log) if "CREATE EXTENSION" in s)
    assert first_extension > 0
    assert log.index("create_all") > first_extension


async def test_lock_is_transaction_scoped(fake_engine):
    """A session-level lock would outlive the transaction and block the other processes."""
    await database.connect_db()

    assert not any("pg_advisory_lock(" in s for s in fake_engine)
    assert any("pg_advisory_xact_lock(" in s for s in fake_engine)
