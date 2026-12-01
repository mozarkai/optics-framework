"""End-to-end Visual Test Builder journeys against headless Chromium."""
from __future__ import annotations

import asyncio
import os
import pathlib
import socket
import threading
import time

import pytest
import uvicorn
from fastapi.testclient import TestClient

playwright_api = pytest.importorskip("playwright.async_api")

from optics_framework.common import expose_api  # noqa: E402
from optics_framework.helper.builder_api import builder_workspace  # noqa: E402
from optics_framework.helper.execute import run_project  # noqa: E402

pytestmark = pytest.mark.black_box

FIXTURE = pathlib.Path(__file__).parent / "web_fixture"
STORE_URL = (FIXTURE / "index.html").as_uri()

PLAYWRIGHT_CONFIG = """\
driver_sources:
  - playwright:
      enabled: true
      capabilities:
        headless: true
        element_timeout_ms: 3000
elements_sources:
  - playwright_find_element:
      enabled: true
  - playwright_page_source:
      enabled: true
  - playwright_screenshot:
      enabled: true
"""


@pytest.fixture(scope="module", autouse=True)
def _require_chromium():
    async def launch():
        async with playwright_api.async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            await browser.close()

    try:
        asyncio.run(launch())
    except Exception as exc:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Chromium is not installed for Playwright: {exc}")


@pytest.fixture
def allow_local_reads(monkeypatch):
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    yield
    builder_workspace.bind_project(None)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_visual_builder_api_inspects_runs_steps_and_syncs_runnable_yaml(tmp_path, allow_local_reads, monkeypatch):
    with TestClient(expose_api.app) as client:
        _run_api_builder_journey(client, tmp_path, monkeypatch)

    # Finally, run the visually built YAML project end-to-end with Optics!
    assert run_project(str(tmp_path), use_printer=False) is True


def _run_api_builder_journey(client: TestClient, tmp_path: pathlib.Path, monkeypatch) -> None:
    start_resp = client.post(
        "/v1/sessions/start",
        json={
            "driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}],
            "elements_sources": ["playwright_find_element", "playwright_page_source", "playwright_screenshot"],
        },
    )
    assert start_resp.status_code == 200
    session_id = start_resp.json()["session_id"]

    try:
        # Unbound remote builder cannot write arbitrary paths to disk.
        builder_workspace.bind_project(None)
        monkeypatch.setattr(expose_api, "server_reads_allowed", False)
        denied = client.post(f"/v1/builder/sessions/{session_id}/suite/save", json={"force": False})
        assert denied.status_code == 403
        monkeypatch.setattr(expose_api, "server_reads_allowed", True)

        # Bind project directory and write config.yaml.
        (tmp_path / "config.yaml").write_text(PLAYWRIGHT_CONFIG, encoding="utf-8")
        builder_workspace.bind_project(str(tmp_path))

        # Step 1: Launch store fixture.
        launch = client.post(
            f"/v1/builder/sessions/{session_id}/steps/run",
            json={"keyword": "Launch App", "params": [STORE_URL], "execute": True, "add_to_module": True},
        )
        assert launch.status_code == 200
        assert launch.json()["execution"]["status"] == "PASS"

        # Inspect screen & verify stability scoring + point inspection.
        inspect_resp = client.get(f"/v1/builder/sessions/{session_id}/inspect")
        assert inspect_resp.status_code == 200
        inspect_data = inspect_resp.json()
        assert inspect_data["screenshot"]
        assert inspect_data["image_width"] > 0

        sign_in_el = next(el for el in inspect_data["elements"] if el["label"] == "Sign in")
        x1, y1, x2, y2 = sign_in_el["bounds"]
        pt_resp = client.post(
            f"/v1/builder/sessions/{session_id}/inspect/point",
            json={"x": (x1 + x2) // 2, "y": (y1 + y2) // 2},
        )
        assert pt_resp.status_code == 200
        assert pt_resp.json()["element"]["label"] == "Sign in"

        verify_resp = client.post(
            f"/v1/builder/sessions/{session_id}/verify-locator",
            json={"locator": sign_in_el["recommended"]},
        )
        assert verify_resp.status_code == 200
        assert verify_resp.json()["found"] is True

        email_el = next(el for el in inspect_data["elements"] if "email" in el["suggested_name"].lower() and "input" in el["act"])
        pwd_el = next(el for el in inspect_data["elements"] if "password" in el["suggested_name"].lower() and "input" in el["act"])
        assert pwd_el["best_grade"] == "A"

        # Build & execute remaining steps one at a time.
        r1 = client.post(
            f"/v1/builder/sessions/{session_id}/steps/run",
            json={
                "keyword": "Enter Text",
                "params": [f"${{{email_el['suggested_name']}}}", "ava@example.com"],
                "element_name": email_el["suggested_name"],
                "locators": [email_el["recommended"]],
            },
        )
        assert r1.json()["execution"]["status"] == "PASS"

        r2 = client.post(
            f"/v1/builder/sessions/{session_id}/steps/run",
            json={
                "keyword": "Enter Text",
                "params": [f"${{{pwd_el['suggested_name']}}}", "secret"],
                "element_name": pwd_el["suggested_name"],
                "locators": [pwd_el["recommended"]],
                "secret": True,
            },
        )
        assert r2.json()["execution"]["status"] == "PASS"
        # Secret elements must redact in YAML preview.
        assert "<redacted>" in r2.json()["files"]["test_data/elements.yaml"]

        # Store non-secret locator for replay verification and click Sign in + Assert welcome.
        suite = r2.json()["suite"]
        suite["secret_elements"] = []
        suite["elements"][pwd_el["suggested_name"]] = [pwd_el["recommended"]]
        client.put(f"/v1/builder/sessions/{session_id}/suite", json=suite)

        r3 = client.post(
            f"/v1/builder/sessions/{session_id}/steps/run",
            json={
                "keyword": "Press Element",
                "params": [f"${{{sign_in_el['suggested_name']}}}"],
                "element_name": sign_in_el["suggested_name"],
                "locators": [sign_in_el["recommended"]],
            },
        )
        assert r3.json()["execution"]["status"] == "PASS"

        r4 = client.post(
            f"/v1/builder/sessions/{session_id}/steps/run",
            json={"keyword": "Assert Presence", "params": ["#welcome"]},
        )
        assert r4.json()["execution"]["status"] == "PASS"

        # Save to disk as YAML and verify disk-modification conflict detection.
        saved = client.post(f"/v1/builder/sessions/{session_id}/suite/save", json={"force": False})
        assert saved.status_code == 200
        assert saved.json()["sync"]["status"] == "in_sync"

        mod_file = tmp_path / "modules" / "modules.yaml"
        mod_file.write_text(mod_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        conflict = client.post(f"/v1/builder/sessions/{session_id}/suite/save", json={"force": False})
        assert conflict.status_code == 400

        reloaded = client.post(f"/v1/builder/sessions/{session_id}/suite/reload")
        assert reloaded.status_code == 200
        assert reloaded.json()["sync"]["status"] == "in_sync"
    finally:
        client.delete(f"/v1/sessions/{session_id}/stop")


async def test_visual_builder_browser_ui_builds_and_previews_step(allow_local_reads):
    port = _free_port()
    config = uvicorn.Config(expose_api.app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    try:
        deadline = time.monotonic() + 10.0
        while not server.started and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert server.started

        errors: list[str] = []
        async with playwright_api.async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page(viewport={"width": 1440, "height": 900})
            page.on("pageerror", lambda err: errors.append(str(err)))
            await page.goto(f"http://127.0.0.1:{port}/builder")

            await page.fill("#launch-url", STORE_URL)
            await page.click("#btn-start-session")
            try:
                await page.wait_for_selector("#overlay-layer .el-box", timeout=15000)
            except Exception as exc:
                meta = await page.locator("#screen-meta").inner_text()
                fb = await page.locator("#step-feedback").inner_text()
                cnt = await page.locator("#overlay-layer .el-box").count()
                raise AssertionError(f"Overlay missing (meta={meta!r}, feedback={fb!r}, count={cnt}): {exc}") from exc

            boxes = page.locator("#overlay-layer .el-box")
            assert await boxes.count() >= 3
            await boxes.first.click()

            await page.wait_for_selector("#candidates-list .cand-card", timeout=5000)
            grade_text = await page.locator("#sel-grade").inner_text()
            assert grade_text[0] in ("A", "B", "C", "D")

            await page.select_option("#kw-select", "Assert Presence")
            await page.click("#btn-run-step")
            await page.wait_for_function("document.querySelector('#step-count')?.textContent === '2 steps'", timeout=10000)
            await page.wait_for_selector("#step-feedback.pass", timeout=10000)

            await page.click('.seg-btn[data-tab="preview"]')
            yaml_preview = await page.locator("#preview-files").inner_text()
            assert "Assert Presence" in yaml_preview
            assert "Modules:" in yaml_preview

            await page.click("#btn-stop-session")
            await browser.close()

        assert not errors
    finally:
        server.should_exit = True
        thread.join(timeout=5)
