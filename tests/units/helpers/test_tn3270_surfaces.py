"""Unit and surface-integration tests for TN3270 security, CLI onboarding, doctor, live, generate, and MCP."""

from __future__ import annotations

import asyncio
from pathlib import Path
import socket

import pytest
import yaml

from optics_framework.common import caller_policy, expose_api
from optics_framework.common.config_handler import Config, ConfigHandler, DependencyConfig
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.engines.drivers.tn3270 import Tn3270
from optics_framework.helper import doctor, generate, initialize, live, mcp_server, project_config
from optics_framework.samples.mainframe.mock_mainframe import MockTn3270Server


def _write_tn3270_project(folder: Path, url: str, extra_caps: str = "") -> Path:
    (folder / "test_cases").mkdir(parents=True)
    (folder / "modules").mkdir()
    (folder / "test_data").mkdir()
    (folder / "config.yaml").write_text(
        "\n".join([
            "name: tn3270-surface",
            "driver_sources:",
            "  - tn3270:",
            "      enabled: true",
            f"      url: {url}",
            "      capabilities:",
            "        model: IBM-3278-2-E",
            "        codepage: cp037",
            "        settle_quiet_ms: 30",
            extra_caps,
            "elements_sources:",
            "  - tn3270_screen:",
            "      enabled: true",
        ]),
        encoding="utf-8",
    )
    (folder / "test_cases" / "cases.csv").write_text(
        "test_case,test_step\nSign On,Sign On Flow\n",
        encoding="utf-8",
    )
    (folder / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\n"
        "Sign On Flow,Launch App\n"
        "Sign On Flow,Enter Text,${userid_field},IBMUSER\n"
        "Sign On Flow,Press Keycode,ENTER\n",
        encoding="utf-8",
    )
    (folder / "test_data" / "elements.csv").write_text(
        "Element_Name,Element_ID\nuserid_field,label=USERID\n",
        encoding="utf-8",
    )
    return folder


def test_tn3270_remote_security_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(expose_api, "server_reads_allowed", False)
    monkeypatch.delenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, raising=False)
    monkeypatch.delenv(caller_policy.ENV_TN3270_REQUIRE_TLS, raising=False)

    monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, "127.0.0.1:3270,*.zos.corp,10.0.0.0/8,[::1]:3270")

    expose_api._refuse_server_side_reads("tn3270", "tn3270://10.1.2.3:3270", {}, True)
    expose_api._refuse_server_side_reads("tn3270", "tn3270s://app.zos.corp:992", {}, True)
    caller_policy.refuse_tn3270_remote_target("tn3270://[::1]:3270", {})

    with pytest.raises(OpticsError) as wrong_port:
        caller_policy.refuse_tn3270_remote_target("tn3270://127.0.0.1:9999", {})
    assert wrong_port.value.code == Code.E0501

    with pytest.raises(OpticsError) as denied:
        expose_api._refuse_server_side_reads("tn3270", "tn3270://evil.example.com:3270", {}, True)
    assert denied.value.code == Code.E0501

    monkeypatch.setenv(caller_policy.ENV_TN3270_REQUIRE_TLS, "1")
    with pytest.raises(OpticsError) as plain_err:
        caller_policy.refuse_tn3270_remote_target("tn3270://app.zos.corp:3270", {})
    assert plain_err.value.code == Code.E0501

    with pytest.raises(OpticsError) as noverify_err:
        caller_policy.refuse_tn3270_remote_target("tn3270s://app.zos.corp:992", {"verify_tls": False})
    assert noverify_err.value.code == Code.E0501

    with pytest.raises(OpticsError) as str_noverify_err:
        caller_policy.refuse_tn3270_remote_target("tn3270s://app.zos.corp:992", {"verify_tls": "false"})
    assert str_noverify_err.value.code == Code.E0501

    monkeypatch.setattr(
        caller_policy.socket,
        "getaddrinfo",
        lambda *_a, **_k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 992))],
    )
    pinned = caller_policy.refuse_tn3270_remote_target("tn3270s://app.zos.corp:992", {"verify_tls": True}, resolve_dns=True)
    assert pinned == "93.184.216.34"

    monkeypatch.setattr(
        caller_policy.socket,
        "getaddrinfo",
        lambda *_a, **_k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 992))],
    )
    with pytest.raises(OpticsError) as rebind_err:
        caller_policy.refuse_tn3270_remote_target("tn3270s://app.zos.corp:992", {"verify_tls": True}, resolve_dns=True)
    assert rebind_err.value.code == Code.E0501

    cfg = Config(
        driver_sources=[{"tn3270": DependencyConfig(enabled=True, url="tn3270://127.0.0.1:3270")}],
        elements_sources=[{"tn3270_screen": DependencyConfig(enabled=True)}],
        remote_caller=True,
    )
    driver = Tn3270({"url": "tn3270://127.0.0.1:3270"}, event_sdk=EventSDK(ConfigHandler(cfg)))
    with pytest.raises(OpticsError) as app_id_err:
        driver.launch_app("tn3270://evil.example.com:3270")
    assert app_id_err.value.code == Code.E0501


def _serve_tn3270(client, url: str | None, caps: dict | None = None) -> dict:
    driver = {"enabled": True, "capabilities": caps or {}, **({"url": url} if url else {})}
    body = {"driver_sources": [{"tn3270": driver}], "elements_sources": [{"tn3270_screen": {"enabled": True}}]}
    resp = client.post("/v1/sessions/start", json=body)
    assert resp.status_code == 400
    return resp.json()["detail"]


def test_serve_refusals_of_a_remote_tn3270_target_say_what_the_caller_can_change(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setattr(expose_api, "server_reads_allowed", False)
    monkeypatch.delenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, raising=False)
    monkeypatch.delenv(caller_policy.ENV_TN3270_REQUIRE_TLS, raising=False)
    with TestClient(expose_api.app) as client:
        refusals = [("OPTICS_TN3270_ALLOWED_HOSTS", _serve_tn3270(client, "tn3270://127.0.0.1:2023"))]
        monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, "127.0.0.1:2023")
        refusals += [
            ("OPTICS_TN3270_ALLOWED_HOSTS", _serve_tn3270(client, "tn3270://127.0.0.1:3270")),
            ("ca_cert", _serve_tn3270(client, "tn3270://127.0.0.1:2023", {"ca_cert": "/etc/passwd"})),
            ("tn3270://", _serve_tn3270(client, "http://127.0.0.1:2023")),
        ]
        monkeypatch.setenv(caller_policy.ENV_TN3270_REQUIRE_TLS, "1")
        refusals.append(("tn3270s://", _serve_tn3270(client, "tn3270://127.0.0.1:2023")))

    for knob, detail in refusals:
        assert detail["code"] == "E0501"
        assert "config.yaml, or add the missing file" not in detail["hint"], detail
        assert knob in detail["hint"], detail


def test_mainframe_onboarding_starter_and_quickstart(typed, tmp_path: Path) -> None:
    typed("tn3270://mainframe.local:3270", "IBM-3278-2-E", "cp037", "LU01", "n", "INFO")
    answers = project_config.prompt_project_config(domain="mainframe")
    rendered = project_config.render_project_config(answers)
    parsed = yaml.safe_load(rendered)
    enabled_drivers = [next(iter(d)) for d in parsed["driver_sources"] if next(iter(d.values())).get("enabled")]
    enabled_sources = [next(iter(s)) for s in parsed["elements_sources"] if next(iter(s.values())).get("enabled")]
    assert enabled_drivers == ["tn3270"]
    assert enabled_sources == ["tn3270_screen"]

    proj = tmp_path / "mf_proj"
    proj.mkdir()
    project_config.write_project_config(str(proj), rendered)
    checks = doctor.validate_project(str(proj))
    assert any(c.name == "config: project" and c.status == "ok" for c in checks)

    starter_dir = tmp_path / "starter_proj"
    from types import SimpleNamespace
    initialize.create_project(
        SimpleNamespace(name="starter_proj", path=str(tmp_path), force=False, template=None, git_init=False),
        show_next_steps=False,
        pick_template=False,
    )
    starter = yaml.safe_load((starter_dir / "config.yaml").read_text(encoding="utf-8"))
    assert any("tn3270" in d for d in starter["driver_sources"])
    assert any("tn3270_screen" in s for s in starter["elements_sources"])


def test_doctor_validate_and_check_mainframe_reachability(tmp_path: Path) -> None:
    bad_dir = _write_tn3270_project(
        tmp_path / "bad",
        "http://not-tn3270:23",
        extra_caps="        ca_cert: missing.pem",
    )
    bad_rows = doctor.validate_project(str(bad_dir))
    assert any(r.name == "config: tn3270 settings" and r.status == "fail" for r in bad_rows)

    bad_port_dir = _write_tn3270_project(tmp_path / "bad_port", "tn3270://127.0.0.1:notaport")
    bad_port_rows = doctor.validate_project(str(bad_port_dir))
    assert any(r.name == "config: tn3270 settings" and r.status == "fail" for r in bad_port_rows)

    missing_cert_dir = _write_tn3270_project(
        tmp_path / "nocert",
        "tn3270s://127.0.0.1:992",
        extra_caps="        ca_cert: does_not_exist.pem",
    )
    nocert_rows = doctor.validate_project(str(missing_cert_dir))
    assert any(r.name == "config: tn3270 settings" and "ca_cert not found" in r.detail for r in nocert_rows)

    present_cert_dir = _write_tn3270_project(
        tmp_path / "withcert",
        "tn3270s://127.0.0.1:992",
        extra_caps="        ca_cert: ca.pem",
    )
    (present_cert_dir / "ca.pem").write_text("dummy", encoding="utf-8")
    present_rows = doctor.validate_project(str(present_cert_dir))
    assert all(r.status == "ok" for r in present_rows if r.name == "config: tn3270 settings")

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()
    warn_rows = doctor.check_mainframe({"url": f"tn3270://127.0.0.1:{dead_port}"})
    assert warn_rows[0].status == "warn"


def test_mcp_server_mainframe_session_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    fastmcp = pytest.importorskip("fastmcp")
    monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, "127.0.0.1")
    monkeypatch.delenv(caller_policy.ENV_TN3270_REQUIRE_TLS, raising=False)

    server_app = mcp_server.build_server("core")

    async def _run_session(url: str) -> tuple[str, str, str]:
        async with fastmcp.Client(server_app) as client:
            started = await client.call_tool("start_session", {"driver": "tn3270", "url": url})
            start_text = started.content[0].text
            observed = await client.call_tool("observe", {})
            obs_text = observed.content[0].text
            await client.call_tool("type_text", {"target": "e3", "text": "IBMUSER"})
            await client.call_tool("type_text", {"target": "e4", "text": "SYS1"})
            pressed = await client.call_tool("press_key", {"key": "ENTER", "expect_present": ["SIMBANK MAIN MENU"]})
            press_text = pressed.content[0].text
            await client.call_tool("terminate_session", {})
            return start_text, obs_text, press_text

    with MockTn3270Server(tn3270e=True) as mock_srv:
        start_text, obs_text, press_text = asyncio.run(_run_session(mock_srv.url))
        # Also verify capability host/port launches when url is empty.
        monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, f"127.0.0.1:{mock_srv.port}")
        async def _caps_launch() -> str:
            async with fastmcp.Client(server_app) as client:
                started = await client.call_tool(
                    "start_session",
                    {"driver": "tn3270", "capabilities": {"host": "127.0.0.1", "port": mock_srv.port}},
                )
                await client.call_tool("terminate_session", {})
                return started.content[0].text
        cap_start_text = asyncio.run(_caps_launch())

    assert "tn3270" in start_text
    assert "tn3270" in cap_start_text
    assert "USERID" in obs_text
    assert "SIMBANK MAIN MENU" in press_text


def test_live_controller_and_generate_for_tn3270(tmp_path: Path) -> None:
    proj = _write_tn3270_project(tmp_path / "live_proj", "tn3270://127.0.0.1:3270")
    generate.generate_test_file(str(proj), framework="pytest", output_filename="generated_test.py")
    reqs = (proj / "generated" / "requirements.txt").read_text(encoding="utf-8")
    assert "tnz" in reqs
    assert "ebcdic" in reqs

    with MockTn3270Server(tn3270e=True) as mock_srv:
        live_dir = _write_tn3270_project(tmp_path / "live_run", mock_srv.url)
        controller = live.LiveController(str(live_dir))
        try:
            assert controller.active_target().startswith("tn3270:")
            r1 = controller.run_keyword("Launch App")
            r2 = controller.run_keyword('Assert Presence "FIRST NATIONAL BANK" 5')
            r3 = controller.run_keyword("Enter Text label=USERID IBMUSER")
            r4 = controller.run_keyword("Close And Terminate App")
        finally:
            controller.manager.terminate_session(controller.session_id)

        assert r1.status == live.ActionStatus.PASS
        assert r2.status == live.ActionStatus.PASS
        assert r3.status == live.ActionStatus.PASS
        assert r4.status == live.ActionStatus.PASS


@pytest.mark.parametrize("setting", ["ture", "enabled", "2", "tru e"])
def test_an_unreadable_require_tls_setting_refuses_a_remote_session(monkeypatch: pytest.MonkeyPatch, setting: str) -> None:
    monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, "*.zos.corp")
    monkeypatch.setenv(caller_policy.ENV_TN3270_REQUIRE_TLS, setting)

    with pytest.raises(OpticsError, match=caller_policy.ENV_TN3270_REQUIRE_TLS) as refused:
        caller_policy.refuse_tn3270_remote_target("tn3270://app.zos.corp:3270", {})

    assert refused.value.code == Code.E0501
    assert "operator" in refused.value.hint


@pytest.mark.parametrize(("setting", "plain_allowed"), [
    ("", True), ("  ", True), ("0", True), ("false", True), ("No", True), ("off", True),
    ("1", False), ("true", False), ("YES", False), (" on ", False),
])
def test_a_readable_require_tls_setting_still_decides_whether_plain_tn3270_is_allowed(
    monkeypatch: pytest.MonkeyPatch, setting: str, plain_allowed: bool
) -> None:
    monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, "*.zos.corp")
    monkeypatch.setenv(caller_policy.ENV_TN3270_REQUIRE_TLS, setting)

    if plain_allowed:
        caller_policy.refuse_tn3270_remote_target("tn3270://app.zos.corp:3270", {})
    else:
        with pytest.raises(OpticsError, match="require verified TLS"):
            caller_policy.refuse_tn3270_remote_target("tn3270://app.zos.corp:3270", {})
