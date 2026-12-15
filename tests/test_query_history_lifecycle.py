"""Startup recovery and long-running query lifecycle regression tests."""

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.query_history import QueryHistoryMySQL
from app.repositories.mysql.meta.query_history_repository import (
    QueryHistoryRepository,
    QueryHistoryRunningError,
)


class _AsyncSessionAdapter:
    """Run the production repository's real SQL against an in-memory SQLite fixture."""

    def __init__(self, session):
        self.session = session

    def add(self, instance):
        self.session.add(instance)

    async def execute(self, statement):
        return self.session.execute(statement)

    async def commit(self):
        self.session.commit()

    async def refresh(self, instance):
        self.session.refresh(instance)

    async def delete(self, instance):
        self.session.delete(instance)


def _store(*rows):
    engine = create_engine("sqlite://")
    QueryHistoryMySQL.__table__.create(engine)
    with Session(engine) as session:
        session.add_all(rows)
        session.commit()
    return engine


def _history(history_id, status, updated_at):
    return QueryHistoryMySQL(
        id=history_id,
        query=f"query {history_id}",
        status=status,
        summary="connecting",
        row_count=0,
        created_at=updated_at - timedelta(minutes=1),
        updated_at=updated_at,
    )


def _statuses(engine):
    with Session(engine) as session:
        return {row.id: row.status for row in session.query(QueryHistoryMySQL).all()}


def test_mark_stale_running_recovers_only_running_before_startup():
    startup = datetime(2026, 12, 15, 12)
    engine = _store(
        _history("before", "running", startup - timedelta(seconds=1)),
        _history("boundary", "running", startup),
        _history("after", "running", startup + timedelta(seconds=1)),
        _history("done", "done", startup - timedelta(seconds=1)),
        _history("error", "error", startup - timedelta(seconds=1)),
        _history("stopped", "stopped", startup - timedelta(seconds=1)),
    )
    with Session(engine) as session:
        repo = QueryHistoryRepository(_AsyncSessionAdapter(session))
        recovered = asyncio.run(repo.mark_stale_running(startup_time=startup))

    assert recovered == 1
    assert _statuses(engine) == {
        "before": "error",
        "boundary": "running",
        "after": "running",
        "done": "done",
        "error": "error",
        "stopped": "stopped",
    }


def test_running_query_protected_from_delete_until_grace_expires():
    now = datetime(2026, 12, 15, 12)
    engine = _store(
        _history("protected", "running", now - timedelta(seconds=1800)),
        _history("expired", "running", now - timedelta(seconds=1861)),
    )
    with Session(engine) as session:
        repo = QueryHistoryRepository(_AsyncSessionAdapter(session))
        with pytest.raises(QueryHistoryRunningError):
            asyncio.run(repo.delete("protected", now=now))
        assert asyncio.run(repo.delete("expired", now=now)) is True

    assert _statuses(engine) == {"protected": "running"}


def test_create_stamps_updated_at():
    engine = _store()
    before = datetime.now()
    with Session(engine) as session:
        repo = QueryHistoryRepository(_AsyncSessionAdapter(session))
        created = asyncio.run(repo.create("new", "query"))
    after = datetime.now()

    assert before <= created.updated_at <= after
