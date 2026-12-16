"""One worker of ``optics serve --workers``, in a module of its own that imports only the standard library and uvicorn.

uvicorn's supervisor pings each worker from half a second after it starts and replaces one that has not answered
within 5 s, and a spawned worker answers only once it has imported the module of its target. ``helper.serve`` takes
seconds to import, so a worker could be replaced before it had started.
"""
import asyncio
import copy
import socket
import sys
from typing import Optional

from uvicorn import Config


def serve(config: Config, timeout_s: float, sockets: Optional[list[socket.socket]] = None,
          accept_mutex_name: Optional[str] = None) -> None:
    """Serve the API in this worker: its lifespan sets its session limit, and the SIGTERM the supervisor passes on
    drains its sessions for up to ``timeout_s``."""
    from optics_framework.common import expose_api
    from optics_framework.common.server_ops import DrainingServer

    if sys.platform != "win32" or sockets is None:
        DrainingServer(config, expose_api.server_state, timeout_s).run(sockets=sockets)
        return
    if accept_mutex_name is None:
        raise ValueError("a Windows worker needs the accept mutex its supervisor created")

    from optics_framework.helper.serve_accept import AcceptMutex, LockedAcceptSocket

    worker_config = copy.copy(config)
    # uvicorn would otherwise share each socket again, which expects the raw socket, and pick the Proactor loop.
    worker_config.workers = 1
    mutex = AcceptMutex.open(accept_mutex_name)
    listeners: list[LockedAcceptSocket] = []
    try:
        listeners = [LockedAcceptSocket(sock, mutex) for sock in sockets]
        server = DrainingServer(worker_config, expose_api.server_state, timeout_s)
        asyncio.run(server.serve(sockets=listeners), loop_factory=asyncio.SelectorEventLoop)
    finally:
        for listener in listeners:
            listener.close()
        mutex.close()
