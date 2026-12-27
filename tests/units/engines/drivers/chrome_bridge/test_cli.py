"""What users and remote callers see: ``optics chrome``, ``optics doctor``, ``optics serve``, the MCP server and project files."""
from __future__ import annotations

import contextlib
import json
import pathlib
import re

import pytest
import yaml
from fastapi.testclient import TestClient

from optics_framework.common import expose_api
from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.drivers.chrome import Chrome
from optics_framework.engines.drivers.chrome_bridge import protocol
from optics_framework.engines.drivers.playwright import Playwright
from optics_framework.helper import doctor, mcp_server, project_config, quickstart

from .conftest import EXTENSION_ENTRY, FakeExtensionHost, default_id, seed_profiles, start_broker, stop_process

EXTENSION_ID = "gjngnnofmdjekhjjhcigakhhemlineim"
SAMPLE = pathlib.Path(__file__).resolve().parents[5] / "optics_framework" / "samples" / "browser_profile"


def test_cli_setup_status_uninstall_journey(broker, cli, bridge_env, fake_chrome):
    seed_profiles(fake_chrome, {"Default": ("Personal", "p@example.test", EXTENSION_ENTRY), "Profile 1": ("Work", "w@example.test", None)})
    setup = cli("chrome", "setup", "--no-wait", "--no-open")
    assert setup.returncode == 0, setup.stderr
    manifest_path = bridge_env.host_dir / f"{protocol.HOST_NAME}.json"
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["allowed_origins"] == [f"chrome-extension://{EXTENSION_ID}/"]
    with FakeExtensionHost(label="Personal", profile_email="p@example.test"):
        status = json.loads(cli("chrome", "status", "--json").stdout)
    assert sorted(row["status"] for row in status["browsers"]) == ["connected", "needs_extension"]
    where = cli("chrome", "where")
    assert f"manifest[chrome]: {manifest_path}  (installed)" in where.stdout
    assert "not installed" not in where.stdout
    unknown = cli("chrome", "setup", "--browser", "nope")
    assert unknown.returncode == 1
    assert "nope" in unknown.stdout
    removed = cli("chrome", "uninstall")
    assert removed.returncode == 0, removed.stderr
    assert not manifest_path.exists()
    assert not bridge_env.state.exists()


def test_uninstall_keeps_files_setup_did_not_write(cli, bridge_env, fake_chrome):
    assert cli("chrome", "setup", "--no-wait").returncode == 0
    mine = bridge_env.state / "mine.txt"
    mine.write_text("keep", encoding="utf-8")
    removed = cli("chrome", "uninstall")
    assert removed.returncode == 0, removed.stderr
    assert mine.read_text(encoding="utf-8") == "keep"
    assert f"Kept {bridge_env.state}" in removed.stdout
    assert not (bridge_env.host_dir / f"{protocol.HOST_NAME}.json").exists()


def test_status_without_a_broker_lists_disk_profiles_and_starts_nothing(cli, fake_chrome):
    seed_profiles(fake_chrome, {"Default": ("Personal", "p@example.test", None)})
    status = cli("chrome", "status")
    assert status.returncode == 0, status.stderr
    row = next(line for line in status.stdout.splitlines() if "Personal (p@example.test)" in line)
    assert "needs the extension" in row
    assert "selector: Personal" in row
    assert "Broker: stopped" in status.stdout
    assert "Needs `optics chrome setup`: native host launcher missing" in status.stdout


@pytest.mark.parametrize(("selector", "code", "said"), [
    ("Work", 0, "Default browser set to Google Chrome (Work)."),
    ("Nope", 1, "'Nope' names no connected browser"),
    ("Same", 1, "'Same' names more than one connected browser"),
])
def test_default_takes_the_one_browser_a_selector_names(broker, cli, client, selector, code, said):
    with FakeExtensionHost(label="Same"), FakeExtensionHost(label="Same"), FakeExtensionHost(label="Work") as work:
        result = cli("chrome", "default", selector)
        chosen = default_id(client)
    assert result.returncode == code, result.stdout
    assert said in result.stdout
    assert (chosen == work.instance_id) is (code == 0)


def test_status_selectors_connect_to_their_own_profile(broker, cli):
    with FakeExtensionHost(label="Personal") as personal, FakeExtensionHost(label="Work") as work, \
            FakeExtensionHost(label="Work", brand="msedge", brand_name="Microsoft Edge") as edge:
        rows = [row for row in json.loads(cli("chrome", "status", "--json").stdout)["browsers"] if row["status"] == "connected"]
        reached = {}
        for row in rows:
            driver = Chrome({"capabilities": {"profile": row["selector"], "auto_setup": False, "auto_launch": False}})
            reached[row["instance_id"]] = driver.connect()[1]
        assert reached == {host.instance_id: host.instance_id for host in (personal, work, edge)}
        nobody = Chrome({"capabilities": {"profile": "Nope", "auto_setup": False, "auto_launch": False}})
        with pytest.raises(OpticsError, match="Personal.*Work|Work.*Personal") as unknown:
            nobody.connect()
    assert unknown.value.code == Code.E0501


@pytest.mark.parametrize(("allowed", "says", "ready"), [
    (None, "Click Load unpacked", False),
    (True, "Already connected", True),
    (False, "Paused in the extension popup", False),
], ids=["no browser connected", "connected", "connected and paused"])
def test_cli_setup_non_interactive_opens_nothing(broker, cli, fake_chrome, launches, allowed, says, ready):
    seed_profiles(fake_chrome, {"Default": ("Personal", "", None)})
    brave = FakeExtensionHost(label="Work", brand="brave", brand_name="Brave Browser", control_enabled=bool(allowed))
    with contextlib.nullcontext() if allowed is None else brave:
        result = cli("chrome", "setup")
    assert result.returncode == 0, result.stderr
    assert launches.browsers == [], "a non-interactive setup started a browser"
    assert says in result.stdout
    assert ("Ready to run" in result.stdout) == ready


@pytest.mark.parametrize("label", ["Inbox [/] (3)", "[link=https://evil.test]Pay[/link]"])
def test_cli_status_shows_labels_literally(broker, cli, label):
    with FakeExtensionHost(label=label):
        result = cli("chrome", "status")
    assert result.returncode == 0, result.stderr
    assert label in result.stdout


def test_cli_status_marks_paused_profile(broker, cli):
    with FakeExtensionHost(label="Work", control_enabled=False):
        result = cli("chrome", "status")
        payload = json.loads(cli("chrome", "status", "--json").stdout)
    assert result.returncode == 0, result.stderr
    assert "paused" in result.stdout
    assert payload["browsers"][0]["control_enabled"] is False


@pytest.mark.parametrize(("state", "status", "text"), [
    ("connected", "ok", "Google Chrome (Work)"),
    ("installed", "ok", "auto-launch"),
    ("needs_extension", "warn", "native host launcher missing"),
])
def test_doctor_chrome_bridge_row(fake_chrome, state, status, text):
    entry = None if state == "needs_extension" else EXTENSION_ENTRY
    seed_profiles(fake_chrome, {"Default": ("Work", "w@example.test", entry)})
    running = start_broker() if state == "connected" else None
    host = FakeExtensionHost(label="Work", profile_email="w@example.test") if running else contextlib.nullcontext()
    try:
        with host:
            row = next(r for r in doctor.check_web() if r.name == "chrome bridge")
    finally:
        if running:
            stop_process(running.proc, running.pid)
    assert row.status == status
    assert text in f"{row.detail} {row.hint or ''}"


def test_doctor_chrome_bridge_row_without_a_browser():
    row = next(r for r in doctor.check_web() if r.name == "chrome bridge")
    assert row.status == "warn"
    assert "no Chromium browser" in f"{row.detail} {row.hint or ''}"


def test_browser_profile_sample_validates():
    rows = {r.name: r.status for r in doctor.validate_project(str(SAMPLE))}
    assert rows["config: chrome settings"] == "ok"
    assert rows["config: chrome element source"] == "ok"


def test_web_chrome_project_config():
    rendered = yaml.safe_load(project_config.render_project_config({"platform": "web-chrome", "chrome_profile": "Work", "log_level": "INFO"}))
    drivers = {name: dep for entry in rendered["driver_sources"] for name, dep in entry.items()}
    assert drivers["chrome"]["enabled"] is True
    assert drivers["chrome"]["capabilities"]["profile"] == "Work"
    enabled = [name for entry in rendered["elements_sources"] for name, dep in entry.items() if dep.get("enabled")]
    assert enabled == ["chrome_screen"]


@pytest.mark.parametrize(("platform", "offered", "engine", "config_answers"), [
    ("web-chrome", [], "chrome", ["n"]),
    ("web-playwright", ["playwright"], "playwright", ["n"]),
    ("web-selenium", ["selenium"], "selenium", ["", "n", "", ""]),
])
def test_quickstart_asks_the_web_platform_before_installing(monkeypatch, cli, typed, tmp_path, platform, offered, engine, config_answers):
    installed = []
    monkeypatch.setattr(quickstart, "install_extras", lambda requests: (installed.extend(r.engine.extra for r in requests), (False, "skipped"))[1])
    typed("web", platform, *(["y"] if offered else []), "y", "proj", str(tmp_path), *config_answers, "n")
    assert cli("quickstart").returncode == 0
    assert installed == offered
    config = yaml.safe_load((tmp_path / "proj" / "config.yaml").read_text(encoding="utf-8"))
    enabled = [name for entry in config["driver_sources"] for name, dep in entry.items() if dep.get("enabled")]
    assert enabled == [engine]


def test_legacy_playwright_profile_refused_at_start(tmp_path):
    with pytest.raises(OpticsError, match="chrome") as refused:
        Playwright({"enabled": True, "capabilities": {"profile": "Default"}})
    assert refused.value.code == Code.E0501
    assert "Wait For Response" in (refused.value.hint or "")
    (tmp_path / "config.yaml").write_text(
        "driver_sources:\n  - playwright:\n      enabled: true\n      capabilities:\n        profile: Default\n"
        "elements_sources:\n  - playwright_find_element:\n      enabled: true\n",
        encoding="utf-8",
    )
    rows = {r.name: r for r in doctor.validate_project(str(tmp_path))}
    assert rows["config: playwright settings"].status == "fail"
    assert "chrome" in rows["config: playwright settings"].detail


@pytest.mark.parametrize(("source", "stale"), [
    ({"chrome": {"enabled": True, "capabilities": {}}}, "Correct config.yaml"),
    ({"playwright": {"enabled": True, "capabilities": {"profile": "Default"}}}, "stdio MCP server"),
])
def test_remote_chrome_refused(monkeypatch, source, stale):
    monkeypatch.setattr(expose_api, "server_reads_allowed", False)
    with TestClient(expose_api.app) as remote:
        response = remote.post("/v1/sessions/start", json={"driver_sources": [source], "elements_sources": []})
    detail = response.json()["detail"]
    assert response.status_code == 400
    assert detail["code"] == str(Code.E0501)
    assert "chrome" in detail["message"]
    assert stale not in f"{detail['message']} {detail['hint']}"


def test_mcp_instructions_keep_consent_rule():
    instructions = mcp_server.build_server("core").instructions
    assert "Never pick a profile or enter a credential they did not give you." in instructions
    sentences = re.split(r"(?<=[.!?])\s+", instructions)
    assert any("ask" in s.lower() and "attach" in s.lower() for s in sentences), "no rule to ask before attaching to an open tab"
