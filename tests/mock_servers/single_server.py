"""In-process FastAPI mock used by the API-invocation tests."""
from __future__ import annotations

import socket
import threading
from dataclasses import dataclass

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

app = FastAPI()


class LoginRequest(BaseModel):
    username: str
    password: str


class OTPRequest(BaseModel):
    userId: str
    txnType: str


@app.post("/token", responses={400: {"description": "Invalid credentials"}})
async def post_token(request: LoginRequest):
    if request.username == "test" and request.password == "password":
        return {
            "access_token": "real_auth_token_123",
            "token_type": "bearer",
            "expires_in": 3600,
            "user": {"userId": "98765"},
        }
    raise HTTPException(status_code=400, detail="Invalid credentials")


@app.post("/sendotp", responses={400: {"description": "Invalid OTP request"}})
async def send_otp(request: OTPRequest, request_obj: Request):
    authorization = request_obj.headers.get("Authorization")
    if (
        authorization == "real_auth_token_123"
        and request.userId == "98765"
        and request.txnType == "GEN"
    ):
        return {"txnType": "GEN"}
    raise HTTPException(status_code=400, detail="Invalid OTP request")


class _ReadySignallingServer(uvicorn.Server):
    """A uvicorn server that flips an event once startup completes."""

    def __init__(self, config: uvicorn.Config):
        super().__init__(config)
        self.started_event = threading.Event()

    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        self.started_event.set()


@dataclass
class RunningServer:
    base_url: str
    _server: _ReadySignallingServer
    _thread: threading.Thread

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)


def start_server() -> RunningServer:
    """Start the mock API on a free ephemeral port and block until it is ready.

    We create and bind the listening socket ourselves (port ``0`` → kernel picks
    a free port), read the assigned port back, then hand the bound socket to
    uvicorn. This removes both the fixed-8001 collision risk and the
    bind-after-check race the old ``time.sleep(0.1)`` band-aid papered over.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    config = uvicorn.Config(app, log_level="warning")
    server = _ReadySignallingServer(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    if not server.started_event.wait(30):
        server.should_exit = True
        thread.join(timeout=10)
        raise RuntimeError("mock API server failed to start within 30s")
    return RunningServer(base_url=f"http://127.0.0.1:{port}", _server=server, _thread=thread)


# Same-origin page and endpoints the network-capture journeys drive: the page's own fetch calls are
# what the driver observes, never an independent API request from the test.
NETWORK_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Network</title></head>
<body>
  <h1>Network fixture</h1>
  <button id="load-orders">Load orders</button>
  <button id="load-notes">Load notes</button>
  <button id="load-teapot">Load teapot</button>
  <button id="load-late">Load late</button>
  <button id="load-delayed">Load delayed</button>
  <p id="status">idle</p>
  <script>
    async function hit(path, marker) {
      await fetch(path);
      document.getElementById("status").textContent = marker;
    }
    document.getElementById("load-orders").onclick = () => hit("/net/orders?tag=orders", "orders-done");
    document.getElementById("load-notes").onclick = () => hit("/net/notes?tag=notes", "notes-done");
    document.getElementById("load-teapot").onclick = () => hit("/net/teapot?tag=teapot", "teapot-done");
    document.getElementById("load-late").onclick = () => hit("/net/late?tag=late", "late-done");
    // Fires after a short delay so a wait can start before the request is made.
    document.getElementById("load-delayed").onclick = () => setTimeout(() => hit("/net/slow?tag=slow", "slow-done"), 500);
  </script>
</body>
</html>
"""


@app.get("/net", response_class=HTMLResponse)
async def network_fixture():
    """The page whose own fetch calls the network-capture journeys observe."""
    return HTMLResponse(NETWORK_PAGE)


@app.get("/net/orders")
async def network_orders():
    return {"order": {"id": 42, "items": [{"name": "pen"}], "paid": True}}


@app.get("/net/notes")
async def network_notes():
    return {"note": "second"}


@app.get("/net/slow")
async def network_slow():
    return {"slow": True}


@app.get("/net/teapot")
async def network_teapot():
    return JSONResponse(status_code=418, content={"brew": "teapot"})


@app.get("/net/late")
async def network_late():
    return {"late": True}
