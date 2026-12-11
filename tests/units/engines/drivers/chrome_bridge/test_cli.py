"""What users see from ``optics chrome`` setup, status, default, where and uninstall."""
from __future__ import annotations

import contextlib
import json

import pytest

from optics_framework.engines.drivers.chrome_bridge import protocol

from .conftest import EXTENSION_ENTRY, FakeExtensionHost, default_id, seed_profiles

EXTENSION_ID = "gjngnnofmdjekhjjhcigakhhemlineim"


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


@pytest.mark.parametrize("connected_brand", [None, "brave"])
def test_cli_setup_non_interactive_opens_nothing(broker, cli, fake_chrome, launches, connected_brand):
    seed_profiles(fake_chrome, {"Default": ("Personal", "", None)})
    host = FakeExtensionHost(label="Work", brand="brave", brand_name="Brave Browser") if connected_brand else contextlib.nullcontext()
    with host:
        result = cli("chrome", "setup")
    assert result.returncode == 0, result.stderr
    assert launches.browsers == [], "a non-interactive setup started a browser"
    if connected_brand:
        assert "Already connected" in result.stdout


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
