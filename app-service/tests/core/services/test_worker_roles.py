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


def _serve(port: int, root: Path) -> None:
    import logging
    from unittest.mock import AsyncMock, patch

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
        from core.remote_input.video_control import video_control

        app = run_main.main_app
        api.settings.gunicorn.port = port
        api.settings.gunicorn.host = "127.0.0.1"
        api.settings.remote_input.video_v2_enabled = True
        api.settings.camera.monotonic_runtime_enabled = False

        async def idle():
            import asyncio

            await asyncio.Future()

        async def report(name):
            with (root / "events").open("a") as out:
                print(name, app.state.role, os.getpid(), file=out)

        async def start():
            await report("start")
            expected = (
                "internal_bus" if app.state.role == "coordinator" else "fs_queues"
            )
            for name in ("internal_bus", "fs_queues"):
                assert ("core.topologys." + name in sys.modules) == (name == expected)

        api._start_broker_with_retry = start
        api._sync_rmq_device_definitions_on_startup = lambda: report("acl")
        api.declare_x_q = lambda: report("bindings")
        video_control.store.reset_server_epoch = lambda: report("epoch")
        api.redis_helper.init_pool = AsyncMock()
        api.inventory_delivery_loop = api.delivery_loop = (
            api._initial_device_connections_sync_cold_boot
        ) = api._remote_input_cleanup_loop = idle

        @app.get("/__test_worker")
        async def identity():
            return {"pid": os.getpid(), "role": app.state.role}

        run_main.main()


def test_http_replacement_does_not_repeat_bootstrap(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, __file__, str(port), str(tmp_path)],
        cwd=Path(__file__).resolve().parents[3],
        env={**os.environ, "PYTHONPATH": "."},
        start_new_session=True,
    )

    def worker(old=None):
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline and process.poll() is None:
            try:
                with urlopen(
                    f"http://127.0.0.1:{port}/__test_worker", timeout=1
                ) as response:
                    data = json.load(response)
                assert data["role"] == "http"
                if data["pid"] != old:
                    return data["pid"]
            except OSError:
                time.sleep(0.1)
        raise AssertionError("HTTP worker unavailable")

    try:
        first = worker()
        os.kill(first, signal.SIGTERM)
        assert worker(first) != first
        events = (tmp_path / "events").read_text().splitlines()
        assert sum(e.startswith("start http ") for e in events) == 2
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
    _serve(int(sys.argv[1]), Path(sys.argv[2]))
