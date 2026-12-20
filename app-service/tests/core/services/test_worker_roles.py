"""Run the real appup lifecycle with external services replaced before fork."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import urlopen

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux Gunicorn")


def _serve(port: int, root: Path, workers: int) -> None:
    import asyncio
    import logging
    from unittest.mock import AsyncMock, patch
    from uuid import uuid4

    import core.logging_config as logs

    with (
        patch.object(logs, "_get_log_dir", return_value=root),
        patch(
            "logging.handlers.RotatingFileHandler",
            side_effect=lambda *a, **kw: logging.NullHandler(),
        ),
    ):
        import create_api_app as api
        import run_main
        from core.remote_input.mqtt_bridge import handle_device_ctl_message
        from core.remote_input.pending import pending_registry
        from core.remote_input.video_control import video_control

        app = run_main.main_app
        api.settings.gunicorn.port = port
        api.settings.gunicorn.workers = workers
        api.settings.gunicorn.host = "127.0.0.1"
        api.settings.remote_input.video_v2_enabled = True
        api.settings.camera.monotonic_runtime_enabled = False

        async def idle():
            await asyncio.Future()

        async def report(name):
            with (root / "events").open("a") as out:
                print(name, app.state.role, os.getpid(), file=out)

        async def start():
            await report("start")
            for name in ("internal_bus", "ctl", "fs_queues"):
                assert ("core.topologys." + name in sys.modules) == (
                    app.state.role == "coordinator"
                )

        api._start_broker_with_retry = start
        api._sync_rmq_device_definitions_on_startup = lambda: report("acl")
        api.declare_x_q = lambda: report("bindings")
        video_control.store.reset_server_epoch = lambda: report("epoch")
        from fakeredis.aioredis import FakeRedis

        socket_path = os.environ.get("APP1_TEST_REDIS_SOCKET")
        if socket_path:
            from redis.asyncio import Redis

            client = Redis(unix_socket_path=socket_path, decode_responses=True)
            api.redis_helper.set_client(client)
        else:
            api.redis_helper.set_client(FakeRedis(decode_responses=True))
        api.redis_helper.init_pool = AsyncMock()
        api.inventory_delivery_loop = api.delivery_loop = (
            api._initial_device_connections_sync_cold_boot
        ) = api._remote_input_cleanup_loop = idle

        # Optional isolated Redis on the Linux runner. Only AMQP is simulated.
        async def return_ack():
            client = api.redis_helper.get_client()
            while True:
                item = await client.blpop("test:issue")
                assert item is not None
                _, command = item
                assert await handle_device_ctl_message(
                    routing_key="dev.sim.ctl",
                    payload={
                        "v": 1,
                        "type": "ack",
                        "command_id": command,
                        "sn": "sim",
                        "result": "renewed",
                        "terminal_time_ms": os.getpid(),
                    },
                )

        if socket_path:
            api.delivery_loop = return_ack

        @app.get("/__test_worker")
        async def identity():
            if socket_path:
                lease, command = uuid4(), uuid4()
                client = api.redis_helper.get_client()
                await client.set("l4d:lease:active:sim", str(lease), ex=10)
                f = await pending_registry.register(
                    command, lease, "sim", "lease_renew"
                )
                await client.rpush("test:issue", str(command))
                ack = await asyncio.wait_for(f, 2)
                assert ack.result == "renewed" and ack.terminal_time_ms != os.getpid()
                await report(f"reply-{ack.terminal_time_ms}")
            return {"pid": os.getpid(), "role": app.state.role}

        run_main.main()


@pytest.mark.parametrize("workers", [1, 2])
def test_http_replacement_does_not_repeat_bootstrap(tmp_path, workers):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, __file__, str(port), str(tmp_path), str(workers)],
        cwd=Path(__file__).resolve().parents[3],
        env={**os.environ, "PYTHONPATH": "."},
        start_new_session=True,
    )

    def worker(old):
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline and process.poll() is None:
            try:
                with urlopen(
                    f"http://127.0.0.1:{port}/__test_worker", timeout=1
                ) as response:
                    data = json.load(response)
                assert data["role"] == "http"
                if data["pid"] not in old:
                    return data["pid"]
            except OSError:
                time.sleep(0.1)
        raise AssertionError("HTTP worker unavailable")

    try:
        seen = set()
        for _ in range(workers):
            seen.add(worker(seen))
        first = min(seen)
        os.kill(first, signal.SIGTERM)
        assert worker(seen) not in seen
        events = (tmp_path / "events").read_text().splitlines()
        assert sum(e.startswith("start http ") for e in events) == workers + 1
        if os.environ.get("APP1_TEST_REDIS_SOCKET"):
            pid = next(
                e.split()[-1] for e in events if e.startswith("start coordinator ")
            )
            assert sum(e.startswith(f"reply-{pid} ") for e in events) >= 2
        for event in ("start", "bindings", "acl", "epoch"):
            assert sum(e.startswith(event + " coordinator ") for e in events) == 1
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()


if __name__ == "__main__":
    _serve(int(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]))
