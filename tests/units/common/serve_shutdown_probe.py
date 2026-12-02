"""Child process for the shutdown-bound measurement.

Runs the same one-worker ``uvicorn.Server.run`` path as ``optics serve``. The parent
drives it over stdin. This file is not a test.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import time

import uvicorn

from optics_framework.common import expose_api, http_guard
from optics_framework.common.session_manager import set_creation_hooks

_T0 = time.perf_counter()
_release = threading.Event()
_loop: asyncio.AbstractEventLoop | None = None
_terminate_calls = 0


def mark(name: str, extra: str = "") -> None:
    tail = f" {extra}" if extra else ""
    print(f"MARK {name} {time.perf_counter() - _T0:.6f}{tail}", flush=True)


def _cancel_request_tasks(server: uvicorn.Server) -> None:
    loop = _loop
    if loop is None:
        mark("CANCELLED", "0")
        return

    def cancel() -> None:
        tasks = [task for task in server.server_state.tasks if not task.done()]
        for task in tasks:
            task.cancel()
        mark("CANCELLED", str(len(tasks)))

    loop.call_soon_threadsafe(cancel)


def _install_timing() -> None:
    real_startup = uvicorn.Server.startup

    async def startup(self, sockets=None):
        global _loop
        await real_startup(self, sockets)
        _loop = asyncio.get_running_loop()
        bound = self.servers[0].sockets[0].getsockname()[1]
        mark("READY", str(bound))

    real_shutdown = uvicorn.Server.shutdown

    async def shutdown(self, sockets=None):
        mark("UVICORN_SHUTDOWN_START")
        try:
            await real_shutdown(self, sockets)
        finally:
            mark("UVICORN_SHUTDOWN_END")

    real_finish = expose_api._finish_start_cleanups

    async def finish(timeout=None):
        mark("LIFESPAN_CLEANUP_START")
        try:
            await real_finish(timeout)
        finally:
            mark("LIFESPAN_CLEANUP_END")

    real_executor = asyncio.BaseEventLoop.shutdown_default_executor

    async def executor(self, timeout=None):
        mark("EXECUTOR_START", f"timeout={timeout}")
        try:
            await real_executor(self, timeout)
        finally:
            mark("EXECUTOR_END")

    real_close = asyncio.Runner.close

    def close(self):
        mark("LOOP_CLOSE_START")
        try:
            return real_close(self)
        finally:
            mark("LOOP_CLOSE_END")

    uvicorn.Server.startup = startup
    uvicorn.Server.shutdown = shutdown
    expose_api._finish_start_cleanups = finish
    asyncio.BaseEventLoop.shutdown_default_executor = executor
    asyncio.Runner.close = close

    real_terminate = expose_api.session_manager.terminate_session

    def terminate(session_id: str) -> None:
        global _terminate_calls
        _terminate_calls += 1
        real_terminate(session_id)

    expose_api.session_manager.terminate_session = terminate


def _block_init() -> None:
    mark("BLOCKED", f"daemon={int(threading.current_thread().daemon)}")
    _release.wait()
    mark("RELEASED")


def _serve(port: int) -> None:
    allocated: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def tracking(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        if str(kwargs.get("prefix", "")).startswith("optics_session_"):
            allocated.append(path)
        return path

    tempfile.mkdtemp = tracking
    set_creation_hooks(during_init=_block_init)
    expose_api._on_cleanup_scheduled = lambda: mark("CLEANUP_SCHEDULED")
    expose_api._on_cleanup_done = lambda: mark("CLEANUP_DONE")
    config = uvicorn.Config(
        expose_api.app,
        host="127.0.0.1",
        port=port,
        loop="asyncio",
        log_level="warning",
        access_log=False,
        timeout_graceful_shutdown=None,
    )
    server = uvicorn.Server(config)
    _install_timing()

    def control() -> None:
        for line in sys.stdin:
            command = line.strip()
            if command == "cancel":
                mark("CANCEL_REQUEST")
                _cancel_request_tasks(server)
            elif command == "shutdown":
                mark("SHUTDOWN_REQUESTED")
                server.should_exit = True
            elif command == "release":
                _release.set()

    threading.Thread(target=control, name="probe-control", daemon=True).start()
    server.run()
    sessions = list(expose_api.session_manager.sessions.values())
    print(
        "STATE "
        + json.dumps(
            {
                "sessions": len(sessions),
                "pending": sum(http_guard._pending.values()),
                "active": expose_api._sessions_for("shared"),
                "terminates": _terminate_calls,
                "dirs": [path for path in allocated if os.path.isdir(path)],
            }
        ),
        flush=True,
    )
    mark("PROCESS_RETURNED")


if __name__ == "__main__":
    _serve(int(sys.argv[1]))
