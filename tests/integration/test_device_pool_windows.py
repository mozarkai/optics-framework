"""optics execute --on on Windows, where a stop could not end a device with its report: it is refused."""
import sys

import pytest

from tests.integration.test_device_pool import SHOP, _devices, _project

pytestmark = [pytest.mark.black_box,
              pytest.mark.skipif(sys.platform != "win32", reason="the refusal is for Windows only")]


def test_a_pool_run_on_windows_is_refused_before_any_device_starts(tmp_path, cli):
    result = cli("execute", str(_project(tmp_path, _devices("PH1", "PH2"), SHOP)), "--on", "PH1", "PH2")
    shown = " ".join(result.stderr.replace("│", " ").split())
    assert (result.returncode, "--on does not run on Windows yet" in shown, list(tmp_path.glob("execution_output/*"))) == (1, True, [])
