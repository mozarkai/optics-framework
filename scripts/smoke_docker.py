"""Verify wheel provenance, OCR and the default server in a built image."""

import argparse
import http.client
import json
import subprocess  # nosec B404
import sys
import time
from collections.abc import Callable
from uuid import uuid4


# Docker can unpack the image on the first run, before the health-check timer starts.
DOCKER_START_TIMEOUT = 180
IMAGES = {"api": "optics-ci/api:pytesseract", "mcp": "optics-ci/mcp:pytesseract"}


# Run inside each image so the checks use its installed wheel and OCR packages.
CHECK_INSTALL = """
import json
import sys
from importlib.metadata import distribution

dist = distribution("optics-framework")
version, wheel_hash = json.load(sys.stdin)
if dist.version != version:
    raise SystemExit(f"Expected Optics {version}, found {dist.version}")
origin = json.loads(dist.read_text("direct_url.json") or "{}")
installed_hash = origin.get("archive_info", {}).get("hashes", {}).get("sha256")
if not origin.get("url", "").startswith("file://") or installed_hash != wheel_hash:
    raise SystemExit("Installed wheel SHA-256 does not match the CI wheel")
print(f"Optics {version} installed from wheel SHA-256 {wheel_hash}", flush=True)

import pytesseract
from PIL import Image, ImageDraw, ImageFont

image = Image.new("L", (400, 100), 255)
ImageDraw.Draw(image).text((20, 15), "OPTICS 320", font=ImageFont.load_default(size=48), fill=0)
text = pytesseract.image_to_string(image, config="--psm 7", timeout=15).strip()
if text != "OPTICS 320":
    raise SystemExit(f"Tesseract returned {text!r}, expected 'OPTICS 320'")
print(f"Tesseract {pytesseract.get_tesseract_version()} read {text!r}", flush=True)
"""


CHECK_MCP = """
import asyncio
import sys
from fastmcp import Client

async def list_tools():
    async with Client(f"http://127.0.0.1:{sys.argv[1]}/mcp") as client:
        names = {tool.name for tool in await client.list_tools()}
    missing = {"observe", "run_keyword"} - names
    if missing:
        raise RuntimeError(f"MCP tools missing: {', '.join(sorted(missing))}")

asyncio.run(list_tools())
"""


def api_probe(port: int, version: str, timeout: float) -> None:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", "/health")
        with connection.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f"API health check returned HTTP {response.status}")
            health = json.load(response)
        if health.get("status") != "Optics Framework API is running" or health.get("version") != version:
            raise RuntimeError(f"Unexpected API health response {health!r}")
    finally:
        connection.close()


def mcp_probe(port: int, timeout: float) -> None:
    # Use the FastMCP already in the image to test its published host port.
    container = f"optics-mcp-probe-{uuid4().hex}"
    try:
        result = subprocess.run([  # nosec B603 B607
            "docker", "run", "--rm", "--name", container, "--pull=never", "--network=host",
            "--entrypoint", "python", "--", IMAGES["mcp"], "-c", CHECK_MCP, str(port),
        ], capture_output=True, text=True, timeout=timeout, check=False)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip())
    finally:
        # A client timeout can leave the container running past the next probe.
        try:
            cleanup = subprocess.run(  # nosec B603 B607
                ["docker", "rm", "--force", "--", container], capture_output=True, text=True, timeout=5, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            print(f"Could not clean up MCP probe {container}: {error}", file=sys.stderr)
        else:
            if cleanup.returncode != 0 and "No such container" not in cleanup.stderr:
                print(f"Could not clean up MCP probe {container}: {cleanup.stderr.strip()}", file=sys.stderr)


def wait_for_server(probe: Callable[[float], None]) -> None:
    deadline = time.monotonic() + 60
    last_error = None
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            probe(min(10, remaining))
        except Exception as error:
            last_error = error
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        else:
            return
    raise RuntimeError("Server verification did not succeed within 60 seconds") from last_error


def smoke(service: str, version: str, wheel_hash: str) -> None:
    image = IMAGES[service]
    subprocess.run(  # nosec B603 B607
        ["docker", "run", "--rm", "--interactive", "--pull=never", "--entrypoint", "python", "--", image, "-c", CHECK_INSTALL],
        input=json.dumps([version, wheel_hash]), text=True, check=True, timeout=DOCKER_START_TIMEOUT,
    )
    port = 8000 if service == "api" else 8090
    container = subprocess.check_output([  # nosec B603 B607
        "docker", "run", "--detach", "--pull=never", "--publish", f"127.0.0.1::{port}",
        "--env", "OPTICS_ALLOWED_HOSTS=localhost", "--env", "OPTICS_MCP_TOOLSET=core",
        "--env", "OPTICS_NO_UPDATE_CHECK=1", "--", image,
    ], text=True, timeout=DOCKER_START_TIMEOUT).strip()
    try:
        binding = subprocess.check_output(  # nosec B603 B607
            ["docker", "port", container, f"{port}/tcp"], text=True, timeout=10,
        )
        host_port = int(binding.strip().rsplit(":", 1)[1])

        def probe(timeout: float) -> None:
            if service == "api":
                api_probe(host_port, version, timeout)
            else:
                mcp_probe(host_port, timeout)

        wait_for_server(probe)
        print(f"{service.upper()} smoke check passed", flush=True)
    except Exception:
        subprocess.run(["docker", "logs", container], check=False, timeout=10)  # nosec B603 B607
        raise
    finally:
        subprocess.run(["docker", "rm", "--force", container], check=True, timeout=10)  # nosec B603 B607


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("service", choices=IMAGES)
    parser.add_argument("version")
    parser.add_argument("wheel_hash")
    args = parser.parse_args()
    smoke(args.service, args.version, args.wheel_hash)
