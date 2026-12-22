import json
from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from fastapi_pagination import Page
from pydantic import UUID4
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.crud.dev_tasks_repo import TasksRepository
from core.crud.device_repo import DeviceRepo
from core.diagnostics.commands import DIAGNOSTICS_MAX_METHOD_CODE
from core.diagnostics.sessions import can_dispatch
from core.logging_config import log_rpc_debug, setup_module_logger
from core.models.common import TaskStatus
from core.rpc_redaction import redact_rpc
from core.schemas.device_tasks import (
    ResultArray,
    TaskCreate,
    TaskHeader,
    TaskListOut,
    TaskResponse,
    TaskResponseDeleted,
    TaskResponsePayload,
    TaskResponseResult,
)
from core.services.device_task_processing import send_cmt, send_rsp, send_tsk

log = setup_module_logger(__name__, "srv_dev_tasks.log")


async def _console_allowed(sn: str, task: TaskResponsePayload) -> bool:
    # Old clients retry REQ and also poll. Only a live browser command can
    # supply an interactive payload. STOP and CANCEL must survive teardown.
    if task.header.method_code not in (
        7000,
        7001,
    ) or not task.header.ext_task_id.startswith("diag:"):
        return True
    items = (task.payload or {}).get("dt")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return False
    item = items[0]
    if task.header.method_code == 7000 and item.get("action") == "stop":
        return True
    sid = item.get("session_id")
    return isinstance(sid, str) and await can_dispatch(sn, sid)


class DeviceTasksService:
    def __init__(self, session, org_id):
        self.session: AsyncSession = session
        self.org_id = org_id

    @staticmethod
    def _is_zero_corr_id(corr_id: UUID4 | UUID | None) -> bool:
        return corr_id is None or corr_id == settings.task_proc_cfg.zero_corr_id

    async def create_console(self, sn: str, task: TaskCreate, ttl_sec: int) -> None:
        # Never borrow a DB connection while waiting on MQTT or the browser.
        deadline = datetime.now(UTC).timestamp() + ttl_sec
        async with self.session.begin():
            created = (
                await self.session.execute(
                    TasksRepository.console_insert(task, sn, self.org_id, ttl_sec)
                )
            ).one_or_none()
            if created is None:
                raise ValueError("console_device_unavailable")
        await self._notify_created(sn, task, created[0], int(created[1]), deadline)

    async def create(self, task_create: TaskCreate):
        sn = await DeviceRepo.get_device_sn(
            session=self.session, device_id=task_create.device_id, org_id=self.org_id
        )
        if sn is None:
            log.info(
                "trying to create task failed - device_id not found = %d",
                task_create.device_id,
            )
            raise HTTPException(status_code=404, detail="device_id not found")
        receipt = await TasksRepository.camera_receipt(
            self.session, task_create, org_id=self.org_id
        )
        if receipt is not None:
            return TaskResponse(id=receipt[0], created_at=int(receipt[1]))
        from core.camera.admission import admit_task

        await admit_task(self.session, task_create, sn)
        created = await TasksRepository.create_task(
            session=self.session,
            task=task_create,
            org_id=self.org_id,
        )
        if created is None:
            raise HTTPException(status_code=503, detail="Task could not be persisted")
        db_uuid, created_at = created
        return await self._notify_created(
            sn,
            task_create,
            db_uuid,
            int(created_at),
            created_at + (task_create.ttl or 1) * 60,
        )

    @staticmethod
    async def _notify_created(
        sn: str,
        task_create: TaskCreate,
        db_uuid: UUID,
        created_at: int,
        deadline: float,
    ) -> TaskResponse:
        task = TaskResponse(id=db_uuid, created_at=created_at)
        log.info(
            "Created task id=%s device_id=%s method_code=%s ttl_minutes=%s",
            task.id,
            task_create.device_id,
            task_create.method_code,
            task_create.ttl,
        )
        remaining_seconds = max(
            0.001,
            deadline - datetime.now(UTC).timestamp(),
        )
        await send_tsk(sn, task_create, task, expiration=remaining_seconds)
        return task

    # @classmethod
    async def get(self, id: UUID) -> TaskResponseResult | None:
        # Получаем задачу и результаты из репозитория
        task_data, results_data = await TasksRepository.get_task(
            self.session, id, self.org_id
        )

        # Проверяем существование задачи
        if task_data is None:
            raise HTTPException(status_code=404, detail="Task not found")

        # Валидируем основные данные задачи
        header = TaskHeader.model_validate(task_data)

        # Обрабатываем результаты выполнения
        results = []
        if results_data:
            for result_item in results_data:
                results.append(ResultArray.model_validate(result_item))

        # Создаем ответную модель
        task_response = TaskResponseResult(
            header=header,
            id=task_data["id"],
            status=task_data["status"],
            created_at=int(task_data["created_at"]),
            pending_at=(
                int(task_data["pending_at"])
                if task_data["pending_at"] is not None
                else None
            ),
            locked_at=(
                int(task_data["locked_at"])
                if task_data["locked_at"] is not None
                else None
            ),
            results=results,
            payload=task_data.get("payload"),
        )

        return task_response

    async def delete(self, id: UUID) -> TaskResponseDeleted:
        task = await TasksRepository.delete_task(self.session, id, self.org_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return task

    async def list(self, device_id: int) -> Page[TaskListOut]:
        tasks: Page[TaskListOut] = await TasksRepository.get_tasks(
            self.session, device_id, self.org_id
        )
        if tasks is None:
            raise HTTPException(status_code=404, detail="Tasks not found")
        return tasks

    async def pending(self, corr_id, sn: str | None = None):
        if self._is_zero_corr_id(corr_id):
            log.debug("Skip ACK status update for polling corr_id=%s", corr_id)
            log_rpc_debug(sn, "rpc.ack.skip", corr_id=corr_id, reason="zero_corr_id")
            return

        updated = await TasksRepository.task_status_update(
            self.session, corr_id, TaskStatus.PENDING, sn=sn
        )
        log_rpc_debug(
            sn,
            "rpc.ack.pending" if updated else "rpc.ack.ignored",
            corr_id=corr_id,
            status=TaskStatus.PENDING if updated else None,
        )

    @staticmethod
    def _get_method_limit(msg) -> int:
        ws_count = 0
        if hasattr(msg, "headers"):
            msg_headers = msg.headers
            if "slave_ws" in msg_headers:
                ws_count = int(msg_headers["slave_ws"])
        return 3999 if ws_count > 0 else 2999

    @classmethod
    def _get_trigger_method_limit(cls, msg) -> int:
        return max(cls._get_method_limit(msg), DIAGNOSTICS_MAX_METHOD_CODE)

    @staticmethod
    def _build_task_response(task_data: dict) -> TaskResponsePayload:
        response = TaskResponsePayload(
            header=TaskHeader.model_validate(task_data),
            id=task_data["id"],
            status=task_data["status"],
            created_at=task_data["created_at"],
            pending_at=task_data["pending_at"],
            locked_at=task_data["locked_at"],
            payload=task_data["payload"],
        )
        response._expires_at = task_data.get("expires_at")
        return response

    @staticmethod
    def _normalize_result_payload(res_data: dict | str) -> dict | str:
        if not isinstance(res_data, dict):
            return res_data

        normalized = dict(res_data)
        transport_keys = (
            "correlationData",
            "CorrelationData",
            "correlation_data",
            "corr_data",
            "corr_id",
        )
        for key in transport_keys:
            normalized.pop(key, None)

        if set(normalized.keys()) == {"result"}:
            return normalized["result"]

        return normalized

    @staticmethod
    def _parse_int_header(headers: dict, key: str, default: int) -> int:
        raw_value = headers.get(key, default)
        try:
            return int(raw_value)
        except TypeError, ValueError:
            log.warning(
                "Invalid RES header %s=%r, using default=%d", key, raw_value, default
            )
            return default

    async def _select_polling_task(
        self, sn: str, method_le: int, method_codes: set[int] | None = None
    ) -> TaskResponsePayload | None:
        if method_codes is None:
            task_data = await TasksRepository.select_next_task_by_sn(
                self.session, sn, method_le
            )
        else:
            task_data = await TasksRepository.select_next_task_by_sn(
                self.session, sn, method_le, method_codes=method_codes
            )
        if task_data is None:
            return None
        return self._build_task_response(task_data)

    async def _select_task(
        self,
        sn: str,
        corr_id: UUID4 | None,
        method_le: int,
        method_codes: set[int] | None = None,
    ) -> TaskResponsePayload | None:
        if self._is_zero_corr_id(corr_id):
            return await self._select_polling_task(sn, method_le, method_codes)
        else:
            assert corr_id is not None
            task_data = await TasksRepository.select_task_by_id(
                self.session, corr_id, method_le, sn=sn
            )

        if task_data is None:
            return None

        return self._build_task_response(task_data)

    async def select(self, sn, corr_id: UUID4, msg):
        method_codes = None
        raw_methods = getattr(msg, "headers", {}).get("rpc_methods")
        if raw_methods is not None:
            # Capability-narrowed service polling cannot consume legacy main-app tasks.
            value = str(raw_methods)
            if len(value) <= 64 and all(
                item.isascii() and item.isdigit() for item in value.split(",")
            ):
                requested = {int(item) for item in value.split(",")}
                if requested and requested <= {
                    7001,
                    7002,
                    7003,
                    7011,
                    7021,
                    7023,
                    7030,
                    7031,
                    7032,
                    7033,
                }:
                    method_codes = requested
        method_le = (
            self._get_method_limit(msg)
            if self._is_zero_corr_id(corr_id)
            else self._get_trigger_method_limit(msg)
        )
        if method_codes is not None and self._is_zero_corr_id(corr_id):
            method_le = max(method_codes)
        log_rpc_debug(sn, "rpc.req.processing", corr_id=corr_id, method_le=method_le)
        task = await self._select_task(sn, corr_id, method_le, method_codes)
        if task is not None:
            claimed = await TasksRepository.task_status_update(
                self.session, task.id, TaskStatus.LOCK, sn=sn
            )
            if not claimed:
                task = None
            elif not await _console_allowed(sn, task):
                # Prevent a dead interactive command monopolizing service polls.
                await TasksRepository.task_status_update(
                    self.session, task.id, TaskStatus.EXPIRED, sn=sn
                )
                task = None
        if task is not None:
            t_resp = task.model_dump(mode="json")
            method_code = str(task.header.method_code)
            correlation_id = task.id
            expiration = (
                max(0.001, (task._expires_at - datetime.now(UTC)).total_seconds())
                if task._expires_at is not None
                else float((task.header.ttl or 1) * 60)
            )
            log_rpc_debug(
                sn,
                "rpc.req.selected",
                corr_id=corr_id,
                task_id=task.id,
                method_code=method_code,
                expiration=expiration,
                status=task.status,
            )
        else:
            t_resp = settings.task_proc_cfg.nop_resp
            log.debug("from DB select task = None")
            correlation_id = settings.task_proc_cfg.zero_corr_id
            method_code = "0"
            expiration = 3 * 60
            log_rpc_debug(
                sn,
                "rpc.req.nop",
                corr_id=corr_id,
                response_corr_id=correlation_id,
                expiration=expiration,
            )

        await send_rsp(sn, t_resp, correlation_id, expiration, method_code)

    async def save(
        self, msg, sn, corr_id: UUID4, received_at: datetime | None = None
    ) -> bool:
        """Process and save an incoming RES message.

        Returns ``True`` when the result was actually persisted to the DB,
        ``False`` when the message was skipped (zero/missing corr_id, orphan
        task, etc.).  The caller can use this to decide whether to count the
        message for billing.
        """
        received_at = received_at or datetime.now(UTC)
        ext_id = self._parse_int_header(msg.headers, "ext_id", 0)
        status_code = self._parse_int_header(msg.headers, "status_code", 501)
        raw_result_uid = msg.headers.get("result_uid")
        try:
            result_uid = (
                UUID(str(raw_result_uid)) if raw_result_uid is not None else None
            )
        except ValueError, TypeError, AttributeError:
            log.warning("Invalid result_uid on RES task_id=%s", corr_id)
            result_uid = None

        if corr_id is None:
            log.info(
                "Mqtt received RESULT with ERROR <dev.%s.res> - No corr_id, ext_id=%d, status_code=%d",
                sn,
                ext_id,
                status_code,
            )
            log_rpc_debug(
                sn,
                "rpc.res.skip",
                reason="missing_corr_id",
                ext_id=ext_id,
                status_code=status_code,
            )
            return False

        if self._is_zero_corr_id(corr_id):
            log.info(
                "Skip RESULT processing for polling corr_id <dev.%s.res> - corr_id=%s, ext_id=%d, status_code=%d",
                sn,
                corr_id,
                ext_id,
                status_code,
            )
            log_rpc_debug(
                sn,
                "rpc.res.skip",
                corr_id=corr_id,
                reason="zero_corr_id",
                ext_id=ext_id,
                status_code=status_code,
            )
            return False

        # Декодируем тело
        raw_body = msg.body.decode() if msg.body else "{}"

        # Пытаемся распарсить как JSON
        try:
            res_data = json.loads(raw_body)
            if not isinstance(res_data, dict):
                res_data = {"result": res_data}
        except json.JSONDecodeError, TypeError:
            res_data = {"result": raw_body}

        res_data = redact_rpc(self._normalize_result_payload(res_data))

        log_rpc_debug(
            sn,
            "rpc.res.processing",
            corr_id=corr_id,
            ext_id=ext_id,
            status_code=status_code,
            payload=res_data,
        )

        stored = await TasksRepository.record_result(
            self.session,
            corr_id,
            sn,
            ext_id,
            status_code,
            res_data,
            result_uid,
            received_at,
        )
        if stored is None:
            log.warning(
                "Skip RESULT finalization for missing/uncommitted task corr_id=%s, ext_id=%d, status_code=%d",
                corr_id,
                ext_id,
                status_code,
            )
            log_rpc_debug(
                sn,
                "rpc.res.orphan",
                corr_id=corr_id,
                ext_id=ext_id,
                status_code=status_code,
            )
            return False

        cmt_payload = {"message": "committed"}
        dev_id = await DeviceRepo.get_device_id(session=self.session, sn=sn)
        if dev_id is None:
            log.warning("Skip CMT for removed device sn=%s task_id=%s", sn, corr_id)
            return False
        log_rpc_debug(
            sn,
            "rpc.res.committed",
            corr_id=corr_id,
            ext_id=ext_id,
            status_code=status_code,
            result_id=stored.result_id,
            dev_id=dev_id,
            message="committed",
        )
        await send_cmt(
            sn,
            cmt_payload,
            json.dumps(stored.result),
            corr_id,
            dev_id,
            stored.result_id,
            stored.ext_id,
            stored.status_code,
            # Delivery was scheduled atomically with the result in PostgreSQL.
            send_webhook=False,
            result_uid=result_uid,
        )
        return stored.is_new

    async def ttl(self, decrement: int = 1):
        await TasksRepository.update_ttl(self.session, decrement)
        log.info("Completed task expiration check against deadlines")
