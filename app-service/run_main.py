"""HTTP workers and one coordinator, supervised by the same Gunicorn master."""

import fcntl
import gc
import os
import tempfile
import time

from core.config import settings
from core.gunicorn import Application, get_app_options
from core.models import db_helper
from main import main_app


def claim(fd: int, workers: int) -> int:
    """Process locks die with the child, including SIGKILL. Never duplicate a role."""
    for offset in range(workers + 1):
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, offset)
        except BlockingIOError:
            continue
        return offset
    raise BlockingIOError("all app1 slots are occupied")


def main():
    workers = settings.gunicorn.workers
    if workers not in (1, 2):
        raise ValueError("app1 supports one or two HTTP workers")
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
                    slot = claim(slots.fileno(), workers)
                    role = "coordinator" if slot == 0 else "http"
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
            db_helper.split_budget(slot, workers)
            if slot:
                limits = settings.remote_input
                limits.pending_max_total //= workers
                limits.pending_max_per_lease //= workers
            server.log.info("app1 role=%s pid=%s", role, os.getpid())

        options["post_fork"] = after_fork
        gc.freeze()
        Application(application=main_app, options=options).run()


if __name__ == "__main__":
    main()
