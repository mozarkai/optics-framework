"""Verify wheel provenance, OCR and the default server in a built image."""

import argparse
import asyncio
import http.client
import json
import subprocess  # nosec B404
import time
from collections.abc import Callable


# Docker can unpack the image on the first run, before the health-check timer starts.
DOCKER_START_TIMEOUT = 180


# Run inside each image so the checks use its installed wheel and OCR packages.
CHECK_INSTALL = """
import json
import sys
from importlib.metadata import distribution

dist = distribution("optics-framework")
version, wheel_hash = sys.argv[1:]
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
    from fastmcp import Client

    async def list_tools() -> None:
        async with Client(f"http://127.0.0.1:{port}/mcp") as client:
            names = {tool.name for tool in await client.list_tools()}
        missing = {"observe", "run_keyword"} - names
        if missing:
            raise RuntimeError(f"MCP tools missing: {', '.join(sorted(missing))}")

    asyncio.run(asyncio.wait_for(list_tools(), timeout))


def wait_for_server(probe: Callable[[float], None]) -> None:
    deadline = time.monotonic() + 60
    last_error = None
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            probe(min(5, remaining))
        except Exception as error:
            last_error = error
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        else:
            return
    raise RuntimeError("Server verification did not succeed within 60 seconds") from last_error


def smoke(service: str, image: str, version: str, wheel_hash: str) -> None:
    subprocess.run(  # nosec B603 B607
        ["docker", "run", "--rm", "--pull=never", "--entrypoint", "python", image, "-c", CHECK_INSTALL, version, wheel_hash],
        check=True, timeout=DOCKER_START_TIMEOUT,
    )
    port = 8000 if service == "api" else 8090
    container = subprocess.check_output([  # nosec B603 B607
        "docker", "run", "--detach", "--pull=never", "--publish", f"127.0.0.1::{port}",
        "--env", "OPTICS_ALLOWED_HOSTS=localhost", "--env", "OPTICS_MCP_TOOLSET=core",
        "--env", "OPTICS_NO_UPDATE_CHECK=1", image,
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
    parser.add_argument("service", choices=("api", "mcp"))
    parser.add_argument("image")
    parser.add_argument("version")
    parser.add_argument("wheel_hash")
    args = parser.parse_args()
    smoke(args.service, args.image, args.version, args.wheel_hash)
