import asyncio
import json
from datetime import UTC, datetime

from core import portal_changes as portal
from core.models.remote_sessions import RemoteSessionEvent
from sqlalchemy.orm import Session


def test_only_committed_hints_leave_the_session(monkeypatch):
    monkeypatch.setattr(portal, "_stream", asyncio.Queue())
    monkeypatch.setattr(portal, "_pending", {})
    monkeypatch.setattr(portal, "_ready", asyncio.Event())

    def record(session, seq):
        row = RemoteSessionEvent(
            cursor=seq,
            sn="private",
            event_id=str(seq),
            event_type="opened",
            occurred_at=datetime.now(UTC),
            payload={"hidden": True},
        )
        portal.mark_feed(session, row)

    with Session() as db:
        with db.begin():
            record(db, 1)
            with db.begin_nested() as failed:
                record(db, 2)
                failed.rollback()
            with db.begin_nested():
                record(db, 3)
            assert portal._stream.empty() and not portal._pending
        with db.begin() as tx:
            record(db, 4)
            tx.rollback()
        assert not db.info
    rows = [json.loads(portal._stream.get_nowait()) for _ in range(2)]
    assert [r["cursor"] for r in rows] == [1, 3]
    assert all(
        set(r) == {"v", "event_id", "cursor", "event_type", "occurred_at"} for r in rows
    )
    assert portal._stream.empty() and portal._pending == {"private": {"feed"}}
