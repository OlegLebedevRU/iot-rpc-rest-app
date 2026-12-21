"""Camera state and bounded receipts commit under a single PostgreSQL row lock."""

from __future__ import annotations

import copy
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from core.camera import changes
from core.camera.authority_state import load_state
from core.camera.runtime_state import renewal
from core.models.camera_authority import CameraAuthority, CameraHistory
from core.models.db_helper import db_helper

HISTORY = {"commands": "command_order", "results": "result_order"}


def project(raw: dict, receipt: tuple[str, str, dict] | None = None) -> dict:
    """v3 keeps ordered references only. Legacy documents must pass full validation."""
    if not isinstance(raw, dict) or raw.get("version") != 3:
        return load_state(raw, detached=True)
    if type(raw["version"]) is not int or HISTORY.keys() & raw.keys():
        raise ValueError("camera_authority_corrupt")
    state = {**raw, "version": 2, "commands": {}, "results": {}}
    if receipt is not None:
        kind, key, payload = receipt
        state[kind][key] = payload
    return load_state(state, detached=True, projected=True)


async def hydrate(
    session: AsyncSession, sn: str, state: dict, ack_id: str | None = None
) -> None:
    """Only ACK and outbound ownership checks need previous command bodies."""
    ids = {
        j["value"].get("command_id")
        for j in state["jobs"][:16]
        if j["action"] == "ack" and isinstance(j["value"].get("command_id"), str)
    }
    ids.update(e["message"].get("command_id") for e in state["outbox"])
    if ack_id is not None:
        ids.add(ack_id)
    ids.intersection_update(state["command_order"])
    if ids:
        records = await session.execute(
            select(CameraHistory.key, CameraHistory.payload).where(
                CameraHistory.sn == sn,
                CameraHistory.kind == "commands",
                CameraHistory.key.in_(ids),
            )
        )
        state["commands"] = {k: v for k, v in records}
        if state["commands"].keys() != ids:
            raise ValueError("camera_history_missing")


async def persist(
    session: AsyncSession, sn: str, original: dict, state: dict, legacy: bool
) -> dict:
    rows = []
    retired = []
    for kind, order in HISTORY.items():
        old = set(original[order]) if not legacy else set()
        current = set(state[order])
        missing = current - old - state[kind].keys()
        if missing:
            raise ValueError("camera_history_missing")
        retired.extend((kind, key) for key in old - current)
        for key, payload in state[kind].items():
            if legacy or original[kind].get(key) != payload:
                rows.append({"sn": sn, "kind": kind, "key": key, "payload": payload})
    # Eviction and upsert touch disjoint keys under the same authority lock.
    # A full pair of rings still needs only one history write round trip.
    trim = (
        delete(CameraHistory).where(
            CameraHistory.sn == sn,
            tuple_(CameraHistory.kind, CameraHistory.key).in_(retired),
        )
        if retired
        else None
    )
    if rows:
        stmt = insert(CameraHistory).values(rows)
        upsert = stmt.on_conflict_do_update(
            index_elements=[CameraHistory.sn, CameraHistory.kind, CameraHistory.key],
            set_={"payload": stmt.excluded.payload},
        )
        await session.execute(
            upsert.add_cte(trim.cte()) if trim is not None else upsert
        )
    elif trim is not None:
        await session.execute(trim.execution_options(synchronize_session=False))
    return {**{k: v for k, v in state.items() if k not in HISTORY}, "version": 3}


class AuthorityStore:
    def __init__(self, sessions=None):
        self.sessions = sessions or db_helper.session_factory

    @asynccontextmanager
    async def locked(
        self, sn: str, *, ack_id: str | None = None, inbox: bool = False
    ) -> AsyncIterator[tuple[CameraAuthority, datetime]]:
        async with self.sessions() as session, session.begin():
            # The outer SELECT evaluates the volatile clock after LockRows.
            # A blocked writer must never receive the pre-lock timestamp.
            locked = aliased(
                CameraAuthority,
                select(CameraAuthority)
                .where(CameraAuthority.sn == sn)
                .with_for_update()
                .subquery(),
            )
            pair = (
                await session.execute(select(locked, func.clock_timestamp()))
            ).one_or_none()
            if pair is None:
                raise ValueError("camera_authority_not_provisioned")
            row, now = pair
            raw = row.state
            original = project(raw)
            legacy = raw["version"] != 3
            if not legacy:
                await hydrate(session, sn, original, ack_id)
            if original["commands"] and not legacy:
                load_state(original, detached=True, projected=True)
            if inbox and not legacy:
                # A client can enqueue/expire jobs or attach one successful
                # receipt. Only the issuer mutates the rest of the document.
                draft = {
                    **original,
                    "result_order": original["result_order"].copy(),
                    "results": {},
                    "commands": copy.deepcopy(original["commands"]),
                }
                if ack_id and (receipt := renewal(original, ack_id)):
                    draft["active"] = {**original["active"], "renewal": receipt.copy()}
                row.state = draft
            else:
                row.state = copy.deepcopy(original)
            yield row, now
            if legacy or row.state != original:
                load_state(row.state, detached=True, projected=not legacy)
                row.state = await persist(session, sn, original, row.state, legacy)
            else:
                row.state = raw

    async def get(self, sn: str) -> dict:
        """Live snapshot with ID indexes. Use poll to retrieve a receipt."""
        async with self.sessions() as session:
            row = (
                await session.execute(
                    select(
                        CameraAuthority.state,
                        CameraAuthority.owner,
                        CameraAuthority.owner_until > func.now(),
                    ).where(CameraAuthority.sn == sn)
                )
            ).one_or_none()
        if row is None:
            raise ValueError("camera_authority_not_provisioned")
        raw, owner, current = row
        state = project(raw)
        # A process pulse can describe idle enrollment, never restore a stream.
        if (
            state["enrolled"]
            and not current
            and (not owner or not await changes.alive(owner))
        ):
            state["enrolled"] = False
        return state

    async def poll(
        self, sn: str, key: str, *, ack: bool, renewing: bool = False
    ) -> dict | None:
        """Read authority and one receipt from the same MVCC snapshot."""
        kind = "commands" if ack else "results"
        query = (
            select(CameraAuthority.state, CameraHistory.payload)
            .outerjoin(
                CameraHistory,
                and_(
                    CameraHistory.sn == CameraAuthority.sn,
                    CameraHistory.kind == kind,
                    CameraHistory.key == key,
                ),
            )
            .where(CameraAuthority.sn == sn)
        )
        async with self.sessions() as session:
            row = (await session.execute(query)).one_or_none()
            if row is None:
                raise ValueError("camera_authority_not_provisioned")
            raw, payload = row
            state = project(raw, (kind, key, payload) if payload is not None else None)
            if raw["version"] == 3 and (key in state[HISTORY[kind]]) != (
                payload is not None
            ):
                raise ValueError("camera_history_missing")
            receipt = renewal(state, key) or state[kind].get(key)
            if ack:
                return state if receipt is None or receipt.get("ack") else None
            if (
                renewing
                and not receipt
                and not any(j["id"] == key for j in state["jobs"])
            ):
                # STOP or takeover consumed the job and retired the receipt.
                raise ValueError("camera_command_retired")
            return state if receipt is not None else None

    async def candidates(self) -> list[str]:
        async with self.sessions() as session:
            result = await session.scalars(
                select(CameraAuthority.sn)
                .where(
                    or_(
                        CameraAuthority.state["jobs"].astext.is_distinct_from("[]"),
                        CameraAuthority.state["outbox"].astext.is_distinct_from("[]"),
                        and_(
                            or_(
                                *(
                                    CameraAuthority.state[k].astext.is_not(None)
                                    for k in ("active", "ready", "pending")
                                )
                            ),
                            or_(
                                CameraAuthority.owner_until.is_(None),
                                CameraAuthority.owner_until
                                <= func.now() + timedelta(seconds=2),
                            ),
                        ),
                    )
                )
                .order_by(CameraAuthority.owner_until.asc().nullsfirst())
                .limit(256)
            )
            return list(result)
