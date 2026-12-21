from __future__ import annotations

import asyncio
import hmac
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from core.camera.contract import REVISION
from core.camera.control import (
    CameraStart,
    CameraStateView,
    CameraStateView11,
    CameraStateView12,
    CameraStateView13,
    CameraStateView14,
    CameraStop,
    camera_control,
)
from core.camera.native_contract import (
    ENROLLMENT02,
    ENROLLMENT03,
    ENROLLMENT04,
    ENROLLMENT05,
    MEDIA11,
    MEDIA12,
    MEDIA13,
    MEDIA14,
    selected_headers,
    selection_for_descriptor,
)
from core.camera.projection import (
    CameraCapabilityView,
    CameraCapabilityView11,
    CameraCapabilityView12,
    CameraCapabilityView13,
    CameraCapabilityView14,
    camera_capability,
)
from core.camera.quality_contract import QualityRequest as CameraQualityRequest
from core.config import settings
from core.crud.device_repo import DeviceRepo
from core.logging_config import setup_module_logger
from core.models import db_helper
from core.remote_input.leases import Lease, lease_registry
from core.remote_input.media_session import MediaSession
from core.remote_input.presence import presence_registry
from core.remote_input.publisher import send_ctl_command
from core.remote_input.runtime_quality import QualityRequest
from core.remote_input.schemas import (
    ALLOWED_VK_CODES,
    ClickRequest,
    ClickResult,
    DeleteByOwnerRequest,
    InventoryInfo,
    KeyRequest,
    KeyResult,
    LeaseRequest,
    LeaseResponse,
    MoveRequest,
    ScopeUpgradeRequest,
    ShortcutRequest,
    ShortcutResult,
    StatusResponse,
    StreamStartRequest,
    StreamStartResponse,
    StreamStopResponse,
    WsClickResult,
    WsError,
    WsHello,
    WsInboundAdapter,
    WsKeepalive,
    WsKeepaliveResult,
    WsKeyEvent,
    WsKeyResult,
    WsLeaseRevoked,
    WsLimits,
    WsMouseClick,
    WsMouseDrag,
    WsMouseWheel,
    WsPointerMove,
    WsPresence,
    WsRelease,
    WsShortcutAction,
    WsShortcutResult,
)
from core.remote_input.service import remote_input_service
from core.remote_input.video_api import (
    CameraLeaseView12,
    VideoCapabilityView,
    VideoControlRoute,
    VideoLeaseView,
    VideoStateView,
    require_media_version,
    selected_media_version,
)
from core.remote_input.video_control import video_control
from core.remote_input.video_models import Start as VideoStart
from core.remote_input.video_models import Stop as VideoStop
from fastapi import (
    APIRouter,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from api.internal_v1.internal_depends import (
    Internal_Auth_dep,
    Internal_Org_dep,
    Session_dep,
    is_request_superuser,
)

log = setup_module_logger(__name__, "remote_input.log")

router = APIRouter(
    prefix=settings.api.internal_v1.remote_input,
    tags=["Internal Remote Input"],
    include_in_schema=False,
    route_class=VideoControlRoute,
)


def extract_caller_role(request_or_ws: Request | WebSocket) -> str:
    role = (
        str(
            request_or_ws.headers.get("X-Role")
            or request_or_ws.headers.get("x-role")
            or request_or_ws.headers.get("jwt-role")
            or ""
        )
        .strip()
        .lower()
    )
    role_id = (
        str(
            request_or_ws.headers.get("X-Role-Id")
            or request_or_ws.headers.get("x-role-id")
            or ""
        )
        .strip()
        .lower()
    )

    if role in ("superuser", "1") or role_id in ("1", "superuser"):
        return "superuser"
    if role in ("admin", "2") or role_id == "2":
        return "admin"
    if role in ("user", "operator", "3") or role_id == "3":
        return "user"
    if role in ("viewer", "4") or role_id == "4":
        return "viewer"
    if role in ("l4desk_owner", "5") or role_id == "5":
        return "l4desk_owner"
    return role or "user"


def extract_caller_user_id(request_or_ws: Request | WebSocket) -> str:
    return str(
        request_or_ws.headers.get("X-User-Id")
        or request_or_ws.headers.get("x-user-id")
        or (
            request_or_ws.query_params.get("user_id")
            if hasattr(request_or_ws, "query_params")
            else None
        )
        or request_or_ws.headers.get("jwt-sub")
        or request_or_ws.headers.get("sub")
        or ""
    ).strip()


def extract_caller_session_id(
    request_or_ws: Request | WebSocket, required: bool = True
) -> str:
    session_id = (
        request_or_ws.headers.get("X-Session-Id")
        or request_or_ws.headers.get("x-session-id")
        or (
            request_or_ws.query_params.get("session_id")
            if hasattr(request_or_ws, "query_params")
            else None
        )
        or ""
    ).strip()
    if required and not session_id:
        raise HTTPException(
            status_code=400,
            detail="Missing required X-Session-Id header or session_id query param",
        )
    return session_id


def verify_ws_internal_auth(ws: WebSocket) -> bool:
    key = (
        ws.headers.get("X-Internal-Service-Key")
        or ws.headers.get("x-internal-service-key")
        or ws.query_params.get("internal_service_key")
        or ""
    )
    if not key:
        auth_header = ws.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            key = auth_header[7:].strip()
    expected = settings.auth.internal_service_key
    return not expected or key == expected


# РІвЂќР‚РІвЂќР‚ REST Endpoints РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚


VideoSnapshot = (
    CameraStateView14
    | CameraStateView13
    | CameraStateView12
    | CameraStateView11
    | CameraStateView
    | VideoStateView
)


class StatusWithVideo(StatusResponse):
    video_state: VideoSnapshot | None


@router.get(
    "/devices/{sn}/status",
    response_model=StatusWithVideo | StatusResponse,
)
async def get_device_status(
    sn: str,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    session: Session_dep,
    request: Request,
    include_video: bool = False,
    channel: Literal["camera", "desktop"] | None = None,
) -> StatusResponse:
    result = await remote_input_service.get_status(
        session, sn=sn, org_id=org_id, channel=channel
    )
    if not include_video or not result.lease.lease_id or result.lease.scope == "view":
        return result
    lease = await _state_owner(result.lease.lease_id, org_id, request)
    if lease.sn != sn:
        raise HTTPException(409, "lease_mismatch")
    video = await _optional_video_state(lease, request)
    return StatusWithVideo(**result.model_dump(), video_state=video)


@router.post(
    "/devices/{sn}/lease",
    response_model=LeaseResponse,
    status_code=status.HTTP_201_CREATED,
)
async def acquire_lease(
    sn: str,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    request: Request,
    session: Session_dep,
    body: LeaseRequest | None = None,
) -> LeaseResponse:
    session_id = extract_caller_session_id(request)
    caller_role = (
        body.owner_role if body and body.owner_role else None
    ) or extract_caller_role(request)
    caller_user_id = (
        (body.owner_user_id if body and body.owner_user_id else None)
        or extract_caller_user_id(request)
        or "unknown"
    )
    scope = body.scope if body else "input"
    ttl_sec = body.ttl_sec if body else None

    return await remote_input_service.acquire_lease(
        channel=body.channel if body else None,
        session=session,
        sn=sn,
        org_id=org_id,
        owner_user_id=caller_user_id,
        owner_role=caller_role,
        scope=scope,
        owner_session_id=session_id,
        ttl_sec=ttl_sec,
        is_superuser=is_request_superuser(request),
    )


@router.post(
    "/lease/{lease_id}/scope",
    response_model=LeaseResponse,
)
async def upgrade_lease_scope(
    lease_id: UUID,
    body: ScopeUpgradeRequest,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    request: Request,
) -> LeaseResponse:
    session_id = extract_caller_session_id(request)
    caller_user_id = extract_caller_user_id(request)
    caller_role = extract_caller_role(request)

    return await remote_input_service.upgrade_scope(
        lease_id=lease_id,
        org_id=org_id,
        new_scope=body.scope,
        caller_user_id=caller_user_id,
        caller_session_id=session_id,
        caller_role=caller_role,
        is_superuser=is_request_superuser(request),
    )


class LeaseWithVideo(LeaseResponse):
    video_lease: CameraLeaseView12 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    video_state: VideoSnapshot


@router.post(
    "/lease/{lease_id}/keepalive",
    response_model=LeaseWithVideo | LeaseResponse,
)
async def keepalive_lease(
    lease_id: UUID,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    request: Request,
    wait_ack: bool = False,
    include_video: bool = False,
    include_video_lease: bool = False,
) -> LeaseResponse | LeaseWithVideo:
    session_id = extract_caller_session_id(request)
    caller_user_id = extract_caller_user_id(request)

    snapshot: dict = {}
    result = await remote_input_service.keepalive(
        lease_id=lease_id,
        org_id=org_id,
        caller_user_id=caller_user_id,
        caller_session_id=session_id,
        is_superuser=is_request_superuser(request),
        wait_ack=wait_ack,
        snapshot=snapshot,
    )
    if not include_video or not result.stream_instance_id or result.scope == "view":
        return result
    combined = include_video_lease and request.headers.get("X-L4-Camera-Contract") in (
        MEDIA12,
        MEDIA13,
        MEDIA14,
    )
    if combined:
        require_camera_runtime_headers(request)
    lease = await _state_owner(lease_id, org_id, request, exact=combined)
    if str(lease.stream_instance_id) != str(result.stream_instance_id):
        raise HTTPException(409, "stream_mismatch")
    video = await _optional_video_state(lease, request, snapshot or None)
    if video is None:
        return result
    authority = None
    if combined and isinstance(video, CameraStateView12):
        try:
            authority = await _camera_lease(lease, initialize=False)
        except ValueError:
            # No authority here. The consumer rechecks via GET and compensates
            # with a scoped STOP when the fixed clock has been retired.
            authority = None
    return LeaseWithVideo(
        **result.model_dump(), video_state=video, video_lease=authority
    )


@router.delete(
    "/lease/{lease_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def release_lease(
    lease_id: UUID,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    request: Request,
) -> Response:
    session_id = extract_caller_session_id(request)
    caller_user_id = extract_caller_user_id(request)
    request_id = request.headers.get("x-request-id")

    await remote_input_service.release(
        lease_id=lease_id,
        org_id=org_id,
        caller_user_id=caller_user_id,
        caller_session_id=session_id,
        is_superuser=is_request_superuser(request),
        channel="http",
        request_id=request_id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "/leases/by-owner",
)
async def delete_leases_by_owner(
    body: DeleteByOwnerRequest,
    _: Internal_Auth_dep,
) -> dict[str, int]:
    return await remote_input_service.release_by_owner(
        user_id=body.user_id,
        session_id=body.session_id,
    )


@router.get(
    "/devices/{sn}/inventory",
    response_model=InventoryInfo,
)
async def get_device_inventory(
    sn: str,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    session: Session_dep,
    request: Request,
    refresh: int = 0,
) -> InventoryInfo:
    caller_user_id = extract_caller_user_id(request)
    session_id = extract_caller_session_id(request, required=False)

    return await remote_input_service.get_inventory(
        session=session,
        sn=sn,
        org_id=org_id,
        refresh=bool(refresh),
        caller_user_id=caller_user_id,
        caller_session_id=session_id,
        is_superuser=is_request_superuser(request),
    )


@router.post(
    "/lease/{lease_id}/stream/start",
    response_model=StreamStartResponse | VideoSnapshot,
)
async def post_stream_start(
    lease_id: UUID,
    body: StreamStartRequest | VideoStart | CameraStart,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    request: Request,
    quality_writer_key: Annotated[
        UUID | None, Header(alias="X-Video-Quality-Writer")
    ] = None,
) -> StreamStartResponse | VideoSnapshot:
    session_id = extract_caller_session_id(request)
    caller_user_id = extract_caller_user_id(request)

    if isinstance(body, CameraStart):
        require_record_camera_headers(request, body.root["descriptor"], initial=True)
        lease = await video_control.authorize(
            remote_input_service,
            lease_id,
            org_id,
            caller_user_id,
            session_id,
            require_active=body.root["contract_version"] != 3,
        )
        monotonic = require_camera_runtime_headers(request, optional=True)
        readiness_nonce = request.headers.get("X-L4-Camera-Readiness")
        if monotonic and not readiness_nonce:
            raise HTTPException(422, "camera_readiness_nonce_required")
        try:
            async with db_helper.session_factory() as camera_session:
                record = await camera_control.start(
                    remote_input_service,
                    camera_session,
                    lease,
                    body.root,
                    send_ctl_command,
                    monotonic=monotonic,
                    quality_writer_key=quality_writer_key,
                    readiness_nonce=readiness_nonce,
                    **(
                        {"selected": selected_headers(request.headers)}
                        if request.headers.get("X-L4-Camera-Contract")
                        in (MEDIA13, MEDIA14)
                        else {}
                    ),
                )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        except TimeoutError:
            raise HTTPException(504, "camera_runtime_timeout") from None
        return CameraStateView.from_record(record)
    if isinstance(body, VideoStart):
        if request.headers.get("X-L4-Camera-Contract") is not None:
            raise HTTPException(422, "camera_media_payload_required")
        require_media_version(request, body.descriptor.model_dump(mode="json"))
        if body.lease_id != str(lease_id):
            raise HTTPException(status_code=409, detail={"code": "lease_mismatch"})
        record = await video_control.start(
            remote_input_service,
            body,
            org_id,
            caller_user_id,
            session_id,
            send_ctl_command,
            is_request_superuser(request),
            quality_writer_key=quality_writer_key,
        )
        return VideoStateView.from_record(record)

    if selected_media_version(request) == 3:
        raise HTTPException(422, "media_contract_not_negotiated")
    return await remote_input_service.stream_start(
        lease_id=lease_id,
        org_id=org_id,
        mode=body.mode,
        source_id=body.source_id,
        profile=body.profile,
        caller_user_id=caller_user_id,
        caller_session_id=session_id,
        is_superuser=is_request_superuser(request),
    )


@router.get(
    "/devices/{sn}/video-capabilities",
    response_model=VideoCapabilityView
    | CameraCapabilityView
    | CameraCapabilityView11
    | CameraCapabilityView12
    | CameraCapabilityView13
    | CameraCapabilityView14,
)
async def get_video_capability(
    sn: str,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    session: Session_dep,
    request: Request,
    refresh: bool = False,
    source_id: str | None = Query(None, min_length=1, max_length=63),
    profile_id: Literal["low", "default"] | None = None,
) -> (
    VideoCapabilityView
    | CameraCapabilityView
    | CameraCapabilityView11
    | CameraCapabilityView12
    | CameraCapabilityView13
    | CameraCapabilityView14
):
    device_id = await DeviceRepo.get_device_id(session, sn=sn, org_id=org_id)
    if device_id is None:
        raise HTTPException(
            status_code=403, detail="device not available for organization"
        )
    revision = request.headers.get("X-L4-Camera-Contract")
    if revision is not None:
        if revision in (MEDIA11, MEDIA12, MEDIA13, MEDIA14):
            try:
                selected_headers(request.headers)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            return await _camera_view(session, device_id, sn, revision)
        if (
            revision != REVISION
            or request.headers.get("X-L4-Camera-Cadence") is not None
            or request.headers.get("X-L4-Camera-Enrollment") == ENROLLMENT02
        ):
            raise HTTPException(422, "unsupported_camera_contract")
        return await camera_capability(session, device_id, authorized_sn=sn)
    return VideoCapabilityView.model_validate(
        await video_control.capability(
            sn,
            presence_registry,
            send_ctl_command,
            refresh,
            source_id=source_id,
            profile_id=profile_id,
            contract_version=3 if selected_media_version(request) == 3 else 2,
        )
    )


@router.get("/devices/{sn}/video-quality")
async def get_video_quality(
    sn: str,
    stream_instance_id: UUID,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    session: Session_dep,
) -> dict[str, Any]:
    from core.remote_input.runtime_quality import runtime_quality

    if await DeviceRepo.get_device_id(session, sn=sn, org_id=org_id) is None:
        raise HTTPException(403, "device not available for organization")
    # Both producers share the same Redis document. Read one consistent snapshot.
    doc = await video_control.store.get(sn)
    stream = str(stream_instance_id)
    result = runtime_quality.snapshot(doc, stream)
    if not result.get("available"):
        from core.camera.quality import camera_quality

        return camera_quality.snapshot(doc, stream)
    return result


@router.post("/lease/{lease_id}/video-quality")
async def post_video_quality(
    lease_id: UUID,
    body: QualityRequest | CameraQualityRequest,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    request: Request,
) -> dict[str, Any]:
    from core.remote_input.runtime_quality import runtime_quality

    if isinstance(body, CameraQualityRequest):
        from core.camera.quality import camera_quality

        return await camera_quality.set(
            remote_input_service,
            lease_id,
            org_id,
            extract_caller_user_id(request),
            extract_caller_session_id(request),
            body,
        )
    return await runtime_quality.set(
        remote_input_service,
        lease_id,
        org_id,
        extract_caller_user_id(request),
        extract_caller_session_id(request),
        body,
        send_ctl_command,
    )


class CameraStartContext(CameraLeaseView12):
    media_channel: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    video_state: VideoSnapshot | None


@router.get(
    "/lease/{lease_id}/video-lease",
    response_model=CameraStartContext | CameraLeaseView12 | VideoLeaseView,
)
async def get_video_lease(
    lease_id: UUID,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    request: Request,
    include_video: bool = False,
) -> VideoLeaseView:
    # A publisher context is bound to the exact caller, including superusers.
    modern = request.headers.get("X-L4-Camera-Contract") in (MEDIA12, MEDIA13, MEDIA14)
    if modern:
        require_camera_runtime_headers(request)
    lease = await video_control.authorize(
        remote_input_service,
        lease_id,
        org_id,
        extract_caller_user_id(request),
        extract_caller_session_id(request),
        require_active=not modern,
    )
    if modern:
        if getattr(lease, "media_channel", "exclusive") == "desktop":
            raise HTTPException(409, "lease_mismatch")
        try:
            authority = await _camera_lease(lease, initialize=True)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        if include_video:
            return CameraStartContext(
                media_channel=(
                    "camera"
                    if getattr(lease, "media_channel", "exclusive") == "camera"
                    else None
                ),
                **authority.model_dump(),
                video_state=await _optional_video_state(lease, request),
            )
        return authority
    return VideoLeaseView(**_lease_fields(lease), active=lease.is_active())


async def _camera_lease(lease: Lease, *, initialize: bool) -> CameraLeaseView12:
    from core.camera.media_clock import camera_media_clock

    snapshot = await camera_media_clock.export(lease, initialize=initialize)
    return CameraLeaseView12(**_lease_fields(lease), active=True, **snapshot.public())


def _lease_fields(lease: Lease) -> dict:
    return {
        "sn": lease.sn,
        "lease_id": str(lease.lease_id),
        "scope": lease.scope,
        "owner_user_id": lease.owner_user_id,
        "owner_session_id": lease.owner_session_id,
        "expires_at": lease.expires_at,
    }


@router.get(
    "/lease/{lease_id}/video-state",
    response_model=VideoSnapshot,
)
async def get_video_state(
    lease_id: UUID,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    request: Request,
) -> VideoSnapshot:
    return await _read_video_state(
        await _state_owner(lease_id, org_id, request), request
    )


async def _state_owner(
    lease_id: UUID, org_id: int, request: Request, *, exact: bool = False
) -> Lease:
    return await video_control.authorize(
        remote_input_service,
        lease_id,
        org_id,
        extract_caller_user_id(request),
        extract_caller_session_id(request),
        not exact and is_request_superuser(request),
        require_active=False,
    )


async def _optional_video_state(lease: Lease, request: Request, snapshot=None):
    try:
        if snapshot is None:
            return await _read_video_state(lease, request)
        return await _read_video_state(lease, request, snapshot)
    except HTTPException as exc:
        if exc.status_code != 404 or exc.detail != "video_state_not_found":
            raise
        return None


async def _read_video_state(lease: Lease, request: Request, snapshot=None):
    session = MediaSession.select(
        snapshot if snapshot is not None else await video_control.store.get(lease.sn),
        lease,
    )
    if not session or (not session.camera and lease.stream_contract_version != 2):
        raise HTTPException(404, "video_state_not_found")
    _require_session_headers(request, session)
    return (CameraStateView if session.camera else VideoStateView).from_record(
        session.record
    )


def _require_session_headers(request: Request, session: MediaSession):
    descriptor = session.start["descriptor"]
    if session.camera:
        require_record_camera_headers(
            request, descriptor, selection=session.record.get("selection")
        )
    else:
        require_media_version(request, descriptor)


@router.post(
    "/lease/{lease_id}/video-stop",
    response_model=VideoSnapshot,
)
async def post_video_stop(
    lease_id: UUID,
    body: VideoStop | CameraStop,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    request: Request,
    response: Response,
) -> VideoSnapshot:
    camera = isinstance(body, CameraStop)
    if camera and request.headers.get("X-L4-Camera-Contract") not in (
        REVISION,
        MEDIA11,
        MEDIA12,
        MEDIA13,
        MEDIA14,
    ):
        raise HTTPException(422, "camera_contract_not_negotiated")
    if (
        body.root["lease_id"] if isinstance(body, CameraStop) else body.lease_id
    ) != str(lease_id):
        raise HTTPException(409, detail={"code": "lease_mismatch"})
    session = await video_control.stop(
        remote_input_service,
        body.root if isinstance(body, CameraStop) else body,
        org_id,
        extract_caller_user_id(request),
        extract_caller_session_id(request),
        send_ctl_command,
        is_request_superuser(request),
        validate=lambda target: _require_session_headers(request, target),
    )
    result = (CameraStateView if camera else VideoStateView).from_record(session.record)
    if session.confirmed_stop and result.state == "stopped":
        response.headers["X-L4-Stopped-Stream"] = session.stream_id
    return result


@router.post(
    "/lease/{lease_id}/stream/stop",
    response_model=StreamStopResponse,
)
async def post_stream_stop(
    lease_id: UUID,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    request: Request,
) -> StreamStopResponse:
    session_id = extract_caller_session_id(request)
    caller_user_id = extract_caller_user_id(request)

    return await remote_input_service.stream_stop(
        lease_id=lease_id,
        org_id=org_id,
        caller_user_id=caller_user_id,
        caller_session_id=session_id,
        is_superuser=is_request_superuser(request),
    )


@router.post(
    "/lease/{lease_id}/pointer-move",
    status_code=status.HTTP_202_ACCEPTED,
)
@router.post(
    "/lease/{lease_id}/pointer/move",
    status_code=status.HTTP_202_ACCEPTED,
)
async def post_pointer_move(
    lease_id: UUID,
    body: MoveRequest,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    request: Request,
) -> dict[str, bool]:
    session_id = extract_caller_session_id(request)
    caller_user_id = extract_caller_user_id(request)

    return await remote_input_service.pointer_move(
        lease_id=lease_id,
        org_id=org_id,
        x=body.x,
        y=body.y,
        desktop_id=body.desktop_id,
        stream_instance_id=body.stream_instance_id,
        caller_user_id=caller_user_id,
        caller_session_id=session_id,
        is_superuser=is_request_superuser(request),
    )


@router.post(
    "/lease/{lease_id}/mouse-click",
    response_model=ClickResult,
)
@router.post(
    "/lease/{lease_id}/mouse/click",
    response_model=ClickResult,
)
async def post_mouse_click(
    lease_id: UUID,
    body: ClickRequest,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    request: Request,
) -> ClickResult:
    session_id = extract_caller_session_id(request)
    caller_user_id = extract_caller_user_id(request)

    return await remote_input_service.mouse_click(
        lease_id=lease_id,
        org_id=org_id,
        x=body.x,
        y=body.y,
        button=body.button,
        client_ref=body.client_ref,
        desktop_id=body.desktop_id,
        source_id=body.source_id,
        stream_instance_id=body.stream_instance_id,
        caller_user_id=caller_user_id,
        caller_session_id=session_id,
        is_superuser=is_request_superuser(request),
    )


@router.post(
    "/lease/{lease_id}/shortcut",
    response_model=ShortcutResult,
)
@router.post(
    "/lease/{lease_id}/shortcut-action",
    response_model=ShortcutResult,
)
async def post_shortcut_action(
    lease_id: UUID,
    body: ShortcutRequest,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    request: Request,
) -> ShortcutResult:
    session_id = extract_caller_session_id(request)
    caller_user_id = extract_caller_user_id(request)

    return await remote_input_service.shortcut_action(
        lease_id=lease_id,
        org_id=org_id,
        action=body.action,
        client_ref=body.client_ref,
        desktop_id=body.desktop_id,
        source_id=body.source_id,
        stream_instance_id=body.stream_instance_id,
        caller_user_id=caller_user_id,
        caller_session_id=session_id,
        is_superuser=is_request_superuser(request),
    )


@router.post(
    "/lease/{lease_id}/key",
    response_model=KeyResult,
)
async def post_key_event(
    lease_id: UUID,
    body: KeyRequest,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    request: Request,
) -> KeyResult:
    session_id = extract_caller_session_id(request)
    caller_user_id = extract_caller_user_id(request)

    return await remote_input_service.key_event(
        lease_id=lease_id,
        org_id=org_id,
        kind=body.kind,
        vk=body.vk,
        text=body.text,
        client_ref=body.client_ref,
        desktop_id=body.desktop_id,
        source_id=body.source_id,
        stream_instance_id=body.stream_instance_id,
        caller_user_id=caller_user_id,
        caller_session_id=session_id,
        is_superuser=is_request_superuser(request),
    )


# РІвЂќР‚РІвЂќР‚ WebSocket Endpoint РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚РІвЂќР‚


@asynccontextmanager
async def _video_subscriptions(sn: str):
    async with AsyncExitStack() as cleanup:
        presence = await presence_registry.subscribe(sn)
        cleanup.push_async_callback(presence_registry.unsubscribe, sn, presence)
        stream = await presence_registry.subscribe_stream(sn)
        cleanup.push_async_callback(presence_registry.unsubscribe_stream, sn, stream)
        yield presence, stream


@router.websocket("/ws/watch/{sn}")
async def remote_input_watch_ws(websocket: WebSocket, sn: str) -> None:
    """Internal, read-only invalidation feed for one tenant-scoped device.

    This feed uses process-local subscriptions and therefore requires one app1 worker.
    The consumer must refresh the authoritative REST snapshot after every event and
    after reconnecting; event fields are only hints, never durable state.
    """
    # This endpoint is never exposed with the development auth bypass used by REST.
    expected_key = settings.auth.internal_service_key
    supplied_key = websocket.headers.get("X-Internal-Service-Key") or ""
    if not expected_key or not hmac.compare_digest(supplied_key, expected_key):
        await websocket.close(code=4403)
        return
    raw_org = websocket.headers.get("X-Org-Id")
    try:
        org_id = int(raw_org) if raw_org else None
    except ValueError:
        org_id = None
    if org_id is None or org_id <= 0:
        await websocket.close(code=4403)
        return

    async with _video_subscriptions(sn) as (presence_queue, stream_queue):
        await _watch(websocket, sn, org_id, presence_queue, stream_queue)


async def _watch(websocket, sn, org_id, presence_queue, stream_queue):
    try:
        try:
            async with db_helper.session_factory() as session:
                snapshot = await remote_input_service.get_status(
                    session, sn=sn, org_id=org_id
                )
        except HTTPException:
            await websocket.close(code=4403)
            return

        await websocket.accept()
        await asyncio.wait_for(
            websocket.send_json(
                {"type": "snapshot", "data": snapshot.model_dump(mode="json")}
            ),
            timeout=5,
        )
        # Heartbeat timestamps refresh liveness but do not change the browser's
        # authoritative status view. Keep every other field, including desktop
        # availability and stream identity, in the comparison.
        last_agent_state = snapshot.agent.model_dump(
            mode="json", exclude={"last_seen_at"}
        )
        while True:
            # The receive task exists solely to detect disconnects and reject writes.
            tasks = [
                asyncio.create_task(presence_queue.get()),
                asyncio.create_task(stream_queue.get()),
                asyncio.create_task(websocket.receive_text()),
            ]
            try:
                done, pending = await asyncio.wait(
                    tasks, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                for task in pending:
                    with suppress(asyncio.CancelledError):
                        await task
                if tasks[2] in done:
                    try:
                        tasks[2].result()
                    except WebSocketDisconnect:
                        return
                    # No command namespace is accepted on this channel.
                    await websocket.close(code=4403)
                    return
                if presence_queue.qsize() + stream_queue.qsize() > 100:
                    await websocket.close(code=1013)
                    return
                for task, kind in ((tasks[0], "presence"), (tasks[1], "stream")):
                    if task in done:
                        event = task.result()
                        if kind == "presence":
                            agent_state = event.model_dump(
                                mode="json", exclude={"last_seen_at"}
                            )
                            if agent_state == last_agent_state:
                                continue
                            last_agent_state = agent_state
                        await asyncio.wait_for(
                            websocket.send_json(
                                {
                                    "type": "invalidate",
                                    "kind": kind,
                                    "online": (
                                        event.online if kind == "presence" else None
                                    ),
                                    "state": event.state if kind == "stream" else None,
                                    "reason": (
                                        event.reason if kind == "stream" else None
                                    ),
                                    "stream_instance_id": (
                                        str(event.stream_instance_id)
                                        if kind == "stream" and event.stream_instance_id
                                        else None
                                    ),
                                    "timestamp": (
                                        event.timestamp if kind == "stream" else None
                                    )
                                    or datetime.now(UTC).isoformat(),
                                }
                            ),
                            timeout=5,
                        )
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                for task in tasks:
                    with suppress(asyncio.CancelledError, WebSocketDisconnect):
                        await task
    except WebSocketDisconnect, TimeoutError:
        pass


@router.websocket("/ws/lease/{lease_id}")
async def remote_input_ws(
    websocket: WebSocket,
    lease_id: UUID,
) -> None:
    # 1. Internal Auth Verification
    if not verify_ws_internal_auth(websocket):
        log.warning("Rejecting remote input WS: invalid internal service key")
        await websocket.close(code=4403)
        return

    # 2. Lease Lookup & Expiry Check
    lease = await lease_registry.get(lease_id)
    if lease is None or not lease.is_active():
        log.warning(
            "Rejecting remote input WS: lease %s not found or inactive", lease_id
        )
        await websocket.close(code=4404)
        return

    caller_role = extract_caller_role(websocket)
    caller_user_id = extract_caller_user_id(websocket)
    caller_session_id = extract_caller_session_id(websocket, required=False)
    is_su = is_request_superuser(websocket)

    # 3. Caller Role & Scope Verification
    if not is_su and caller_role in ("viewer", "4") and lease.scope != "view":
        log.warning(
            "Rejecting remote input WS: viewer role not allowed for scope %s",
            lease.scope,
        )
        await websocket.close(code=4403)
        return

    # 4. Tenant & User Verification
    raw_org = (
        websocket.headers.get("X-Org-Id")
        or websocket.headers.get("x-org-id")
        or websocket.query_params.get("org_id")
    )
    try:
        org_id = int(raw_org) if raw_org else None
    except ValueError:
        org_id = None

    if not is_su:
        if org_id is None or org_id != lease.org_id:
            log.warning(
                "Rejecting remote input WS: org_id mismatch header=%s lease=%s",
                org_id,
                lease.org_id,
            )
            await websocket.close(code=4403)
            return

        if caller_user_id and caller_user_id != lease.owner_user_id:
            log.warning(
                "Rejecting remote input WS: user mismatch caller=%s owner=%s",
                caller_user_id,
                lease.owner_user_id,
            )
            await websocket.close(code=4403)
            return

        if caller_session_id and caller_session_id != lease.owner_session_id:
            log.warning(
                "Rejecting remote input WS: session mismatch caller=%s owner=%s",
                caller_session_id,
                lease.owner_session_id,
            )
            await websocket.close(code=4403)
            return

    # 5. Single WS connection per active lease
    connected = await lease_registry.mark_ws_connected(lease_id)
    if not connected:
        log.warning(
            "Rejecting remote input WS: lease %s already has active WS connection",
            lease_id,
        )
        await websocket.close(code=4409)
        return

    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(lease_registry.mark_ws_disconnected, lease_id)
        revoked = await lease_registry.subscribe_revocation(lease_id)
        if revoked is None:
            await websocket.close(code=4404)
            return
        cleanup.push_async_callback(
            lease_registry.unsubscribe_revocation, lease_id, revoked
        )
        presence, stream = await cleanup.enter_async_context(
            _video_subscriptions(lease.sn)
        )
        await websocket.accept()
        try:
            await _serve_input(websocket, lease, revoked, presence, stream)
        finally:
            with suppress(WebSocketDisconnect, RuntimeError, OSError):
                await websocket.close()


def _ws_code(exc: HTTPException) -> str:
    if exc.status_code == 429:
        return "rate_limited"
    return exc.detail if isinstance(exc.detail, str) else "error"


async def _serve_input(
    websocket, lease, revocation_queue, presence_queue, stream_queue
) -> None:
    lease_id = lease.lease_id
    outgoing_queue: asyncio.Queue[dict | None] = asyncio.Queue(maxsize=100)
    move_queue: asyncio.Queue[WsPointerMove] = asyncio.Queue(maxsize=1)

    async def sender_worker() -> None:
        while True:
            item = await outgoing_queue.get()
            try:
                if item is None:
                    break
                async with asyncio.timeout(5):
                    await websocket.send_json(item)
            except TimeoutError, WebSocketDisconnect, RuntimeError, OSError:
                log.debug("Remote input sender disconnected")
                break
            finally:
                outgoing_queue.task_done()
        outgoing_queue.shutdown(immediate=True)
        with suppress(WebSocketDisconnect, RuntimeError, OSError):
            await websocket.close()

    async def pointer_move_worker() -> None:
        while True:
            msg = await move_queue.get()
            try:
                await remote_input_service.pointer_move(
                    lease_id=lease_id,
                    org_id=lease.org_id,
                    x=msg.x,
                    y=msg.y,
                    desktop_id=msg.desktop_id,
                    source_id=msg.source_id,
                    stream_instance_id=msg.stream_instance_id,
                    caller_user_id=lease.owner_user_id,
                    caller_session_id=lease.owner_session_id,
                    is_superuser=True,
                    skip_rate_limit=False,
                )
            except HTTPException as exc:
                code_str = _ws_code(exc)
                await outgoing_queue.put(
                    WsError(
                        code=code_str,
                        message=str(exc.detail),
                    ).model_dump(mode="json")
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("Pointer move worker error: %s", type(exc).__name__)
            finally:
                move_queue.task_done()

    async def presence_worker() -> None:
        while True:
            view = await presence_queue.get()
            try:
                ws_presence = WsPresence(
                    online=view.online,
                    desktop_available=view.desktop_available,
                    session_id=view.session_id,
                    screen=view.screen,
                    inventory=view.inventory,
                    stream=view.stream,
                    last_seen_at=view.last_seen_at,
                    stale=view.stale,
                )
                await outgoing_queue.put(ws_presence.model_dump(mode="json"))
            finally:
                presence_queue.task_done()

    async def stream_worker() -> None:
        while True:
            st_evt = await stream_queue.get()
            try:
                await outgoing_queue.put(st_evt.model_dump(mode="json"))
            finally:
                stream_queue.task_done()

    async def revocation_worker() -> None:
        reason = await revocation_queue.get()
        try:
            await outgoing_queue.put(
                WsLeaseRevoked(reason=reason).model_dump(mode="json")
            )
            await outgoing_queue.put(None)
        finally:
            revocation_queue.task_done()

    # Send WsHello initial message
    hello = WsHello(
        lease_id=lease.lease_id,
        sn=lease.sn,
        expires_at=lease.expires_at,
        keepalive_sec=settings.remote_input.lease_keepalive_sec,
        limits=WsLimits(
            move_per_sec=settings.remote_input.move_rate_per_sec,
            click_per_sec=settings.remote_input.click_rate_per_sec,
        ),
    )
    await outgoing_queue.put(hello.model_dump(mode="json"))

    initial_presence = await presence_registry.get(lease.sn)
    pres_msg = WsPresence(
        online=initial_presence.online,
        desktop_available=initial_presence.desktop_available,
        session_id=initial_presence.session_id,
        screen=initial_presence.screen,
        inventory=initial_presence.inventory,
        stream=initial_presence.stream,
        last_seen_at=initial_presence.last_seen_at,
        stale=initial_presence.stale,
    )
    await outgoing_queue.put(pres_msg.model_dump(mode="json"))

    tasks = [
        asyncio.create_task(fn())
        for fn in (
            sender_worker,
            pointer_move_worker,
            presence_worker,
            stream_worker,
            revocation_worker,
        )
    ]
    try:
        while True:
            raw_text = await websocket.receive_text()
            if len(raw_text) > settings.remote_input.max_command_payload_bytes:
                await outgoing_queue.put(
                    WsError(
                        code="payload_too_large",
                        message="Payload exceeds maximum allowed size",
                    ).model_dump(mode="json")
                )
                continue

            try:
                msg = WsInboundAdapter.validate_json(raw_text)
            except ValidationError as exc:
                await outgoing_queue.put(
                    WsError(
                        code="invalid_message",
                        message=f"Validation failed: {exc}",
                    ).model_dump(mode="json")
                )
                continue

            # Scope view check: view is read-only
            if lease.scope == "view":
                if isinstance(msg, WsKeepalive):
                    resp = await remote_input_service.keepalive(
                        lease_id=lease_id,
                        org_id=lease.org_id,
                        caller_user_id=lease.owner_user_id,
                        caller_session_id=lease.owner_session_id,
                        is_superuser=True,
                    )
                    await outgoing_queue.put(
                        WsKeepaliveResult(
                            lease_id=resp.lease_id,
                            expires_at=resp.expires_at,
                            renew_status=resp.renew_status,
                            terminal_healthy=resp.terminal_healthy,
                            applied_deadline_ms=resp.applied_deadline_ms,
                        ).model_dump(mode="json")
                    )
                elif isinstance(msg, WsRelease):
                    await remote_input_service.release(
                        lease_id=lease_id,
                        org_id=lease.org_id,
                        caller_user_id=lease.owner_user_id,
                        caller_session_id=lease.owner_session_id,
                        is_superuser=True,
                        channel="ws",
                    )
                    break
                else:
                    await outgoing_queue.put(
                        WsError(
                            code="scope_not_allowed",
                            message="Input commands not allowed in view scope",
                        ).model_dump(mode="json")
                    )
                continue

            if isinstance(msg, WsPointerMove):
                if lease.scope != "input":
                    await outgoing_queue.put(
                        WsError(
                            code="scope_not_allowed",
                            message="Pointer move not allowed for non-input scope",
                        ).model_dump(mode="json")
                    )
                    continue

                if lease.stream_mode is None and lease.scope in ("stream", "input"):
                    lease.stream_mode = "desktop"

                if lease.stream_mode != "desktop":
                    await outgoing_queue.put(
                        WsError(
                            code="mode_conflict",
                            message="Pointer move only allowed in desktop mode",
                        ).model_dump(mode="json")
                    )
                    continue

                if move_queue.full():
                    try:
                        move_queue.get_nowait()
                        move_queue.task_done()
                    except asyncio.QueueEmpty:
                        pass
                await move_queue.put(msg)

            elif isinstance(msg, WsMouseClick):
                if lease.scope != "input":
                    await outgoing_queue.put(
                        WsError(
                            code="scope_not_allowed",
                            message="Mouse click not allowed for non-input scope",
                            client_ref=msg.client_ref,
                        ).model_dump(mode="json")
                    )
                    continue

                if lease.stream_mode is None and lease.scope in ("stream", "input"):
                    lease.stream_mode = "desktop"

                if lease.stream_mode != "desktop":
                    await outgoing_queue.put(
                        WsError(
                            code="mode_conflict",
                            message="Mouse click only allowed in desktop mode",
                            client_ref=msg.client_ref,
                        ).model_dump(mode="json")
                    )
                    continue

                try:
                    click_res = await remote_input_service.mouse_click(
                        lease_id=lease_id,
                        org_id=lease.org_id,
                        x=msg.x,
                        y=msg.y,
                        button=msg.button,
                        client_ref=msg.client_ref,
                        desktop_id=msg.desktop_id,
                        source_id=msg.source_id,
                        stream_instance_id=msg.stream_instance_id,
                        caller_user_id=lease.owner_user_id,
                        caller_session_id=lease.owner_session_id,
                        is_superuser=True,
                        skip_rate_limit=False,
                    )
                    ws_res = WsClickResult(
                        command_id=click_res.command_id,
                        client_ref=click_res.client_ref,
                        result=click_res.result,
                        code=click_res.code,
                        message=click_res.message,
                        latency_ms=click_res.latency_ms,
                    )
                    await outgoing_queue.put(ws_res.model_dump(mode="json"))
                except HTTPException as exc:
                    code_str = _ws_code(exc)
                    await outgoing_queue.put(
                        WsError(
                            code=code_str,
                            message=str(exc.detail),
                            client_ref=msg.client_ref,
                        ).model_dump(mode="json")
                    )

            elif isinstance(msg, (WsMouseDrag, WsMouseWheel)):
                if lease.scope != "input":
                    await outgoing_queue.put(
                        WsError(
                            code="scope_not_allowed", message="Input lease required"
                        ).model_dump(mode="json")
                    )
                    continue
                if lease.stream_mode is None:
                    lease.stream_mode = "desktop"
                if lease.stream_mode != "desktop":
                    await outgoing_queue.put(
                        WsError(
                            code="mode_conflict", message="Desktop stream required"
                        ).model_dump(mode="json")
                    )
                    continue
                try:
                    await remote_input_service.mouse_action(
                        lease_id=lease_id,
                        org_id=lease.org_id,
                        action=msg.type,
                        x=msg.x,
                        y=msg.y,
                        to_x=msg.to_x if isinstance(msg, WsMouseDrag) else None,
                        to_y=msg.to_y if isinstance(msg, WsMouseDrag) else None,
                        delta=msg.delta if isinstance(msg, WsMouseWheel) else None,
                        desktop_id=msg.desktop_id,
                        source_id=msg.source_id,
                        stream_instance_id=msg.stream_instance_id,
                        caller_user_id=lease.owner_user_id,
                        caller_session_id=lease.owner_session_id,
                        is_superuser=True,
                    )
                except HTTPException as exc:
                    await outgoing_queue.put(
                        WsError(
                            code=(
                                "rate_limited"
                                if exc.status_code == 429
                                else str(exc.detail)
                            ),
                            message=str(exc.detail),
                        ).model_dump(mode="json")
                    )

            elif isinstance(msg, WsShortcutAction):
                if lease.scope != "input":
                    await outgoing_queue.put(
                        WsError(
                            code="scope_not_allowed",
                            message="Shortcut action not allowed for non-input scope",
                            client_ref=msg.client_ref,
                        ).model_dump(mode="json")
                    )
                    continue

                if lease.stream_mode is None and lease.scope in ("stream", "input"):
                    lease.stream_mode = "desktop"

                if lease.stream_mode != "desktop":
                    await outgoing_queue.put(
                        WsError(
                            code="mode_conflict",
                            message="Shortcut action only allowed in desktop mode",
                            client_ref=msg.client_ref,
                        ).model_dump(mode="json")
                    )
                    continue

                try:
                    sc_res = await remote_input_service.shortcut_action(
                        lease_id=lease_id,
                        org_id=lease.org_id,
                        action=msg.action,
                        client_ref=msg.client_ref,
                        desktop_id=msg.desktop_id,
                        source_id=msg.source_id,
                        stream_instance_id=msg.stream_instance_id,
                        caller_user_id=lease.owner_user_id,
                        caller_session_id=lease.owner_session_id,
                        is_superuser=True,
                        skip_rate_limit=False,
                    )
                    ws_sc_res = WsShortcutResult(
                        command_id=sc_res.command_id,
                        client_ref=sc_res.client_ref,
                        result=sc_res.result,
                        code=sc_res.code,
                        message=sc_res.message,
                        latency_ms=sc_res.latency_ms,
                    )
                    await outgoing_queue.put(ws_sc_res.model_dump(mode="json"))
                except HTTPException as exc:
                    code_str = _ws_code(exc)
                    await outgoing_queue.put(
                        WsError(
                            code=code_str,
                            message=str(exc.detail),
                            client_ref=msg.client_ref,
                        ).model_dump(mode="json")
                    )

            elif isinstance(msg, WsKeyEvent):
                if lease.scope != "input":
                    await outgoing_queue.put(
                        WsError(
                            code="scope_not_allowed",
                            message="Key event not allowed for non-input scope",
                            client_ref=msg.client_ref,
                        ).model_dump(mode="json")
                    )
                    continue

                if lease.stream_mode is None and lease.scope in ("stream", "input"):
                    lease.stream_mode = "desktop"

                if lease.stream_mode != "desktop":
                    await outgoing_queue.put(
                        WsError(
                            code="mode_conflict",
                            message="Key event only allowed in desktop mode",
                            client_ref=msg.client_ref,
                        ).model_dump(mode="json")
                    )
                    continue

                if msg.vk not in ALLOWED_VK_CODES:
                    await outgoing_queue.put(
                        WsError(
                            code="vk_not_allowed",
                            message=f"Virtual key code {msg.vk} is not in whitelist",
                            client_ref=msg.client_ref,
                        ).model_dump(mode="json")
                    )
                    continue

                try:
                    key_res = await remote_input_service.key_event(
                        lease_id=lease_id,
                        org_id=lease.org_id,
                        kind=msg.kind,
                        vk=msg.vk,
                        text=msg.text,
                        client_ref=msg.client_ref,
                        desktop_id=msg.desktop_id,
                        source_id=msg.source_id,
                        stream_instance_id=msg.stream_instance_id,
                        caller_user_id=lease.owner_user_id,
                        caller_session_id=lease.owner_session_id,
                        is_superuser=True,
                        skip_rate_limit=False,
                    )
                    ws_k_res = WsKeyResult(
                        command_id=key_res.command_id,
                        client_ref=key_res.client_ref,
                        result=key_res.result,
                        code=key_res.code,
                        message=key_res.message,
                        latency_ms=key_res.latency_ms,
                    )
                    await outgoing_queue.put(ws_k_res.model_dump(mode="json"))
                except HTTPException as exc:
                    code_str = _ws_code(exc)
                    await outgoing_queue.put(
                        WsError(
                            code=code_str,
                            message=str(exc.detail),
                            client_ref=msg.client_ref,
                        ).model_dump(mode="json")
                    )

            elif isinstance(msg, WsKeepalive):
                resp = await remote_input_service.keepalive(
                    lease_id=lease_id,
                    org_id=lease.org_id,
                    caller_user_id=lease.owner_user_id,
                    caller_session_id=lease.owner_session_id,
                    is_superuser=True,
                )
                await outgoing_queue.put(
                    WsKeepaliveResult(
                        lease_id=resp.lease_id,
                        expires_at=resp.expires_at,
                        renew_status=resp.renew_status,
                        terminal_healthy=resp.terminal_healthy,
                        applied_deadline_ms=resp.applied_deadline_ms,
                    ).model_dump(mode="json")
                )

            elif isinstance(msg, WsRelease):
                await remote_input_service.release(
                    lease_id=lease_id,
                    org_id=lease.org_id,
                    caller_user_id=lease.owner_user_id,
                    caller_session_id=lease.owner_session_id,
                    is_superuser=True,
                    channel="ws",
                )
                break

    except WebSocketDisconnect, asyncio.QueueShutDown:
        log.info("Remote input WS disconnected: lease_id=%s", lease_id)
    except Exception as exc:  # noqa: BLE001 - close the session on any handler failure
        log.warning(
            "Remote input WS error for lease_id=%s: %s", lease_id, type(exc).__name__
        )
    finally:
        for task in tasks[1:]:
            task.cancel()
        try:
            async with asyncio.timeout(0.25):
                await outgoing_queue.join()
        except TimeoutError:
            log.debug("Outgoing WebSocket drain timed out")
        finally:
            tasks[0].cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


# Camera monotonic admission is negotiated independently of camera media1.0.0.
def require_camera_runtime_headers(request: Request, optional: bool = False) -> bool:
    from core.camera.runtime_wire import ADMISSION, ENROLLMENT

    admission = request.headers.get("X-L4-Camera-Admission")
    enrollment = request.headers.get("X-L4-Camera-Enrollment")
    if (
        optional
        and admission is None
        and enrollment is None
        and request.headers.get("X-L4-Camera-Contract")
        not in (MEDIA11, MEDIA12, MEDIA13, MEDIA14)
        and request.headers.get("X-L4-Camera-Cadence") is None
    ):
        return False
    modern = (
        request.headers.get("X-L4-Camera-Contract")
        in (MEDIA11, MEDIA12, MEDIA13, MEDIA14)
        or request.headers.get("X-L4-Camera-Cadence") is not None
        or enrollment in (ENROLLMENT02, ENROLLMENT03, ENROLLMENT04, ENROLLMENT05)
    )
    if modern:
        try:
            selected_headers(request.headers)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    elif admission != ADMISSION or enrollment != ENROLLMENT:
        raise HTTPException(422, "unsupported_camera_runtime_revision")
    if not settings.camera.monotonic_runtime_enabled:
        raise HTTPException(409, "camera_monotonic_runtime_disabled")
    if modern and not settings.camera.native_auto_enabled:
        raise HTTPException(409, "camera_native_auto_disabled")
    return True


class CameraRuntimePrepare(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    descriptor: dict[str, Any]
    physical_camera_mac: str = Field(pattern=r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")


async def _camera_view(session, device_id, sn, revision):
    if revision not in (MEDIA11, MEDIA12, MEDIA13, MEDIA14):
        return await camera_capability(session, device_id, authorized_sn=sn)
    return await camera_capability(
        session,
        device_id,
        authorized_sn=sn,
        native=True,
        media_version=2 if revision == MEDIA11 else 3,
        **({"camera_revision": revision} if revision in (MEDIA13, MEDIA14) else {}),
    )


async def runtime_camera_view(sn, org_id, session, request: Request):
    device_id = await DeviceRepo.get_device_id(session, sn=sn, org_id=org_id)
    if device_id is None:
        raise HTTPException(403, "device not available for organization")
    view = await _camera_view(
        session, device_id, sn, request.headers.get("X-L4-Camera-Contract")
    )
    if not view.main_app_online or not view.fresh or not view.camera:
        raise HTTPException(409, "camera_main_app_or_gauge_not_fresh")
    return view


def _configuration(view, request, descriptor, mac) -> dict:
    from core.camera.runtime_admission import configuration

    options = {}
    if request.headers.get("X-L4-Camera-Contract") in (
        MEDIA11,
        MEDIA12,
        MEDIA13,
        MEDIA14,
    ):
        options = {
            "observation": view.camera_observation,
            "selection": selected_headers(request.headers),
        }
    return configuration(view.camera, descriptor, mac, **options)


async def _wait_enrolled(runtime, sn, boot, configured):
    """Hints wake reads, only the matching committed proof completes prepare."""
    from core.camera import changes

    deadline = asyncio.get_running_loop().time() + 2.5
    while True:
        event = changes.subscribe(sn)
        state = await runtime.store.get(sn)
        if state["configured"] != configured:
            raise ValueError("camera_preparation_replaced")
        if state["enrolled"]:
            if state["boot"] != boot:
                raise ValueError("camera_boot_changed")
            return
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise HTTPException(504, "camera_enrollment_timeout")
        # A lost hint costs one final authoritative read. No periodic DB polling.
        with suppress(TimeoutError):
            await asyncio.wait_for(event.wait(), remaining)


@router.post("/devices/{sn}/camera/admission/prepare")
async def prepare_camera_admission(
    sn: str,
    body: CameraRuntimePrepare,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    session: Session_dep,
    request: Request,
) -> dict:
    require_camera_runtime_headers(request)
    from core.camera.runtime import camera_runtime

    view = await runtime_camera_view(sn, org_id, session, request)
    try:
        configured = _configuration(
            view, request, body.descriptor, body.physical_camera_mac
        )
        boot = (view.camera or {}).get("enrollment_wake_v1")
        if boot is not None and request.headers.get("X-L4-Camera-Contract") == MEDIA14:
            from core.camera.authority_state import uuid4

            if not uuid4(boot):
                raise ValueError("camera_wake_boot_invalid")
            # This dependency only reads the gauge. Release its connection before MQTT.
            await session.close()
            result = await camera_runtime.submit(
                sn,
                "configure_wake",
                {"sn": sn, "boot_id": boot, "configuration": configured},
            )
            await _wait_enrolled(camera_runtime, sn, boot, configured)
        else:
            result = await camera_runtime.submit(sn, "configure", configured)
        if not isinstance(result, dict):
            raise HTTPException(409, "camera_configuration_invalid")
        return result
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/devices/{sn}/camera/admission/readiness")
async def fresh_camera_readiness(
    sn: str,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    session: Session_dep,
    request: Request,
) -> dict:
    require_camera_runtime_headers(request)
    from core.camera import changes
    from core.camera.runtime import camera_runtime

    view = await runtime_camera_view(sn, org_id, session, request)
    try:
        configured = (await camera_runtime.store.get(sn))["configured"]
        if (
            not configured
            or _configuration(
                view,
                request,
                configured["descriptor"],
                configured["binding"]["physical_camera_mac"],
            )
            != configured
        ):
            raise ValueError("camera_binding_not_prepared")
        # The HTTP query budget starts before queue/owner processing. Owner
        # pending-readiness has its own exclusive5s tick; never compare clocks
        # from different workers or restart the caller budget after submit.
        deadline = camera_runtime.monotonic() + 5000
        query = await camera_runtime.submit(sn, "readiness", {"sn": sn}, timeout=5)
        if not isinstance(query, dict):
            raise HTTPException(409, "camera_readiness_retired")
        while camera_runtime.monotonic() < deadline:
            event = changes.subscribe(sn)
            state = await camera_runtime.store.get(sn)
            if camera_runtime.monotonic() >= deadline:
                break
            ready = state["ready"]
            if not ready or ready["query"] != query:
                raise ValueError("camera_readiness_retired")
            if ready["accepted"] and not ready["consumed"]:
                return query
            await changes.wait(event, deadline - camera_runtime.monotonic())
        raise HTTPException(504, "camera_readiness_timeout")
    except TimeoutError:
        raise HTTPException(504, "camera_readiness_timeout") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@router.get("/devices/{sn}/camera/admission")
async def camera_admission_status(
    sn: str,
    org_id: Internal_Org_dep,
    _: Internal_Auth_dep,
    session: Session_dep,
    request: Request,
    include_camera: bool = False,
) -> dict:
    require_camera_runtime_headers(request)
    view = await runtime_camera_view(sn, org_id, session, request)
    from core.camera.runtime import camera_runtime

    try:
        state = await camera_runtime.store.get(sn)
        configured = state["configured"]
        selected = (
            selected_headers(request.headers)
            if request.headers.get("X-L4-Camera-Contract")
            in (MEDIA11, MEDIA12, MEDIA13, MEDIA14)
            else None
        )
        if configured and configured.get("selection") != selected:
            raise ValueError("camera_runtime_selection_mismatch")
        result = {
            key: state.get(key)
            for key in ("generation", "epoch", "boot", "counter", "enrolled")
        }
        if include_camera:
            result["camera_view"] = view.model_dump(mode="json")
        return result
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


def require_record_camera_headers(
    request: Request, descriptor: dict, *, selection=None, initial=False
) -> None:
    selected = (
        selection if selection is not None else selection_for_descriptor(descriptor)
    )
    if initial and descriptor.get("contract_version") == 3:
        try:
            selected = selected_headers(request.headers)
            if selected.get("media_contract_revision") != "l4-media/3.0.0":
                raise ValueError("camera_media_selection_mismatch")
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    if selected:
        try:
            if selected_headers(request.headers) != selected:
                raise ValueError("camera_media_selection_mismatch")
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    elif (
        request.headers.get("X-L4-Camera-Contract") != REVISION
        or request.headers.get("X-L4-Media-Contract") is not None
    ):
        raise HTTPException(422, "camera_contract_not_negotiated")
