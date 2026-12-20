"""One socket owner and one coordinator, supervised by the same Gunicorn master."""

import fcntl
import gc
import os
import tempfile
import time

from core.config import settings
from core.gunicorn import Application, get_app_options
from core.models import db_helper
from main import main_app


def claim(fd: int) -> str:
    """Process locks die with the child, including SIGKILL. Never duplicate a role."""
    for offset, role in enumerate(("coordinator", "http")):
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, offset)
        except BlockingIOError:
            continue
        return role
    raise BlockingIOError("both app1 roles are occupied")


def main():
    if settings.gunicorn.workers != 1:
        raise ValueError(
            "WEB_CONCURRENCY must be 1 for console and WebSocket ownership"
        )
    options = get_app_options(
        host=settings.gunicorn.host,
        port=settings.gunicorn.port,
        timeout=settings.gunicorn.timeout,
        workers=settings.gunicorn.workers + 1,
        log_level=settings.logging.log_level,
    )

    with tempfile.TemporaryFile() as slots:

        def after_fork(server, worker):
            # During HUP the old children drain before a replacement takes a role.
            deadline = time.monotonic() + options["graceful_timeout"] + 2
            while True:
                try:
                    role = claim(slots.fileno())
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.1)
            if role == "coordinator":
                for sock in worker.sockets:
                    sock.close()
                worker.sockets = []
            main_app.state.role = role
            main_app.state.bootstrap_fd = slots.fileno()
            db_helper.split_budget(role == "coordinator")
            server.log.info("app1 role=%s pid=%s", role, os.getpid())

        options["post_fork"] = after_fork
        gc.freeze()
        Application(application=main_app, options=options).run()


if __name__ == "__main__":
    main()
