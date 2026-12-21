"""Bounded pending work; coalesce matching hellos or adjacent live renewals."""

from datetime import datetime
from uuid import uuid4


def remember(state: dict, kind: str, key: str) -> None:
    """Evict the payload if loaded. The store trims durable rows at commit."""
    order = state[kind + "_order"]
    order.append(key)
    if len(order) > 64:
        state[kind + "s"].pop(order.pop(0), None)


def enqueue(state, action, value, now, until):
    jobs = state["jobs"]
    retained = []
    hello = action == "incoming" and value.get("type") == "camera_enrollment_hello"
    comparable = {
        k: v
        for k, v in value.items()
        if hello and k not in ("enrollment_id", "admission_high_water")
    }
    duplicate = None
    for job in jobs:
        error = None
        old = job["value"]
        if datetime.fromisoformat(job["until"]) <= now:
            error = "camera_job_expired"
        elif (
            hello
            and job["action"] == "incoming"
            and comparable
            == {
                k: v
                for k, v in old.items()
                if k not in ("enrollment_id", "admission_high_water")
            }
        ):
            if value["admission_high_water"] < old["admission_high_water"]:
                raise ValueError("camera_hello_high_water_regressed")
            if value == old:
                duplicate = job["id"]
            else:
                error = "camera_job_superseded"
        if error:
            state["results"][job["id"]] = {"error": error}
            remember(state, "result", job["id"])
        else:
            retained.append(job)
    state["jobs"] = retained
    # Only the trailing identical request can share a result. Never cross a
    # STOP, ownership/stream change, or a request that has already expired.
    if (
        action == "renew_live"
        and value.get("contract_version") == 3
        and retained
        and retained[-1]["action"] == action
        and retained[-1]["value"] == value
    ):
        return retained[-1]["id"]
    if duplicate:
        return duplicate
    if len(retained) >= 64:
        raise ValueError("camera_inbox_busy")
    job_id = str(uuid4())
    retained.append(
        {"id": job_id, "action": action, "value": value, "until": until.isoformat()}
    )
    return job_id
