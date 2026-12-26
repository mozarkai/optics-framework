"""End-to-end and domain-contract tests for the pure-Python TN3270E driver."""

from __future__ import annotations

from pathlib import Path
import socket
import threading
import time
import xml.etree.ElementTree as ET

import numpy as np
import pytest

from optics_framework.common import screen_snapshot, utils
from optics_framework.common.config_handler import Config, ConfigHandler, DependencyConfig
from optics_framework.common.error import Code, ElementNotFound, NotActed, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.engines.drivers.tn3270 import Tn3270
from optics_framework.engines.drivers.tn3270_model import CRT_BG_BGR, PFKey, Screen3270
from optics_framework.engines.drivers.tn3270_transport import ConnectionSpec, Tn3270SessionLost, TnzTransport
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
            assert exc_over.value.code == Code.E0403

            with pytest.raises(OpticsError) as exc_bad_char:
                driver.enter_text_element(userid_field, "BAD🚀")
            assert exc_bad_char.value.code == Code.E0403
            assert driver.get_text_element(screen_src.locate("label=USERID")) == ""

            pw_field = screen_src.locate("label=PASSWORD")
            driver.enter_text_element(userid_field, "IBMUSER")
            driver.enter_text_element(pw_field, "SYS1")
            driver.press_keycode("ENTER")

            # Navigation keys & PFKey repeat on live screen
            exit_key = screen_src.locate("key=Exit")
            assert isinstance(exit_key, PFKey)
            driver.press_element(PFKey(key="PF1", label="Inquiry", row=24, col=10, end_col=19), repeat=1)
            screen_src.assert_elements(["ACCOUNT BALANCE INQUIRY"], timeout=5, rule="any")
            driver.press_keycode("BACK")
            screen_src.assert_elements(["SIMBANK MAIN MENU"], timeout=5, rule="any")

            opt_field = screen_src.locate("label=OPTION")
            assert opt_field is not None
            driver.enter_text_element(opt_field, "DROP")
            with pytest.raises(OpticsError) as exc_drop:
                driver.press_keycode("ENTER")
            assert exc_drop.value.code == Code.E0106
        finally:
            driver.terminate()


def test_model_wraparound_cp1047_and_locators() -> None:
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
    matches = screen.locate("pos=2,11")
    assert len(matches) == 1
    assert matches[0].id == "r2c11"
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


def test_can_locate_interactive_locs_id_prefix_and_lu_name_idempotent() -> None:
    with MockTn3270Server(tn3270e=True) as server:
        driver, screen_src = _new_driver(server.url, extra_caps={"lu_name": "LU001"})
        try:
            first_label = driver.launch_app()
            assert first_label == "LU001"
            assert driver.launch_app() == "LU001"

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
        finally:
            driver.terminate()


def test_text_locator_finds_a_phrase_that_spans_two_fields_e2e() -> None:
    with MockTn3270Server(tn3270e=True) as server:
        driver, screen_src = _new_driver(server.url)
        try:
            driver.launch_app()
            driver.enter_text_element(screen_src.locate("label=USERID"), "IBMUSER")
            driver.enter_text_element(screen_src.locate("label=PASSWORD"), "SYS1")
            driver.press_keycode("ENTER")
            driver.press_keycode("PF1")
            driver.enter_text_element(screen_src.locate("field=ACCOUNT NUMBER"), "1001")
            driver.press_keycode("ENTER")

            screen_src.assert_elements(["BALANCE:       1250.00"], timeout=5, rule="all")
            phrase = screen_src.locate("balance: 1250.00")
            assert phrase is not None
            assert phrase.text == "BALANCE:        1250.00"
            assert (phrase.row, phrase.col) == (9, 11)
            assert screen_src.locate("BALANCE: 9999.99") is None
        finally:
            driver.terminate()


_LOGON_SCREEN = ("Assert Presence,FIRST NATIONAL BANK,10",)
_LOGON_ERROR = ("Enter Text,label=USERID,WRONG", "Press Keycode,ENTER", "Assert Presence,INVALID USERID OR PASSWORD,10")
_MENU = (
    "Enter Text,label=USERID,IBMUSER", "Enter Text,label=PASSWORD,@:SYS1", "Press Keycode,ENTER",
    "Assert Presence,SIMBANK MAIN MENU,10",
)
_INQUIRY = (*_MENU, "Press Keycode,PF1", "Assert Presence,ACCOUNT BALANCE INQUIRY,10")
_BALANCE = (*_INQUIRY, "Enter Text,field=ACCOUNT NUMBER,1001", "Press Keycode,ENTER", "Assert Presence,1250.00,10")


@pytest.mark.parametrize(("steps", "passes"), [
    pytest.param((*_LOGON_ERROR, "Assert Presence,INVALID,1"), True, id="a-word-of-a-field"),
    pytest.param((*_BALANCE, "Assert Presence,BALANCE: 1250.00,1"), True, id="a-phrase-across-two-fields"),
    pytest.param(
        (*_INQUIRY, "Press Element,key=Main", "Assert Presence,SIMBANK MAIN MENU,10"), True, id="a-word-of-a-pf-key-label"
    ),
    pytest.param((*_LOGON_ERROR, "Assert Presence,VALID,1"), False, id="valid-in-invalid"),
    pytest.param((*_LOGON_SCREEN, "Assert Presence,MAIN,1"), False, id="main-in-mainframe"),
    pytest.param((*_BALANCE, "Assert Presence,BALANCE: 125,1"), False, id="125-in-1250-across-two-fields"),
    pytest.param((*_MENU, "Press Element,key=Inq"), False, id="inq-in-the-inquiry-key"),
    pytest.param(("Enter Text,label=USERID,ALICE", "Assert Presence,value=LIC,1"), False, id="lic-in-alice"),
])
def test_text_key_and_value_locators_match_whole_words_only(tmp_path: Path, steps: tuple[str, ...], passes: bool) -> None:
    with MockTn3270Server(tn3270e=True) as server:
        files = {
            "config.yaml": "\n".join([
                "driver_sources:",
                "  - tn3270:",
                "      enabled: true",
                f"      url: {server.url}",
                "      capabilities:",
                "        settle_quiet_ms: 40",
                "elements_sources:",
                "  - tn3270_screen:",
                "      enabled: true",
            ]),
            "test_cases/test_cases.csv": "test_case,test_step\nSuite Setup,Sign On\nWords,Journey\nSuite Teardown,Sign Off\n",
            "modules/modules.csv": "module_name,module_step,param_1,param_2\nSign On,Launch App\n"
            + "".join(f"Journey,{step}\n" for step in steps)
            + "Sign Off,Close And Terminate App\n",
        }
        for name, content in files.items():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text(content, encoding="utf-8")
        assert run_project(str(tmp_path), use_printer=False) is passes


def test_unlock_timeout_unformatted_erase_numeric_and_endpoint_key(tmp_path: Path) -> None:
    # Real TnzTransport unlock-timeout raises E0405 (non-retryable) and cleans up cleanly.
    with MockTn3270Server(tn3270e=True) as server:
        driver, screen_src = _new_driver(server.url, extra_caps={"aid_timeout_ms": 500})
        try:
            driver.launch_app()
            transport = driver._transport
            assert isinstance(transport, TnzTransport)
            transport._tnz.pwait = True
            with pytest.raises(OpticsError) as unlock_err:
                driver.press_keycode("ENTER")
            assert unlock_err.value.code == Code.E0405
            assert "aid_timeout_ms" in (unlock_err.value.hint or "")
            transport._tnz.pwait = False

            # Direct cursor on protected heading refuses enter_text with E0405.
            driver.press_element(screen_src.locate("FIRST NATIONAL BANK"))
            with pytest.raises(OpticsError) as prot_err:
                driver.enter_text("NOPE")
            assert prot_err.value.code == Code.E0405

            # Simulate an unformatted screen: erase_eof clears only current row, not the entire buffer.
            tnz_client = transport._tnz
            saved_fa = bytearray(tnz_client.plane_fa)
            saved_dc = bytearray(tnz_client.plane_dc)
            try:
                tnz_client.plane_fa[:] = b"\x00" * tnz_client.buffer_size
                enc = "AB".encode("cp037")
                tnz_client.plane_dc[0:2] = enc
                tnz_client.plane_dc[80:82] = enc
                transport._run(lambda: tnz_client.set_cursor_position(1, 1))
                transport.erase_eof()
                assert bytes(tnz_client.plane_dc[0:2]) == b"\x00\x00"
                assert bytes(tnz_client.plane_dc[80:82]) == enc
            finally:
                tnz_client.plane_fa[:] = saved_fa
                tnz_client.plane_dc[:] = saved_dc
                driver._bump()

            # Numeric-flagged field allows slashes/punctuation (host validates; no spurious E0403).
            trunc_driver, trunc_src = _new_driver(server.url, extra_caps={"strict_overflow": False})
            try:
                trunc_driver.launch_app()
                tnz_auto = trunc_driver._transport._tnz  # type: ignore[union-attr]
                split_fa = bytearray(tnz_auto.buffer_size)
                split_dc = bytearray(tnz_auto.buffer_size)
                split_fa[0] = 0xE0  # row 1 col 1 protected label
                split_dc[1:6] = "DATE:".encode("cp037")
                split_fa[6] = 0xD0  # col 7 unprot+num MM (len 2 at cols 8..9)
                split_fa[9] = 0xD0  # col 10 unprot+num DD (len 2 at cols 11..12)
                split_fa[12] = 0xE0  # col 13 protected barrier
                split_dc[13:17] = "STOP".encode("cp037")
                tnz_auto.plane_fa[:] = split_fa
                tnz_auto.plane_dc[:] = split_dc
                trunc_driver._bump()

                mm_field = trunc_src.locate("id:r1c8")
                dd_field = trunc_src.locate("id:r1c11")
                assert mm_field is not None
                assert mm_field.numeric is True
                assert dd_field is not None

                # Item 3: ATTRB=(UNPROT,NUM) accepts "/" without client-side E0403 rejection.
                trunc_driver.enter_text_element(mm_field, "1/")
                assert trunc_src.locate("id:r1c8").text.strip() == "1/"

                # Item 1: strict_overflow=False flows across split auto-skip fields via enter_text_element,
                # and stops cleanly at the protected STOP field.
                trunc_driver.enter_text_element(mm_field, "120599")
                assert trunc_src.locate("id:r1c8").text.strip() == "12"
                assert trunc_src.locate("id:r1c11").text.strip() == "05"
                assert trunc_src.locate("STOP") is not None

                # Item 2: keyboard enter_text also honors strict_overflow=False.
                trunc_driver.press_element(mm_field)
                trunc_driver.clear_text()
                trunc_driver.press_element(dd_field)
                trunc_driver.clear_text()
                trunc_driver.press_element(mm_field)
                trunc_driver.enter_text("0704")
                assert trunc_src.locate("id:r1c8").text.strip() == "07"
                assert trunc_src.locate("id:r1c11").text.strip() == "04"
            finally:
                trunc_driver.terminate()

            # Item 5: DNS-pinned transport connects via connect_host even when host does not resolve.
            pinned_transport = TnzTransport(
                ConnectionSpec(host="pinned.invalid", connect_host="127.0.0.1", port=server.port, settle_quiet_s=0.03)
            )
            try:
                pinned_transport.connect()
                assert pinned_transport.is_connected() is True
            finally:
                pinned_transport.close()
        finally:
            driver.terminate()


def test_tls_and_mtls_wire_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import datetime as dt
    import ipaddress
    import ssl
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    now = dt.datetime.now(dt.timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "OpticsTestCA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                     data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                     crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    def _issue(cn: str, san: list[x509.GeneralName] | None = None):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
            .issuer_name(ca_name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            # Python 3.13 verifies strictly (VERIFY_X509_STRICT): key identifiers here, and key usage on the CA.
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        )
        if san:
            builder = builder.add_extension(x509.SubjectAlternativeName(san), critical=False)
        return key, builder.sign(ca_key, hashes.SHA256())

    srv_key, srv_cert = _issue("127.0.0.1", [x509.IPAddress(ipaddress.ip_address("127.0.0.1")), x509.DNSName("localhost")])
    cli_key, cli_cert = _issue("tn3270-client")

    certs = tmp_path / "certs"
    certs.mkdir()
    ca_path = certs / "ca.pem"
    srv_cert_path, srv_key_path = certs / "srv.pem", certs / "srv.key"
    cli_cert_path, cli_key_path = certs / "cli.pem", certs / "cli.key"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    srv_cert_path.write_bytes(srv_cert.public_bytes(serialization.Encoding.PEM))
    srv_key_path.write_bytes(srv_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    cli_cert_path.write_bytes(cli_cert.public_bytes(serialization.Encoding.PEM))
    key_pass = "mtls-pass-987"
    cli_key_path.write_bytes(
        cli_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(key_pass.encode("utf-8")),
        )
    )

    srv_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ssl.load_cert_chain(certfile=str(srv_cert_path), keyfile=str(srv_key_path))
    srv_ssl.load_verify_locations(cafile=str(ca_path))
    srv_ssl.verify_mode = ssl.CERT_REQUIRED

    monkeypatch.setenv("TN3270_KEY_PASS", key_pass)
    with MockTn3270Server(tn3270e=True, ssl_context=srv_ssl) as server:
        # Untrusted/missing CA must fail handshake when verify_tls=True.
        bad_driver, _ = _new_driver(server.url, extra_caps={"verify_tls": True, "connect_timeout_ms": 2000})
        try:
            with pytest.raises(OpticsError) as tls_err:
                bad_driver.launch_app()
            assert tls_err.value.code == Code.E0102
        finally:
            bad_driver.terminate()

        # Relative paths against project_path + env-expanded client_key_password connect cleanly over mTLS.
        cfg = Config(
            driver_sources=[{
                "tn3270": DependencyConfig(
                    enabled=True,
                    url=server.url,
                    capabilities={
                        "verify_tls": True,
                        "ca_cert": "certs/ca.pem",
                        "client_cert": "certs/cli.pem",
                        "client_key": "certs/cli.key",
                        "client_key_password": "${TN3270_KEY_PASS}",
                        "settle_quiet_ms": 30,
                    },
                )
            }],
            elements_sources=[{"tn3270_screen": DependencyConfig(enabled=True)}],
            project_path=str(tmp_path),
        )
        sdk = EventSDK(ConfigHandler(cfg))
        good_driver = Tn3270({"url": server.url, "capabilities": cfg.driver_sources[0]["tn3270"].capabilities}, event_sdk=sdk)
        good_src = Tn3270Screen(driver=good_driver)
        try:
            good_driver.launch_app()
            good_src.assert_elements(["FIRST NATIONAL BANK"], timeout=5, rule="any")
        finally:
            good_driver.terminate()

        # TLS DNS pinning connects TCP to connect_host while verifying server_hostname against cert SAN.
        tls_pinned = TnzTransport(
            ConnectionSpec(
                host="localhost",
                connect_host="127.0.0.1",
                port=server.port,
                use_tls=True,
                verify_tls=True,
                ca_cert=str(ca_path),
                client_cert=str(cli_cert_path),
                client_key=str(cli_key_path),
                client_key_password=key_pass,
                settle_quiet_s=0.03,
            )
        )
        try:
            tls_pinned.connect()
            assert tls_pinned.is_connected() is True
        finally:
            tls_pinned.close()


def test_a_line_of_an_unformatted_screen_is_read_only_while_its_field_takes_text() -> None:
    with MockTn3270Server(tn3270e=True) as server:
        driver, screen_src = _new_driver(server.url)
        try:
            driver.launch_app()
            tnz_client = driver._transport._tnz  # type: ignore[union-attr]
            tnz_client.plane_fa[:] = b"\x00" * tnz_client.buffer_size
            tnz_client.plane_dc[:] = b"\x40" * tnz_client.buffer_size
            tnz_client.plane_dc[0:5] = "HELLO".encode("cp037")
            driver._bump()

            line = screen_src.locate("//line[@row='1']")
            assert (line.protected, line.text) == (True, "HELLO")
            for write in (lambda: driver.enter_text_element(line, "NOPE"), lambda: driver.clear_text_element(line)):
                with pytest.raises(OpticsError) as refused:
                    write()
                assert refused.value.code == Code.E0405
            assert screen_src.locate("//line[@row='1']").text == "HELLO"

            driver.enter_text_element(screen_src.locate("//field[@id='line1']"), "WORLD")
            assert screen_src.locate("//line[@row='1']").text.startswith("WORLD")
        finally:
            driver.terminate()


@pytest.mark.parametrize("write", [
    pytest.param(lambda driver, field: driver.enter_text_element(field, "HELLO"), id="enter_text_element"),
    pytest.param(lambda driver, field: (driver.press_element(field), driver.enter_text("HELLO")), id="enter_text"),
])
def test_typing_on_a_screen_with_no_fields_keeps_it_without_fields(write) -> None:
    """tnz sets the MDT bit at plane_fa[-1] when the cursor has no field, which turns the last cell into one."""
    with MockTn3270Server() as server:
        driver, screen_src = _new_driver(server.url)
        try:
            driver.launch_app()
            driver.press_keycode("CLEAR")
            assert 'formatted="false"' in screen_src.get_page_source()[0]

            write(driver, screen_src.locate("//field[@id='line1']"))

            planes = driver._transport.read_planes()  # type: ignore[union-attr]
            assert not any(planes.plane_fa)
            assert screen_src.locate("//line[@row='1']").text.startswith("HELLO")
        finally:
            driver.terminate()


def _moved_down_a_row(fa: bytes, cols: int) -> bytes:
    return fa[-cols:] + fa[:-cols]


@pytest.mark.parametrize("replacement", [
    pytest.param(_moved_down_a_row, id="the field moved"),
    pytest.param(lambda fa, cols: b"\xe0" + bytes(len(fa) - 1), id="a protected broadcast"),
    pytest.param(lambda fa, cols: bytes(len(fa)), id="a screen with no fields"),
])
def test_a_write_waits_out_a_locked_keyboard_and_refuses_the_screen_the_host_sent_instead(replacement) -> None:
    with MockTn3270Server() as server:
        driver, screen_src = _new_driver(server.url)
        try:
            driver.launch_app()
            password = screen_src.locate("label=PASSWORD")
            client = driver._transport._tnz  # type: ignore[union-attr]
            fa = replacement(bytes(client.plane_fa), client.maxcol)

            def host_answers() -> None:
                client.plane_fa[:] = fa
                client.pwait = False

            client.pwait = True
            answer = threading.Timer(0.2, host_answers)
            answer.start()
            try:
                with pytest.raises(NotActed):
                    driver.enter_text_element(password, "SYS1")
            finally:
                answer.join()
            assert "SYS1".encode("cp037") not in bytes(client.plane_dc)
        finally:
            driver.terminate()


def test_a_write_lands_once_the_keyboard_unlocks_on_the_same_screen() -> None:
    with MockTn3270Server() as server:
        driver, screen_src = _new_driver(server.url)
        try:
            driver.launch_app()
            user = screen_src.locate("label=USERID")
            client = driver._transport._tnz  # type: ignore[union-attr]
            client.pwait = True
            answer = threading.Timer(0.2, lambda: setattr(client, "pwait", False))
            answer.start()
            driver.enter_text_element(user, "ALICE")
            answer.join()
            assert driver.get_text_element(screen_src.locate("label=USERID")).startswith("ALICE")
        finally:
            driver.terminate()


def test_closing_the_transport_ends_a_connect_to_a_host_that_never_answers() -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        transport = TnzTransport(ConnectionSpec(host="127.0.0.1", port=listener.getsockname()[1], connect_timeout_s=30))
        failed: list[BaseException] = []

        def connect() -> None:
            try:
                transport.connect()
            except BaseException as exc:  # noqa: BLE001 - the test reads what the connect ended with
                failed.append(exc)

        connecting = threading.Thread(target=connect, daemon=True)
        connecting.start()
        host, _ = listener.accept()  # the host takes the connection and never sends a screen
        with host:
            started = time.monotonic()
            transport.close()
            closed_in = time.monotonic() - started
            connecting.join(timeout=5)
    assert closed_in < 2
    assert not connecting.is_alive()
    assert [type(exc) for exc in failed] == [Tn3270SessionLost]
