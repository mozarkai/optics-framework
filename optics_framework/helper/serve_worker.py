"""One worker of ``optics serve --workers``, in a module of its own that imports nothing more than uvicorn.

uvicorn's supervisor pings each worker from half a second after it starts and replaces one that has not answered
within 5 s, and a spawned worker answers only once it has imported the module of its target. ``helper.serve`` takes
seconds to import, so a worker could be replaced before it had started.
"""
import socket
from typing import Optional

from uvicorn import Config


def serve(config: Config, timeout_s: float, sockets: Optional[list[socket.socket]] = None) -> None:
    """Serve the API in this worker: its lifespan sets its session limit, and the SIGTERM the supervisor passes on
    drains its sessions for up to ``timeout_s``."""
    from optics_framework.common import expose_api
    from optics_framework.common.server_ops import DrainingServer

    DrainingServer(config, expose_api.server_state, timeout_s).run(sockets=sockets)
