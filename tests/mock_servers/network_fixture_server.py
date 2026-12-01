"""In-process FastAPI fixture server for real-Chromium network capture integration tests."""
from __future__ import annotations

import asyncio
import itertools
import socket
import threading
from dataclasses import dataclass

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse

_ORDER_SEQ = itertools.count(1)


def create_app(stop_event: threading.Event | None = None) -> FastAPI:
    app = FastAPI()
    shutdown_flag = stop_event or threading.Event()

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return "<!doctype html><html><body><h1>Network Fixture</h1></body></html>"

    @app.get("/popup", response_class=HTMLResponse)
    async def popup() -> str:
        return (
            "<!doctype html><html><body><h1>Popup</h1>"
            "<script>fetch('/api/network/plain-text');</script>"
            "</body></html>"
        )

    @app.get("/api/network/users")
    async def get_users() -> JSONResponse:
        return JSONResponse(
            status_code=200,
            content={
                "users": [
                    {"id": 1, "name": "Alice"},
                    {"id": 2, "name": "Bob"},
                ]
            },
        )

    @app.post("/api/network/orders")
    async def create_order(request: Request) -> JSONResponse:
        payload = await request.json()
        order_id = f"ord-{next(_ORDER_SEQ)}"
        return JSONResponse(
            status_code=201,
            content={
                "order_id": order_id,
                "status": "accepted",
                "item": payload.get("item"),
            },
        )

    @app.get("/api/network/plain-text")
    async def get_plain_text() -> PlainTextResponse:
        return PlainTextResponse(content="OK", status_code=200)

    @app.get("/api/network/not-found")
    async def get_not_found() -> JSONResponse:
        return JSONResponse(
            status_code=404,
            content={"error": "not_found", "detail": "Resource does not exist"},
        )

    @app.get("/api/network/slow")
    async def get_slow() -> JSONResponse:
        await asyncio.sleep(0.25)
        return JSONResponse(status_code=200, content={"ok": True, "delayed": True})

    @app.get("/api/network/status-variant")
    async def get_status_variant(code: int = 200) -> Response:
        return JSONResponse(status_code=code, content={"variant_code": code})

    @app.get("/api/network/stream")
    async def stream_events(request: Request) -> StreamingResponse:
        async def event_generator():
            yield 'data: {"connected": true}\n\n'
            while not shutdown_flag.is_set() and not await request.is_disconnected():
                await asyncio.sleep(0.05)

        return StreamingResponse(event_generator(), media_type="text/event-stream")

    return app


class _ReadySignallingServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.started_event = threading.Event()

    async def startup(self, sockets=None) -> None:
        await super().startup(sockets=sockets)
        self.started_event.set()


@dataclass
class RunningNetworkServer:
    base_url: str
    _server: _ReadySignallingServer
    _thread: threading.Thread
    _stop_event: threading.Event

    def stop(self) -> None:
        self._stop_event.set()
        self._server.should_exit = True
        self._thread.join(timeout=10)
        if self._thread.is_alive():
            raise RuntimeError("network fixture server failed to stop within 10s")


def start_network_server() -> RunningNetworkServer:
    """Start the network fixture server on an ephemeral localhost port and wait until ready."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    stop_event = threading.Event()
    config = uvicorn.Config(create_app(stop_event), log_level="warning")
    server = _ReadySignallingServer(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    if not server.started_event.wait(30):
        stop_event.set()
        server.should_exit = True
        thread.join(timeout=10)
        raise RuntimeError("network fixture server failed to start within 30s")
    return RunningNetworkServer(
        base_url=f"http://127.0.0.1:{port}",
        _server=server,
        _thread=thread,
        _stop_event=stop_event,
    )
