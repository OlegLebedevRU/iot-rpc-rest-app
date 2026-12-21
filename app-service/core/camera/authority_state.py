"""Validated JSON authority upgrade; no defaults repair a lost fence/counter."""

from __future__ import annotations

import copy
import json
from datetime import datetime
from functools import lru_cache
from uuid import UUID

import orjson

from core.camera.contract import bounded_json, validate_definition
from core.camera.native_contract import (
    SELECTED,
    SELECTED3,
    SELECTED4,
    SELECTED5,
    modern_selection,
    observation_validator,
    validate3,
    validate11,
)
from core.camera.runtime_state import initial_state
from core.camera.runtime_wire import MAX_COUNTER, digest, validate, validator

OPTIONAL = {"epoch", "last_tick", "completed", "completed_hello"}


@lru_cache(maxsize=1024)
def _canonical_uuid4(value: str) -> bool:
    parsed = UUID(value)
    return parsed.version == 4 and str(parsed) == value


def uuid4(value) -> bool:
    try:
        return isinstance(value, str) and len(value) == 36 and _canonical_uuid4(value)
    except ValueError, TypeError, AttributeError:
        return False


def number(value, maximum=MAX_COUNTER) -> bool:
    return type(value) is int and 0 <= value <= maximum


@lru_cache(maxsize=256)
def checked_wire(raw: bytes) -> None:
    validate(json.loads(raw))


def wire(value) -> None:
    checked_wire(orjson.dumps(value, option=orjson.OPT_SORT_KEYS))


@lru_cache(maxsize=64)
def checked_configuration(raw: str) -> None:
    value = json.loads(raw)
    if set(value) not in (
        {"descriptor", "binding"},
        {"descriptor", "binding", "selection", "observation"},
    ):
        raise ValueError("configuration_keys")
    descriptor, binding = value["descriptor"], value["binding"]
    if value.get("selection") is not None:
        if value["selection"] not in (SELECTED, SELECTED3, SELECTED4, SELECTED5):
            raise ValueError("configuration_selection")
        modern = modern_selection(value["selection"])
        (validate3 if modern else validate11)(
            "descriptor" if modern else "camera_descriptor", descriptor
        )
        if modern and descriptor["source_type"] != "camera":
            raise ValueError("camera_source_type_required")
        observation = observation_validator(value["selection"])(
            "camera_observation", value["observation"]
        )
        if modern and descriptor["profile_id"] not in {
            q["profile_id"] for q in observation["capabilities"]["quality_options"]
        }:
            raise ValueError("configuration_quality_policy")
        if (
            descriptor["geometry_generation"] != observation["geometry_generation"]
            or descriptor["source_id"] != observation["source_id"]
            or descriptor["tracks"][0] != observation["actual_track"]
        ):
            raise ValueError("configuration_observation")
    else:
        validate_definition("hevc.schema.json", "camera_descriptor", descriptor)
    expected = {
        "source_id",
        "physical_camera_mac",
        "path_generation",
        "codec",
        "descriptor_sha256",
    }
    if set(binding) != expected:
        raise ValueError("configuration_binding_keys")
    schema = validator(False).schema
    if (
        not validator(False)
        .evolve(schema={"$defs": schema["$defs"], "$ref": "#/$defs/binding"})
        .is_valid({**binding, "boot_id": "00000000-0000-4000-8000-000000000001"})
    ):
        raise ValueError("configuration_binding")
    if (
        binding["source_id"] != descriptor["source_id"]
        or binding["codec"] != descriptor["tracks"][0]["codec"]
        or binding["descriptor_sha256"] != digest(descriptor)
        or not binding["path_generation"].endswith(
            "/" + str(descriptor["geometry_generation"])
        )
    ):
        raise ValueError("configuration_digest")


def load_state(value: dict, *, detached: bool = False, projected: bool = False) -> dict:
    """Upgrade only a complete v1 record. Preserve every authority value verbatim."""
    try:
        bounded_json(value, 8 * 1024 * 1024, 20)
        required = set(initial_state())
        if (
            not isinstance(value, dict)
            or not required <= value.keys()
            or set(value) - required - OPTIONAL
        ):
            raise ValueError("keys")
        if type(value["version"]) is not int or value["version"] not in (1, 2):
            raise ValueError("version")
        if (
            not number(value["generation"])
            or not number(value["counter"])
            or type(value["enrolled"]) is not bool
        ):
            raise ValueError("counter")
        if value["boot"] is not None and not uuid4(value["boot"]):
            raise ValueError("boot")
        retired = value["retired"]
        if (
            not isinstance(retired, list)
            or len(retired) > 65536
            or len(set(retired)) != len(retired)
            or any(not uuid4(v) for v in retired)
            or value["boot"] in retired
        ):
            raise ValueError("retired")
        for cache, order in (
            ("commands", "command_order"),
            ("results", "result_order"),
            ("hellos", "hello_order"),
        ):
            if (
                not isinstance(value[cache], dict)
                or not isinstance(value[order], list)
                or len(value[order]) > 64
                or len(value[order]) != len(set(value[order]))
                or any(not uuid4(k) for k in value[order])
                or not value[cache].keys() <= set(value[order])
                or (
                    (not projected or cache == "hellos")
                    and len(value[order]) != len(value[cache])
                )
            ):
                raise ValueError("cache")
        if not isinstance(value["jobs"], list) or len(value["jobs"]) > 64:
            raise ValueError("jobs")
        for job in value["jobs"]:
            if (
                set(job) != {"id", "action", "value", "until"}
                or not uuid4(job["id"])
                or not isinstance(job["value"], dict)
            ):
                raise ValueError("job")
            datetime.fromisoformat(job["until"])
        if value["configured"] is not None:
            checked_configuration(
                json.dumps(value["configured"], sort_keys=True, separators=(",", ":"))
            )
        if value["enrolled"] and (
            value["configured"] is None
            or value["boot"] is None
            or not uuid4(value.get("epoch"))
        ):
            raise ValueError("enrolled")
        if "epoch" in value and not uuid4(value["epoch"]):
            raise ValueError("epoch")
        if "last_tick" in value and not number(value["last_tick"], (1 << 64) - 1):
            raise ValueError("tick")
        for name in ("pending", "ready", "active", "completed"):
            item = value.get(name)
            if item is None:
                continue
            if not isinstance(item, dict) or not number(
                item["deadline"], (1 << 64) - 1
            ):
                raise ValueError("deadline")
            for key in {
                "pending": ("hello", "offer"),
                "ready": ("query",),
                "active": ("start",),
                "completed": ("proof", "commit"),
            }[name]:
                wire(item[key])
            if name == "active" and (
                not number(item["seq"])
                or item["seq"] < 1
                or not number(item.get("quality_generation", 0))
                or item["start"]["admission_seq"] > value["counter"]
            ):
                raise ValueError("active_counter")
            if name == "active" and "renewal" in item:
                receipt = item["renewal"]
                msg = receipt["message"]
                wire(msg)
                if (
                    msg["type"] != "lease_renew"
                    or msg["command_seq"] != item["seq"]
                    or msg["command_id"] in value["command_order"]
                    or any(
                        msg[k] != item["start"][k]
                        for k in (
                            "sn",
                            "issuer_epoch",
                            "binding",
                            "admission_seq",
                            "lease_id",
                            "stream_instance_id",
                        )
                    )
                    or (
                        "ack" in receipt
                        and (
                            receipt["ack"].get("result") != "renewed"
                            or any(
                                receipt["ack"].get(k) != msg[k]
                                for k in (
                                    "sn",
                                    "command_id",
                                    "lease_id",
                                    "stream_instance_id",
                                )
                            )
                        )
                    )
                ):
                    raise ValueError("renewal")
            if name in ("ready", "active"):
                command = item["query" if name == "ready" else "start"]
                if (
                    not value["enrolled"]
                    or value["configured"] is None
                    or command["issuer_epoch"] != value["epoch"]
                    or command["binding"]
                    != {**value["configured"]["binding"], "boot_id": value["boot"]}
                    or command["admission_seq"] > value["counter"]
                ):
                    raise ValueError("live_fence")
            if name == "ready" and any(
                type(item[k]) is not bool for k in ("accepted", "consumed")
            ):
                raise ValueError("readiness_flags")
            if name == "completed":
                proof, commit = item["proof"], item["commit"]
                if (
                    any(
                        commit[k] != v
                        for k, v in proof.items()
                        if k not in ("type", "admission_floor")
                    )
                    or commit["admission_floor"]
                    < max(proof["admission_floor"], proof["admission_high_water"])
                    or (
                        commit["boot_id"] == value["boot"]
                        and commit["admission_floor"] > value["counter"]
                    )
                ):
                    raise ValueError("completed_floor")
        for key, receipt in value["commands"].items():
            if receipt["message"].get("command_id") != key:
                raise ValueError("command_reference")
            wire(receipt["message"])
        if not isinstance(value["outbox"], list) or len(value["outbox"]) > 64:
            raise ValueError("outbox")
        for entry in value["outbox"]:
            if (
                set(entry) != {"message", "deadline", "held"}
                or not number(entry["deadline"], (1 << 64) - 1)
                or type(entry["held"]) is not bool
            ):
                raise ValueError("outbox_entry")
            wire(entry["message"])
        if (
            value["version"] == 1
            and value["configured"] is not None
            and value["configured"].get("selection") is not None
        ):
            raise ValueError("v1_selection")
        # A scalar JSONB read already owns its tree. Only copy shared input,
        # notably the original ORM value kept for change detection under lock.
        result = value if detached else copy.deepcopy(value)
        result["version"] = 2
        return result
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
        raise ValueError("camera_authority_corrupt") from exc
