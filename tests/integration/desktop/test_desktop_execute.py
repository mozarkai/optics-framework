"""The optics CLI on a desktop project: init, configure, doctor and execute."""

import re
from pathlib import Path

import pytest

from optics_framework.helper import doctor
from optics_framework.helper.project_config import (
    render_project_config,
    write_project_config,
)
from tests.integration.desktop.support import driver_config, junit, run_optics, runs, started_fresh, write_project

pytestmark = pytest.mark.black_box

# What the driver of each Host tells about its ready desktop session; the driver of a Windows Host tells nothing.
_HOST_SESSIONS = {"Linux": r"Linux, (x11|wayland) session, at \S+: ready \(sessionBus, accessibilityBus, .+\)",
                  "Mac": r"Mac, at \S+: ready \(accessibility, screenRecording\)(; background: .+)?"}


def _configured_sample(tmp_path, host, desktop):
    made = run_optics("init", "notes", "--path", str(tmp_path), "--template", "mac_local")
    assert made.returncode == 0, made.stdout + made.stderr
    folder = str(tmp_path / "notes")
    write_project_config(folder, started_fresh(render_project_config(
        {"platform": "desktop", "platform_name": desktop.platform, "app": desktop.editor, "appium_url": host})))
    return folder


def test_the_desktop_sample_runs_once_configured(tmp_path, host, desktop):
    folder = _configured_sample(tmp_path, host, desktop)

    assert [r for r in doctor.validate_project(folder) if r.status == "fail"] == []
    told = [row.detail for _, rows in doctor.diagnose(folder).sections for row in rows if row.name == "desktop host"]
    session = _HOST_SESSIONS.get(desktop.platform)
    assert len(told) == bool(session), told
    assert not session or re.fullmatch(session, told[0]), told
    checked = run_optics("doctor", folder, "--check")
    assert checked.returncode == 0, checked.stdout + checked.stderr
    ran = run_optics("execute", folder)
    assert ran.returncode == 0, ran.stdout + junit(Path(folder))
    assert not runs(host, desktop.editor_name)


def test_a_csv_suite_loops_branches_and_edits(tmp_path, host, desktop):
    folder = write_project(tmp_path, driver_config(host, desktop.editor), {
        "test_cases/test_cases.csv": "test_case,test_step\nNotes,Write\nNotes,Edit\nNotes,Close\n",
        "test_data/elements.csv": f"Element_Name,Element_ID\nEditor,{desktop.field}\n",
        "modules/modules.csv": "\n".join([
            "module_name,module_step,param_1,param_2,param_3,param_4,param_5",
            "Write,Launch App",
            "Write,Run Loop,Type Word,${word},one|two|three",
            "Write,Evaluate,${count},1 + 2",
            "Write,Condition,${count} == 3,Type Yes,Type No",
            "Write,Assert Text,${Editor},onetwothreeyes",
            "Write,Get Text,${Editor},store_as=typed",
            "Write,Assert Equality,${typed},onetwothreeyes",
            "Type Word,Enter Text,${Editor},${word}",
            "Type Yes,Enter Text,${Editor},yes",
            "Type No,Enter Text,${Editor},no",
            f"Edit,Press Keycode,{desktop.select_all}",
            "Edit,Enter Text Using Keyboard,<backspace>",
            "Edit,Enter Text,${Editor},again",
            f"Edit,Press Keycode,{desktop.find}",
            "Edit,Press Keycode,Escape",
            "Edit,Enter Text,${Editor},<backspace>",
            "Edit,Assert Text,${Editor},agai",
            "Edit,Enter Text,${Editor},n\\n",
            "Edit,Enter Text,${Editor},next",
            "Edit,Assert Text,${Editor},again\\nnext",
            "Close,Close And Terminate App",
        ]) + "\n",
    })

    ran = run_optics("execute", folder)
    assert ran.returncode == 0, ran.stdout + junit(tmp_path)
    assert not runs(host, desktop.editor_name)


def test_a_desktop_project_without_an_app_stops_with_e0104(tmp_path, host, desktop):
    config = driver_config(host, desktop.editor)
    del config["driver_sources"][0]["appium"]["capabilities"]["app"]
    folder = write_project(tmp_path, config, {
        "test_cases/test_cases.csv": "test_case,test_step\nNotes,Write\n",
        "modules/modules.csv": "module_name,module_step,param_1\nWrite,Launch App\n",
    })

    assert any(r.status == "fail" and "appName" in r.detail for r in doctor.validate_project(folder))
    ran = run_optics("execute", folder)
    assert ran.returncode != 0
    assert "E0104" in ran.stdout + ran.stderr + junit(tmp_path)
