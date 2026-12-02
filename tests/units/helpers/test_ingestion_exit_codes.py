"""Regression tests for issue #1252: malformed YAML exit codes, CSV NUL bytes, and JUnit XML control chars."""
from __future__ import annotations

import asyncio
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from optics_framework.common.Junit_eventhandler import JUnitEventHandler
from optics_framework.common.error import OpticsError
from optics_framework.common.events import EntityType, Event, EventStatus
from optics_framework.common.logging_config import register_config_secret
from optics_framework.helper.execute import find_files
from optics_framework.helper.generate import _detect_yaml_type
from optics_framework.helper.live import LiveController


_DRIVER_FREE_YAML = """\
driver_sources:
  - selenium:
      enabled: false
      capabilities: {}
elements_sources:
  - selenium_find_element:
      enabled: false
      capabilities: {}
"""


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "optics_framework.helper.cli", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _write_driver_free_csvs(project_dir: Path) -> None:
    (project_dir / "test_cases.csv").write_text("test_case,test_step\nTC1,M1\n", encoding="utf-8")
    (project_dir / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\nM1,Evaluate,x,1 + 1\n",
        encoding="utf-8",
    )


_BAD_YAMLS = [
    pytest.param('driver_sources:\n  - name: "unterminated\n', id="unterminated-quote"),
    pytest.param("driver_sources:\n  - a: 1\n   b: 2\n", id="bad-indentation"),
    pytest.param("driver_sources:\n\t- selenium:\n\t\tenabled: false\n", id="tabs"),
    pytest.param("a: &self\n  loop: *self\n", id="recursive-alias"),
    pytest.param(
        "a0: &a0 [x, x]\n"
        + "\n".join(f"a{i}: &a{i} [*a{i-1}, *a{i-1}]" for i in range(1, 21)),
        id="alias-bomb",
    ),
    pytest.param(("a:\n" + " " * 2) * 1500 + "1\n", id="deep-nesting"),
]


@pytest.mark.parametrize("bad_yaml", _BAD_YAMLS)
@pytest.mark.parametrize("command", ["execute", "dry_run"])
def test_bad_yaml_exits_nonzero_with_filename(tmp_path: Path, bad_yaml: str, command: str) -> None:
    """Bug 1 (#1252): Malformed, recursive, or alias-bomb YAML must fail non-zero and name the file."""
    _write_driver_free_csvs(tmp_path)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(bad_yaml, encoding="utf-8")

    proc = _run_cli(command, str(tmp_path), "--no-use-printer")
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0, f"{command} unexpectedly exited 0 on bad YAML:\n{output}"
    assert "config.yaml" in output


@pytest.mark.parametrize("command", ["execute", "dry_run"])
def test_valid_yaml_suite_still_exits_zero(tmp_path: Path, command: str) -> None:
    """Bug 1 guard: Valid YAML project files must continue to exit 0."""
    (tmp_path / "config.yaml").write_text(_DRIVER_FREE_YAML, encoding="utf-8")
    (tmp_path / "test_cases.yaml").write_text("Test Cases:\n  - TC1:\n      - M1\n", encoding="utf-8")
    (tmp_path / "modules.yaml").write_text("Modules:\n  - M1:\n      - Evaluate x 1+1\n", encoding="utf-8")

    proc = _run_cli(command, str(tmp_path), "--no-use-printer")
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.parametrize("bad_byte", [b"\x00", b"\x01"], ids=["nul", "soh"])
@pytest.mark.parametrize("command", ["dry_run", "execute"])
def test_csv_control_byte_rejected_nonzero(tmp_path: Path, command: str, bad_byte: bytes) -> None:
    """Bug 2 (#1252): NUL and non-whitespace C0 control bytes in CSV fail non-zero with file and line."""
    (tmp_path / "config.yaml").write_text(_DRIVER_FREE_YAML, encoding="utf-8")
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\nTC1,M1\n", encoding="utf-8")
    (tmp_path / "modules.csv").write_bytes(b"module_name,module_step,param_1,param_2\nM1,Sleep,1" + bad_byte + b"0,\n")

    proc = _run_cli(command, str(tmp_path), "--no-use-printer")
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0, f"{command} unexpectedly exited 0 on control byte CSV"
    assert "modules.csv" in output
    assert "line 2" in output


def test_legitimate_bom_crlf_quoted_unicode_csv_accepted(tmp_path: Path) -> None:
    """Bug 2 guard: UTF-8 BOM, CRLF, quoted commas, unicode, and empty cells stay valid."""
    (tmp_path / "config.yaml").write_text(_DRIVER_FREE_YAML, encoding="utf-8")
    (tmp_path / "test_cases.csv").write_bytes(
        b"\xef\xbb\xbftest_case,test_step\r\nTC1,M1\r\n"
    )
    (tmp_path / "modules.csv").write_bytes(
        "\ufeffmodule_name,module_step,param_1,param_2\r\n"
        'M1,Evaluate,msg,"hello, こんにちは 🚀"\r\n'.encode("utf-8")
    )

    proc = _run_cli("dry_run", str(tmp_path), "--no-use-printer")
    assert proc.returncode == 0, proc.stdout + proc.stderr


_ILLEGAL_XML_CHARS = [
    "\x00", "\x01", "\x08", "\x0b", "\x0c", "\x0e", "\x1f",
    "\ud800", "\udfff", "\ufffe", "\uffff",
]


@pytest.mark.parametrize("bad_char", _ILLEGAL_XML_CHARS)
def test_junit_strips_illegal_xml_chars_and_preserves_unicode(tmp_path: Path, bad_char: str) -> None:
    """Bug 3 (#1252): Illegal XML 1.0 chars are stripped while legal unicode survives and XML parses."""
    xml_path = tmp_path / "junit_output.xml"
    handler = JUnitEventHandler(output_path=xml_path)
    tc_name = f"TC{bad_char}Unicode_🚀_こんにちは_العربية"
    msg = f"Failure{bad_char}]]>detail_🚀"

    asyncio.run(handler.on_event(Event(
        entity_type=EntityType.TEST_CASE,
        entity_id="tc1",
        name=tc_name,
        status=EventStatus.RUNNING,
        message="start",
        extra={"session_id": "s1"},
    )))
    asyncio.run(handler.on_event(Event(
        entity_type=EntityType.TEST_CASE,
        entity_id="tc1",
        name=tc_name,
        status=EventStatus.FAIL,
        message=msg,
        extra={"session_id": "s1"},
    )))
    handler.close()

    assert xml_path.exists(), "junit_output.xml was dropped"
    raw = xml_path.read_text(encoding="utf-8")
    assert bad_char not in raw
    root = ET.fromstring(raw)
    tc = root.find(".//testcase")
    assert tc is not None
    assert "🚀_こんにちは_العربية" in tc.attrib["name"]
    failure = tc.find("failure")
    assert failure is not None
    assert "]]>detail_🚀" in (failure.attrib.get("message", "") + (failure.text or ""))


def test_junit_preserves_xml10_del_character(tmp_path: Path) -> None:
    """Bug 3 (#1252): U+007F (DEL) is permitted in XML 1.0 and preserved in failure messages."""
    xml_path = tmp_path / "junit_del.xml"
    handler = JUnitEventHandler(output_path=xml_path)
    msg = "expected A\x7fB, got AB"
    asyncio.run(handler.on_event(Event(
        entity_type=EntityType.TEST_CASE,
        entity_id="tc1",
        name="TC_del",
        status=EventStatus.RUNNING,
        message="start",
        extra={"session_id": "s1"},
    )))
    asyncio.run(handler.on_event(Event(
        entity_type=EntityType.TEST_CASE,
        entity_id="tc1",
        name="TC_del",
        status=EventStatus.FAIL,
        message=msg,
        extra={"session_id": "s1"},
    )))
    handler.close()

    assert xml_path.exists()
    root = ET.fromstring(xml_path.read_text(encoding="utf-8"))
    failure = root.find(".//testcase/failure")
    assert failure is not None
    assert msg in (failure.attrib.get("message", "") + (failure.text or ""))


def test_execute_writes_valid_junit_when_failure_contains_control_chars(tmp_path: Path) -> None:
    """Bug 3 end-to-end: CLI execute writes parseable junit_output.xml even when failure message has control chars."""
    out_dir = tmp_path / "out"
    (tmp_path / "config.yaml").write_text(
        _DRIVER_FREE_YAML + f"execution_output_path: {out_dir.as_posix()}\n",
        encoding="utf-8",
    )
    (tmp_path / "test_cases.yaml").write_text('Test Cases:\n  - "TC_\\a_Bad":\n      - M1\n', encoding="utf-8")
    (tmp_path / "modules.csv").write_text(
        "module_name,module_step,param_1\nM1,UnknownKeyword,arg\n",
        encoding="utf-8",
    )
    proc = _run_cli("execute", str(tmp_path), "--no-use-printer")
    assert proc.returncode != 0
    junit_file = out_dir / "junit_output.xml"
    assert junit_file.exists(), "junit_output.xml was dropped on failure with control char"
    raw = junit_file.read_text(encoding="utf-8")
    assert "\x07" not in raw
    root = ET.fromstring(raw)
    assert root.tag == "testsuites"
    tc = root.find(".//testcase")
    assert tc is not None
    assert tc.attrib.get("name") == "TC__Bad"


def test_live_tolerant_discovery_and_scalar_yaml_handling(tmp_path: Path) -> None:
    """Live discovery skips unrelated malformed YAML; generate ignores scalar YAML files."""
    (tmp_path / "config.yaml").write_text(_DRIVER_FREE_YAML, encoding="utf-8")
    (tmp_path / "notes.yaml").write_text("bad: [unterminated\n", encoding="utf-8")
    (tmp_path / "non_utf8.yaml").write_bytes(b"\xff\xfe\xfa\n")
    (tmp_path / "version.yaml").write_text("42\n", encoding="utf-8")

    assert _detect_yaml_type(str(tmp_path / "version.yaml")) is None
    _tcs, mods, _els, _apis, _errs, cfg = find_files(str(tmp_path), strict_yaml=False)
    assert cfg is not None
    assert mods == []


def test_junit_masks_secret_revealed_by_sanitization(tmp_path: Path) -> None:
    """Bug 3 (#1252): Re-masking after XML sanitization catches secrets split by illegal control chars."""
    secret = "CANARY_SPLIT_SECRET_987"
    register_config_secret("api_key", secret)
    xml_path = tmp_path / "junit_masked.xml"
    handler = JUnitEventHandler(output_path=xml_path)
    split_msg = "leaked CANARY_SPLIT\x01_SECRET_987 here"
    asyncio.run(handler.on_event(Event(
        entity_type=EntityType.TEST_CASE,
        entity_id="tc1",
        name="TC_mask",
        status=EventStatus.RUNNING,
        message="start",
        extra={"session_id": "s1"},
    )))
    asyncio.run(handler.on_event(Event(
        entity_type=EntityType.TEST_CASE,
        entity_id="tc1",
        name="TC_mask",
        status=EventStatus.FAIL,
        message=split_msg,
        extra={"session_id": "s1"},
    )))
    handler.close()

    raw = xml_path.read_text(encoding="utf-8")
    assert secret not in raw
    assert "****" in raw


def test_live_save_aborts_before_writing_csvs_when_elements_discovery_fails(tmp_path: Path) -> None:
    """Live save validates elements CSV before appending modules.csv or test_cases.csv."""
    (tmp_path / "elements.csv").write_bytes(b"Element_Name,Element_ID\nbtn,id\x001\n")
    ctrl = LiveController.__new__(LiveController)
    ctrl.folder_path = str(tmp_path)
    ctrl.recorded = [("Sleep", ["1"])]
    ctrl._artifacts_dir = str(tmp_path / "missing_artifacts")
    ctrl._agent_elements = {}
    ctrl.ensure_elements_loaded = lambda: None

    with pytest.raises(OpticsError) as exc:
        ctrl.save("TC1", "Mod1")

    assert "elements.csv" in str(exc.value)
    assert not (tmp_path / "modules" / "modules.csv").exists()
    assert not (tmp_path / "test_cases" / "test_cases.csv").exists()
