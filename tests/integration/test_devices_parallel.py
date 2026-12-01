from __future__ import annotations

import json
import os
import re
from pathlib import Path
import signal
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

FIXTURE = Path(__file__).resolve().parent / "web_fixture"
CLI = [sys.executable, "-m", "optics_framework.helper.cli"]
pytestmark = pytest.mark.black_box


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*CLI, *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _write_project(
    root: Path,
    *,
    config_yaml: str,
    test_cases: dict[str, list[str]],
    modules: dict[str, list[str]],
    elements: dict[str, str] | None = None,
) -> Path:
    proj = root / "project"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "config.yaml").write_text(config_yaml.strip() + "\n", encoding="utf-8")

    tc_rows = ["test_case,test_step"]
    for tc_name, steps in test_cases.items():
        for step in steps:
            tc_rows.append(f"{tc_name},{step}")
    (proj / "test_cases.csv").write_text("\n".join(tc_rows) + "\n", encoding="utf-8")

    mod_rows = ["module_name,module_step,param_1,param_2"]
    for mod_name, steps in modules.items():
        for step in steps:
            mod_rows.append(f"{mod_name},{step}")
    (proj / "modules.csv").write_text("\n".join(mod_rows) + "\n", encoding="utf-8")

    el_rows = ["Element_Name,Element_ID"]
    for el_name, locator in (elements or {}).items():
        el_rows.append(f"{el_name},{locator}")
    (proj / "elements.csv").write_text("\n".join(el_rows) + "\n", encoding="utf-8")
    return proj


def _playwright_devices_yaml(devices_yaml: str, name: str = "pw_multi") -> str:
    return f"""
name: {name}
elements_sources:
  - playwright_find_element:
      enabled: true
  - playwright_page_source:
      enabled: true
  - playwright_screenshot:
      enabled: true
devices:
{devices_yaml}
"""


def test_single_device_flag_with_from_values_and_secret_masking(tmp_path):
    cfg = _playwright_devices_yaml(
        """
  base_web:
    driver_sources:
      - playwright:
          enabled: true
          capabilities:
            browser: chromium
            headless: true
    values:
      secret_name: "@:HiddenToken42"
  beta:
    $from: base_web
    values:
      who: "@:BetaSecretValue"
"""
    )
    proj = _write_project(
        tmp_path,
        config_yaml=cfg,
        test_cases={"Check Field": ["FillAndAssert"]},
        modules={
            "FillAndAssert": [
                f"Launch App,{(FIXTURE / 'fields.html').as_uri()}",
                "Enter Text,text=Mobile Number,${who}",
                'Assert Text,css=input[type="tel"],${who},3',
                "Close And Terminate App,",
            ]
        },
        elements={"who": "Default"},
    )
    res = _run_cli("execute", str(proj), "--device", "beta", "--output", "plain")
    assert res.returncode == 0, res.stderr
    assert "[beta]" in res.stdout
    assert "BetaSecretValue" not in res.stdout

    xml_path = proj / "execution_output" / "junit_output.xml"
    suite = ET.parse(xml_path).getroot().find("testsuite")
    assert suite is not None
    assert suite.get("name") == "pw_multi [beta]"
    assert suite.get("device") == "beta"
    assert "BetaSecretValue" not in xml_path.read_text(encoding="utf-8")


def test_each_device_parallel_with_jobs_values_and_jsonl(tmp_path):
    cfg = _playwright_devices_yaml(
        """
  alpha:
    driver_sources:
      - playwright:
          enabled: true
          capabilities:
            browser: chromium
            headless: true
    values:
      who: Alice
      expected: text=/Alice/
  beta:
    $from: alpha
    values:
      who: Bob
      expected: text=/Bob/
  gamma:
    $from: alpha
    values:
      who: Carol
      expected: text=/Carol/
"""
    )
    proj = _write_project(
        tmp_path,
        config_yaml=cfg,
        test_cases={"Fill Page": ["FillMod"]},
        modules={
            "FillMod": [
                f"Launch App,{(FIXTURE / 'fields.html').as_uri()}",
                "Enter Text,text=First Name,${who}",
                "Assert Presence,${expected},3",
                "Close And Terminate App,",
            ]
        },
        elements={},
    )
    res = _run_cli("execute", str(proj), "--each-device", "--jobs", "2", "--output", "jsonl")
    assert res.returncode == 0, res.stderr

    events = [json.loads(line) for line in res.stdout.strip().splitlines() if line.strip()]
    devices_seen = {ev["extra"].get("device") for ev in events if ev.get("entity_type") == "test_case"}
    assert devices_seen == {"alpha", "beta", "gamma"}

    merged = ET.parse(proj / "execution_output" / "junit_output.xml").getroot()
    suites = merged.findall("testsuite")
    assert {s.get("device") for s in suites} == {"alpha", "beta", "gamma"}
    assert all(s.get("failures") == "0" and s.get("errors") == "0" for s in suites)
    for dev in ("alpha", "beta", "gamma"):
        assert (proj / "execution_output" / dev / "junit_output.xml").is_file()


def test_each_device_isolates_broken_device_while_healthy_completes(tmp_path):
    cfg = _playwright_devices_yaml(
        """
  healthy:
    driver_sources:
      - playwright:
          enabled: true
          capabilities:
            browser: chromium
            headless: true
  broken:
    driver_sources:
      - playwright:
          enabled: true
          url: http://127.0.0.1:9
          capabilities:
            browser: chromium
            connect_timeout_ms: 1500
"""
    )
    proj = _write_project(
        tmp_path,
        config_yaml=cfg,
        test_cases={"Open Index": ["OpenMod"]},
        modules={
            "OpenMod": [
                f"Launch App,{(FIXTURE / 'index.html').as_uri()}",
                "Assert Presence,Optics Store",
                "Close And Terminate App,",
            ]
        },
    )
    res = _run_cli("execute", str(proj), "--each-device", "--output", "plain")
    assert res.returncode == 1
    assert "Device summary:" in res.stdout

    suites = {
        s.get("device"): s
        for s in ET.parse(proj / "execution_output" / "junit_output.xml").getroot().findall("testsuite")
    }
    assert set(suites) == {"healthy", "broken"}
    assert suites["healthy"].get("failures") == "0"
    assert suites["healthy"].get("errors") == "0"
    broken_problems = int(suites["broken"].get("failures", "0")) + int(suites["broken"].get("errors", "0"))
    assert broken_problems == 1


def test_split_distributes_cases_across_devices_and_recovers_from_broken_device(tmp_path):
    cfg = _playwright_devices_yaml(
        """
  dev_a:
    driver_sources:
      - playwright:
          enabled: true
          capabilities:
            browser: chromium
            headless: true
  dev_b:
    driver_sources:
      - playwright:
          enabled: true
          capabilities:
            browser: chromium
            headless: true
"""
    )
    url = (FIXTURE / "index.html").as_uri()
    proj = _write_project(
        tmp_path,
        config_yaml=cfg,
        test_cases={
            "Suite Setup": ["OpenHome"],
            "Case One": ["CheckHome"],
            "Case Two": ["CheckHome"],
            "Case Three": ["CheckHome"],
            "Case Four": ["CheckHome"],
            "Suite Teardown": ["CloseHome"],
        },
        modules={
            "OpenHome": [f"Launch App,{url}", "Assert Presence,Optics Store"],
            "CheckHome": ["Assert Presence,Sign in,"],
            "CloseHome": ["Close And Terminate App,"],
        },
    )
    res = _run_cli(
        "execute",
        str(proj),
        "--split",
        "--include",
        "Case*",
        "--exclude",
        "Case Four",
        "--output",
        "plain",
    )
    assert res.returncode == 0, res.stderr

    merged = ET.parse(proj / "execution_output" / "junit_output.xml").getroot()
    ran_regular: list[str] = []
    ran_setups: int = 0
    for suite in merged.findall("testsuite"):
        for tc in suite.findall("testcase"):
            if tc.get("kind") == "test":
                ran_regular.append(tc.get("name") or "")
            elif tc.get("kind") == "suite_setup":
                ran_setups += 1
    assert sorted(ran_regular) == ["Case One", "Case Three", "Case Two"]
    assert ran_setups == 2

    # When one split device cannot connect, the healthy device completes all tests cleanly.
    bad_cfg = _playwright_devices_yaml(
        """
  good_dev:
    driver_sources:
      - playwright:
          enabled: true
          capabilities:
            browser: chromium
            headless: true
  dead_dev:
    driver_sources:
      - playwright:
          enabled: true
          url: http://127.0.0.1:9
          capabilities:
            browser: chromium
            connect_timeout_ms: 1500
"""
    )
    bad_proj = _write_project(
        tmp_path / "with_dead",
        config_yaml=bad_cfg,
        test_cases={
            "Suite Setup": ["OpenDeadOrLive"],
            "Case One": ["CheckHome"],
            "Case Two": ["CheckHome"],
            "Suite Teardown": ["CloseHome"],
        },
        modules={
            "OpenDeadOrLive": [f"Launch App,{url}", "Assert Presence,Optics Store"],
            "CheckHome": ["Assert Presence,Sign in,"],
            "CloseHome": ["Close And Terminate App,"],
        },
    )
    res_dead = _run_cli("execute", str(bad_proj), "--split", "--output", "plain")
    assert res_dead.returncode == 1
    dead_suites = {
        s.get("device"): s
        for s in ET.parse(bad_proj / "execution_output" / "junit_output.xml").getroot().findall("testsuite")
    }
    assert set(dead_suites) == {"good_dev", "dead_dev"}
    good_tests = [tc.get("name") for tc in dead_suites["good_dev"].findall("testcase") if tc.get("kind") == "test"]
    assert sorted(good_tests) == ["Case One", "Case Two"]
    dead_problems = int(dead_suites["dead_dev"].get("failures", "0")) + int(dead_suites["dead_dev"].get("errors", "0"))
    assert dead_problems == 1


def test_split_with_pytest_runner_and_dry_run_modes(tmp_path):
    cfg = _playwright_devices_yaml(
        """
  pw_1:
    driver_sources:
      - playwright:
          enabled: true
          capabilities:
            browser: chromium
            headless: true
  pw_2:
    driver_sources:
      - playwright:
          enabled: true
          capabilities:
            browser: chromium
            headless: true
"""
    )
    url = (FIXTURE / "state.html").as_uri()
    proj = _write_project(
        tmp_path,
        config_yaml=cfg,
        test_cases={
            "Alpha Case": ["CheckState"],
            "Beta Case": ["CheckState"],
            "Gamma Case": ["CheckState"],
        },
        modules={"CheckState": [f"Launch App,{url}", "Assert Presence,Form state", "Close And Terminate App,"]},
    )

    dry = _run_cli("dry_run", str(proj), "--each-device", "--output", "plain")
    assert dry.returncode == 0, dry.stderr
    assert "does not check locators" in dry.stderr

    py_split = _run_cli("execute", str(proj), "--split", "--runner", "pytest", "--output", "plain")
    assert py_split.returncode == 0, py_split.stderr
    ran = [
        tc.get("name")
        for tc in ET.parse(proj / "execution_output" / "junit_output.xml").getroot().findall(".//testcase")
        if tc.get("kind") == "test"
    ]
    assert sorted(ran) == ["Alpha Case", "Beta Case", "Gamma Case"]


def test_refuses_bad_selection_or_missing_device_before_spawning_workers(tmp_path):
    cfg = _playwright_devices_yaml(
        """
  only_dev:
    driver_sources:
      - playwright:
          enabled: true
          capabilities:
            browser: chromium
            headless: true
"""
    )
    proj = _write_project(
        tmp_path,
        config_yaml=cfg,
        test_cases={"Only Test": ["Mod"]},
        modules={"Mod": ["Sleep,1"]},
    )

    bad_sel = _run_cli("execute", str(proj), "--each-device", "--include", "Ghost")
    assert bad_sel.returncode == 3
    assert not (proj / "execution_output" / "only_dev").exists()

    bad_dev = _run_cli("execute", str(proj), "--device", "missing_dev")
    assert bad_dev.returncode == 1
    assert "only_dev" in bad_dev.stderr

    conflict = _run_cli("execute", str(proj), "--device", "only_dev", "--each-device")
    assert conflict.returncode == 2


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot deliver SIGINT to a child process")
def test_sigint_cancels_workers_and_writes_merged_junit(tmp_path):
    cfg = _playwright_devices_yaml(
        """
  w1:
    driver_sources:
      - playwright:
          enabled: true
          capabilities:
            browser: chromium
            headless: true
  w2:
    driver_sources:
      - playwright:
          enabled: true
          capabilities:
            browser: chromium
            headless: true
"""
    )
    proj = _write_project(
        tmp_path,
        config_yaml=cfg,
        test_cases={"Long Pause": ["PauseMod"]},
        modules={
            "PauseMod": [
                f"Launch App,{(FIXTURE / 'index.html').as_uri()}",
                "Sleep,20",
            ]
        },
    )
    proc = subprocess.Popen(
        [*CLI, "execute", str(proj), "--each-device", "--output", "jsonl"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    try:
        started: set[str] = set()
        assert proc.stdout is not None
        for line in proc.stdout:
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("entity_type") == "keyword" and event.get("name") == "Sleep":
                dev = event.get("extra", {}).get("device")
                if dev:
                    started.add(dev)
                if len(started) == 2:
                    proc.send_signal(signal.SIGINT)
                    break
        rc = proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    assert rc == 130
    merged = ET.parse(proj / "execution_output" / "junit_output.xml").getroot()
    suites = {s.get("device"): s for s in merged.findall("testsuite")}
    assert set(suites) == {"w1", "w2"}
    assert all(int(s.get("errors", "0")) >= 1 for s in suites.values())
    assert len(merged.findall(".//error[@code='E0706']")) >= 2


@pytest.mark.parametrize("flag", ["--each-device", "--split"])
def test_a_step_that_names_its_device_is_refused_before_any_worker_starts(tmp_path, flag):
    cfg = _playwright_devices_yaml(
        """
  pw_1:
    driver_sources:
      - playwright:
          enabled: true
  pw_2:
    driver_sources:
      - playwright:
          enabled: true
"""
    )
    proj = _write_project(
        tmp_path,
        config_yaml=cfg,
        test_cases={"Share": ["Remember"]},
        modules={"Remember": ["Sleep,0"]},
    )
    (proj / "test_cases.csv").write_text("test_case,test_step,device\nShare,Remember,pw_1\n", encoding="utf-8")

    result = _run_cli("execute", str(proj), flag)

    assert result.returncode == 1
    assert "E0503" in result.stderr + result.stdout
    panel_text = re.sub(r"[|\s]+", " ", result.stderr + result.stdout)
    assert "name their device" in panel_text
    assert not (proj / "execution_output" / "pw_1").exists()
