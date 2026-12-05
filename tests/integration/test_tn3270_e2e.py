"""End-to-end and domain-contract tests for the pure-Python TN3270E driver."""

from __future__ import annotations

from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np
import pytest

from optics_framework.common import screen_snapshot, utils
from optics_framework.common.config_handler import Config, ConfigHandler, DependencyConfig
from optics_framework.common.error import Code, ElementNotFound, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.engines.drivers.tn3270 import Tn3270, Tn3270Capabilities, _parse_endpoint
from optics_framework.engines.drivers.tn3270_model import CRT_BG_BGR, Screen3270
from optics_framework.engines.drivers.tn3270_transport import ConnectionSpec, _build_ssl_context
from optics_framework.engines.elementsources.tn3270_screen import Tn3270Screen
from optics_framework.helper.execute import run_project
from optics_framework.samples.mainframe.mock_mainframe import MockTn3270Server


def _write_project(root: Path, url: str) -> None:
    (root / "test_cases").mkdir(parents=True)
    (root / "modules").mkdir()
    (root / "test_data").mkdir()
    (root / "config.yaml").write_text(
        "\n".join([
            "name: tn3270-e2e",
            "driver_sources:",
            "  - tn3270:",
            "      enabled: true",
            f"      url: {url}",
            "      capabilities:",
            "        model: IBM-3278-2-E",
            "        codepage: cp037",
            "        settle_quiet_ms: 40",
            "elements_sources:",
            "  - tn3270_screen:",
            "      enabled: true",
            "file_log: true",
        ]),
        encoding="utf-8",
    )
    (root / "test_cases" / "cases.csv").write_text(
        "\n".join([
            "test_case,test_step",
            "Bank Journey,Sign On And Check Balance",
        ]),
        encoding="utf-8",
    )
    (root / "modules" / "modules.csv").write_text(
        "\n".join([
            "module_name,module_step,param_1,param_2,param_3",
            "Sign On And Check Balance,Launch App",
            "Sign On And Check Balance,Assert Presence,FIRST NATIONAL BANK,10",
            "Sign On And Check Balance,Enter Text,${userid_field},WRONG",
            "Sign On And Check Balance,Clear Element Text,${userid_field}",
            "Sign On And Check Balance,Press Element,${userid_field}",
            "Sign On And Check Balance,Enter Text,${userid_field},IBMUSER",
            "Sign On And Check Balance,Enter Text,${password_field},@:SYS1",
            "Sign On And Check Balance,Press Keycode,ENTER",
            "Sign On And Check Balance,Assert Presence,SIMBANK MAIN MENU,10",
            "Sign On And Check Balance,Press Keycode,CLEAR",
            "Sign On And Check Balance,Enter Text Using Keyboard,BANK",
            "Sign On And Check Balance,Press Keycode,ENTER",
            "Sign On And Check Balance,Assert Presence,SIMBANK MAIN MENU,10",
            "Sign On And Check Balance,Press Keycode,PF1",
            "Sign On And Check Balance,Assert Presence,ACCOUNT BALANCE INQUIRY,10",
            "Sign On And Check Balance,Enter Text,${account_field},1001",
            "Sign On And Check Balance,Press Keycode,ENTER",
            "Sign On And Check Balance,Assert Presence,1250.00,10",
            "Sign On And Check Balance,Get Text,${balance_field},store_as=bal",
            "Sign On And Check Balance,Assert Equality,${bal},1250.00",
            "Sign On And Check Balance,Go Back",
            "Sign On And Check Balance,Assert Presence,SIMBANK MAIN MENU,10",
            "Sign On And Check Balance,Close And Terminate App",
        ]),
        encoding="utf-8",
    )
    (root / "test_data" / "elements.csv").write_text(
        "\n".join([
            "Element_Name,Element_ID,Element_ID_2",
            "userid_field,label=USERID,pos=8,24",
            "password_field,label=PASSWORD,id:r10c24",
            "account_field,field=ACCOUNT NUMBER,pos=5,30",
            "balance_field,//field[@row='9' and @col='27'],id:r9c27",
        ]),
        encoding="utf-8",
    )


def _new_driver(url: str, extra_caps: dict | None = None) -> tuple[Tn3270, Tn3270Screen]:
    caps = {"settle_quiet_ms": 30, **(extra_caps or {})}
    cfg = Config(
        driver_sources=[{"tn3270": DependencyConfig(enabled=True, url=url, capabilities=caps)}],
        elements_sources=[{"tn3270_screen": DependencyConfig(enabled=True)}],
        save_captures=False,
    )
    sdk = EventSDK(ConfigHandler(cfg))
    driver = Tn3270({"url": url, "capabilities": caps}, event_sdk=sdk)
    return driver, Tn3270Screen(driver)


@pytest.mark.parametrize("tn3270e", [True, False])
def test_run_project_tn3270e_and_basic_tn3270_journeys(tmp_path: Path, tn3270e: bool) -> None:
    project_dir = tmp_path / f"project_{tn3270e}"
    with MockTn3270Server(tn3270e=tn3270e) as server:
        _write_project(project_dir, server.url)
        passed = run_project(str(project_dir), use_printer=False)

    assert passed is True
    out_dir = project_dir / "execution_output"
    junit = ET.parse(out_dir / "junit_output.xml").getroot()  # nosec B314
    suite = junit.find(".//testsuite")
    assert suite is not None
    assert suite.attrib["failures"] == "0"
    assert suite.attrib["errors"] == "0"
    assert list(out_dir.glob("*.jpg"))
    for artifact in out_dir.iterdir():
        if artifact.is_file() and artifact.suffix in (".xml", ".log"):
            assert "SYS1" not in artifact.read_text(encoding="utf-8", errors="replace")


def test_non_display_masking_screen_snapshot_and_clear_not_black() -> None:
    with MockTn3270Server(tn3270e=True) as server:
        driver, screen_src = _new_driver(server.url)
        try:
            driver.launch_app()
            pw_field = screen_src.locate("label=PASSWORD")
            assert pw_field is not None
            driver.enter_text_element(pw_field, "@:SYS1")

            xml_text, _ = screen_src.get_page_source()
            assert "SYS1" not in xml_text
            assert 'password="true"' in xml_text
            assert 'filled="true"' in xml_text
            assert driver.get_text_element(pw_field) == ""

            frame = screen_src.capture()
            assert not utils.is_black_screen(frame)
            (x1, y1), (x2, y2) = screen_src.get_bbox_for_element(pw_field)
            pw_crop = frame[y1 : y2 - 4, x1:x2]
            assert np.all(pw_crop == np.array(CRT_BG_BGR, dtype=np.uint8))

            rows = screen_src.get_interactive_elements(compact=True)
            snap = screen_snapshot.RefTable().snapshot(rows)
            secret_row = next(r for r in snap.all_rows if r.cls == "SecretField")
            assert secret_row.web is False
            assert secret_row.secret is True
            assert secret_row.rid_attr == "id"
            assert secret_row.state == "(filled)"

            driver.press_keycode("CLEAR")
            blank_frame = screen_src.capture()
            assert not utils.is_black_screen(blank_frame)
        finally:
            driver.terminate()


def test_protected_field_overflow_and_disconnect_error_codes() -> None:
    with MockTn3270Server(tn3270e=True) as server:
        driver, screen_src = _new_driver(server.url)
        try:
            driver.launch_app()
            heading = screen_src.locate("FIRST NATIONAL BANK")
            assert heading is not None
            with pytest.raises(OpticsError) as exc_prot:
                driver.enter_text_element(heading, "NOPE")
            assert exc_prot.value.code == Code.E0405

            userid_field = screen_src.locate("label=USERID")
            assert userid_field is not None
            with pytest.raises(OpticsError) as exc_over:
                driver.enter_text_element(userid_field, "TOOLONGUSERID")
            assert exc_over.value.code == Code.E0405

            pw_field = screen_src.locate("label=PASSWORD")
            driver.enter_text_element(userid_field, "IBMUSER")
            driver.enter_text_element(pw_field, "SYS1")
            driver.press_keycode("ENTER")

            opt_field = screen_src.locate("label=OPTION")
            assert opt_field is not None
            driver.enter_text_element(opt_field, "DROP")
            with pytest.raises(OpticsError) as exc_drop:
                driver.press_keycode("ENTER")
            assert exc_drop.value.code == Code.E0106
        finally:
            driver.terminate()


@pytest.mark.parametrize(
    ("locator", "expected_id"),
    [
        ("pos=2,11", "r2c11"),
        ("id:r2c11", "r2c11"),
        ("field=CODE", "r2c11"),
        ("label=CODE", "r2c11"),
        ("//field[@row='2' and @col='11']", "r2c11"),
    ],
)
def test_model_wraparound_cp1047_and_locators(locator: str, expected_id: str) -> None:
    import ebcdic as _ebcdic  # noqa: F401 - ensure cp1047 codec is registered

    rows, cols = 2, 20
    size = rows * cols
    fa = bytearray(size)
    dc = bytearray(size)
    zeros = bytes(size)
    fa[0] = 0xE0  # protected
    dc[1:7] = "HEAD  ".encode("cp1047")
    fa[20] = 0xE0
    dc[21:26] = "CODE:".encode("cp1047")
    fa[29] = 0xC0  # unprotected at row 2 col 10 -> data starts row 2 col 11, wraps to col 20
    dc[30:35] = "[AB] ".encode("cp1047")
    fa[38] = 0xE0  # protected wraps across row 2 end back to row 1 col 1
    dc[39] = ord("Z".encode("cp1047"))
    dc[0] = 0x00

    screen = Screen3270.from_planes(
        rows, cols, 30, False, bytes(fa), bytes(dc), zeros, zeros, zeros, encoding="cp1047"
    )
    matches = screen.locate(locator)
    assert len(matches) == 1
    assert matches[0].id == expected_id
    assert matches[0].text == "[AB]"
    assert screen.field_by_id("r2c20") is not None
    assert screen.field_by_id("r2c20").length == 1  # wrapped single cell at buffer end


def test_model_invalid_pos_raises_e0205() -> None:
    zeros = bytes(24 * 80)
    screen = Screen3270.from_planes(24, 80, 0, False, zeros, zeros, zeros, zeros, zeros)
    with pytest.raises(OpticsError) as exc_info:
        screen.locate("pos=99,99")
    assert exc_info.value.code == Code.E0205


def test_screen_assert_elements_line_xpath_and_tls_endpoint_helpers() -> None:
    with MockTn3270Server(tn3270e=True) as server:
        driver, screen_src = _new_driver(server.url)
        try:
            driver.launch_app()
            screen_src.assert_elements(["FIRST NATIONAL BANK"], timeout=1, rule="any")
            with pytest.raises(ElementNotFound):
                screen_src.assert_elements(["NEVER_APPEARS"], timeout=0, rule="all")
            line_field = screen_src.locate("//line[@row='1']")
            assert line_field is not None
            assert "FIRST NATIONAL BANK" in line_field.text
            assert screen_src.locate("text=BANKING SYSTEM") is not None
            assert driver.is_element_enabled(screen_src.locate("label=USERID")) is True
            assert driver.is_element_enabled(line_field) is False
        finally:
            driver.terminate()

    assert _parse_endpoint("tn3270s://zos.example.com", Tn3270Capabilities()) == ("zos.example.com", 992, True)
    assert _parse_endpoint(None, Tn3270Capabilities(host="zos.example.com")) == ("zos.example.com", 23, False)
    assert _build_ssl_context(ConnectionSpec(host="zos.example.com", port=992, use_tls=True, verify_tls=True)).check_hostname is True
    assert _build_ssl_context(ConnectionSpec(host="zos.example.com", port=992, use_tls=True, verify_tls=False)).check_hostname is False


def test_can_locate_interactive_locs_id_prefix_and_lu_name_idempotent() -> None:
    with MockTn3270Server(tn3270e=True) as server:
        driver, screen_src = _new_driver(server.url, extra_caps={"lu_name": "LU001"})
        try:
            first_label = driver.launch_app()
            first_transport = driver._transport
            assert first_label == "LU001"
            assert driver.launch_app() == "LU001"
            assert driver._transport is first_transport

            assert screen_src.can_locate("//field[@label='USERID']") is True
            userid = screen_src.locate("//field[@label='USERID']")
            assert userid is not None
            assert userid.id == "r8c25"

            for row in screen_src.get_interactive_elements(compact=True):
                assert screen_src.can_locate(row["loc"]) is True
                assert screen_src.locate(row["loc"]) is not None

            resolved_id = utils.resolve_locator("id:r8c25")
            assert screen_src.can_locate(resolved_id) is True
            assert screen_src.locate(resolved_id) is not None
            assert first_transport is not None
            first_transport.close()
            first_transport.close()
        finally:
            driver.terminate()


def test_pfkey_legend_and_region_wire_e2e() -> None:
    with MockTn3270Server(tn3270e=True) as server:
        driver, screen_src = _new_driver(server.url)
        try:
            driver.launch_app()
            driver.enter_text_element(screen_src.locate("label=USERID"), "IBMUSER")
            driver.enter_text_element(screen_src.locate("label=PASSWORD"), "SYS1")
            driver.press_keycode("ENTER")

            header_region = screen_src.locate("region=1,29,1,45")
            assert header_region is not None
            assert header_region.text == "SIMBANK MAIN MENU"

            exit_key = screen_src.locate("key=Exit")
            assert exit_key is not None
            driver.press_element(exit_key)
            screen_src.assert_elements(["GOODBYE"], timeout=5, rule="any")
        finally:
            driver.terminate()


def test_popup_key_dismisses_broadcast_screen_e2e(tmp_path: Path) -> None:
    project_dir = tmp_path / "popup_project"
    with MockTn3270Server(tn3270e=True, broadcast_on_logon=True) as server:
        _write_project(project_dir, server.url)
        config_path = project_dir / "config.yaml"
        config_path.write_text(
            config_path.read_text(encoding="utf-8")
            + "\n"
            + "\n".join([
                "popup_rules:",
                "  - name: Broadcast",
                "    detect:",
                "      text_contains:",
                "        - BROADCAST MESSAGE",
                "    action:",
                "      type: key",
                "      target: ENTER",
                "    then: retry_step",
            ]),
            encoding="utf-8",
        )
        passed = run_project(str(project_dir), use_printer=False)

    assert passed is True
