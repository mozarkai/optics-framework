from __future__ import annotations

import io
import sys
from types import SimpleNamespace

import pytest
import yaml

from optics_framework.engines.vision_models import ocr_models
from optics_framework.helper import cli, doctor, execute, quickstart
from tests.conftest import set_home


def _enabled_sources(config: dict, section: str) -> list[str]:
    return [
        name
        for entry in config.get(section) or []
        if isinstance(entry, dict)
        for name, cfg in entry.items()
        if isinstance(cfg, dict) and cfg.get("enabled") is True
    ]


def _enabled_drivers(config: dict) -> list[str]:
    return _enabled_sources(config, "driver_sources")


def _run_cli(monkeypatch, argv: list[str], *, stdin_text: str = "") -> None:
    monkeypatch.setattr(cli.sys, "argv", ["optics", *argv])
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(stdin_text))
    cli.main()


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    monkeypatch.delenv("OPTICS_HOME", raising=False)
    monkeypatch.setattr(cli.updates, "refresh_in_background", lambda *_: None)
    monkeypatch.setattr(cli.updates, "notice_lines", list)
    return tmp_path


@pytest.fixture
def stub_side_effects(monkeypatch):
    """Stub engine installation, doctor and execution, returning recorded calls."""
    calls: dict[str, list] = {"install": [], "run": []}
    ready = {"value": False}
    install_result = {"value": (True, "Engine packages installed.")}

    def fake_install(requests):
        calls["install"].append([req.engine.extra for req in requests])
        return install_result["value"]

    def fake_diagnose(project_path):
        return SimpleNamespace(ready=ready["value"], project_path=project_path)

    def fake_run(project_path):
        calls["run"].append(project_path)
        return True

    monkeypatch.setattr(quickstart, "install_extras", fake_install)
    monkeypatch.setattr(doctor, "diagnose", fake_diagnose)
    monkeypatch.setattr(doctor, "print_diagnosis", lambda *_: None)
    monkeypatch.setattr(execute, "run_project", fake_run)
    return SimpleNamespace(calls=calls, ready=ready, install_result=install_result)


class TestQuickstartNonInteractive:
    def test_bare_yes_accepts_all_defaults_without_stdin(self, tmp_path, monkeypatch, stub_side_effects):
        monkeypatch.chdir(tmp_path)
        _run_cli(monkeypatch, ["quickstart", "--yes"])

        project = tmp_path / "my-optics-project"
        config = yaml.safe_load((project / "config.yaml").read_text(encoding="utf-8"))
        assert _enabled_drivers(config) == ["appium"]
        appium = next(item["appium"] for item in config["driver_sources"] if "appium" in item)
        assert appium["capabilities"]["appPackage"] == "com.android.settings"
        assert appium["capabilities"]["appActivity"] == ".Settings"
        assert (project / "test_cases").is_dir()
        assert stub_side_effects.calls["install"] == [["appium"]]
        assert stub_side_effects.calls["run"] == []

    @pytest.mark.parametrize(
        ("platform", "expected_driver", "expected_install", "expected_cap_key"),
        [
            ("web", "playwright", ["selenium", "playwright"], None),
            ("web-playwright", "playwright", ["playwright"], None),
            ("web-chrome", "chrome", None, None),
            ("web-selenium", "selenium", ["selenium"], None),
            ("ios", "appium", ["appium"], "bundleId"),
            ("desktop", "appium", ["appium"], "automationName"),
            ("bluetooth", "ble", ["ble"], "frame"),
            ("mainframe", "tn3270", ["tn3270"], "model"),
        ],
    )
    def test_platform_flag_scaffolds_matching_driver_config(
        self, tmp_path, monkeypatch, stub_side_effects,
        platform, expected_driver, expected_install, expected_cap_key,
    ):
        _run_cli(
            monkeypatch,
            ["quickstart", "--yes", "--platform", platform, "--name", f"proj-{platform}", "--path", str(tmp_path)],
        )

        project = tmp_path / f"proj-{platform}"
        config = yaml.safe_load((project / "config.yaml").read_text(encoding="utf-8"))
        assert _enabled_drivers(config) == [expected_driver]
        if expected_install is None:
            assert stub_side_effects.calls["install"] == []
        else:
            assert stub_side_effects.calls["install"][0] == expected_install
        if expected_cap_key is not None:
            entry = next(item[expected_driver] for item in config["driver_sources"] if expected_driver in item)
            assert expected_cap_key in entry["capabilities"]

    @pytest.mark.parametrize(
        ("platform", "expected_driver", "expected_cap_key"),
        [
            ("web", "playwright", "browser"),
            ("web-chrome", "chrome", None),
            ("android", "appium", "appPackage"),
            ("ios", "appium", "bundleId"),
            ("desktop", "appium", "automationName"),
            ("bluetooth", "ble", "frame"),
            ("mainframe", "tn3270", "model"),
        ],
    )
    def test_template_blank_creates_empty_skeleton_with_platform_defaults(
        self, tmp_path, monkeypatch, stub_side_effects, platform, expected_driver, expected_cap_key,
    ):
        _run_cli(
            monkeypatch,
            ["quickstart", "--yes", "--platform", platform, "--template", "blank", "--name", f"clean-{platform}", "--path", str(tmp_path)],
        )

        project = tmp_path / f"clean-{platform}"
        config = yaml.safe_load((project / "config.yaml").read_text(encoding="utf-8"))
        assert _enabled_drivers(config) == [expected_driver]
        entry = next(item[expected_driver] for item in config["driver_sources"] if expected_driver in item)
        if expected_cap_key is not None:
            assert expected_cap_key in entry["capabilities"]
        assert (project / "test_cases" / "test_cases.csv").read_text(encoding="utf-8").strip() == "test_case,test_step"
        assert (project / "modules" / "modules.csv").is_file()

    def test_template_without_platform_infers_matching_domain(self, tmp_path, monkeypatch, stub_side_effects):
        _run_cli(
            monkeypatch,
            ["quickstart", "--yes", "--template", "browser", "--name", "web-demo", "--path", str(tmp_path)],
        )

        project = tmp_path / "web-demo"
        config = yaml.safe_load((project / "config.yaml").read_text(encoding="utf-8"))
        assert _enabled_drivers(config) == ["playwright"]
        assert stub_side_effects.calls["install"] == [["playwright"]]

    @pytest.mark.parametrize(
        ("template", "expected_snippet"),
        [
            ("lg_tv", "webOS"),
            ("mobile_web", "browserName: Chrome"),
        ],
    )
    def test_specialized_templates_keep_shipped_config_under_yes(
        self, tmp_path, monkeypatch, stub_side_effects, template, expected_snippet,
    ):
        _run_cli(
            monkeypatch,
            ["quickstart", "--yes", "--platform", "mobile", "--template", template, "--name", f"demo-{template}", "--path", str(tmp_path)],
        )

        config_text = (tmp_path / f"demo-{template}" / "config.yaml").read_text(encoding="utf-8")
        assert expected_snippet in config_text

    def test_domain_platform_with_ios_template_uses_ios_defaults(self, tmp_path, monkeypatch, stub_side_effects):
        _run_cli(
            monkeypatch,
            ["quickstart", "--yes", "--platform", "mobile", "--template", "ios", "--name", "ios-demo", "--path", str(tmp_path)],
        )

        config = yaml.safe_load((tmp_path / "ios-demo" / "config.yaml").read_text(encoding="utf-8"))
        appium = next(item["appium"] for item in config["driver_sources"] if "appium" in item)
        assert appium["capabilities"]["automationName"] == "XCUITest"
        assert "bundleId" in appium["capabilities"]

    @pytest.mark.parametrize(
        ("host_platform", "expected_platform_name", "expected_app"),
        [
            ("darwin", "Mac", "com.apple.TextEdit"),
            ("win32", "Windows", "notepad.exe"),
            ("linux", "Linux", "gedit"),
        ],
    )
    def test_desktop_defaults_match_host_os_when_no_template_requested(
        self, tmp_path, monkeypatch, stub_side_effects,
        host_platform, expected_platform_name, expected_app,
    ):
        monkeypatch.setattr(sys, "platform", host_platform)
        _run_cli(
            monkeypatch,
            ["quickstart", "--yes", "--platform", "desktop", "--name", f"desk-{host_platform}", "--path", str(tmp_path)],
        )

        config = yaml.safe_load((tmp_path / f"desk-{host_platform}" / "config.yaml").read_text(encoding="utf-8"))
        appium = next(item["appium"] for item in config["driver_sources"] if "appium" in item)
        assert appium["capabilities"]["platformName"] == expected_platform_name
        assert appium["capabilities"]["app"] == expected_app

    def test_explicit_desktop_template_keeps_shipped_config_on_any_os(
        self, tmp_path, monkeypatch, stub_side_effects,
    ):
        monkeypatch.setattr(sys, "platform", "linux")
        _run_cli(
            monkeypatch,
            [
                "quickstart", "--yes", "--platform", "desktop", "--template", "windows_cloud",
                "--name", "win-cloud", "--path", str(tmp_path),
            ],
        )

        config = yaml.safe_load((tmp_path / "win-cloud" / "config.yaml").read_text(encoding="utf-8"))
        appium = next(item["appium"] for item in config["driver_sources"] if "appium" in item)
        assert appium["capabilities"]["platformName"] == "Windows"
        assert appium["capabilities"]["app"] == "calc.exe"

    @pytest.mark.parametrize(
        ("host_platform", "expected_ocr", "expected_extra"),
        [
            ("linux", "rapidocr", "rapidocr"),
            ("win32", "rapidocr", "rapidocr"),
            ("darwin", "apple_vision", "apple-vision"),
        ],
    )
    def test_bluetooth_keeps_sample_settings_and_installs_supported_ocr(
        self, tmp_path, monkeypatch, stub_side_effects,
        host_platform, expected_ocr, expected_extra,
    ):
        monkeypatch.setattr(sys, "platform", host_platform)
        monkeypatch.setattr(ocr_models, "installed_local_engines", list)
        _run_cli(
            monkeypatch,
            ["quickstart", "--yes", "--platform", "bluetooth", "--name", f"ble-{host_platform}", "--path", str(tmp_path)],
        )

        config = yaml.safe_load((tmp_path / f"ble-{host_platform}" / "config.yaml").read_text(encoding="utf-8"))
        assert _enabled_drivers(config) == ["ble"]
        assert _enabled_sources(config, "elements_sources") == ["camera_screenshot"]
        assert _enabled_sources(config, "text_detection") == [expected_ocr]
        assert stub_side_effects.calls["install"] == [["ble"], [expected_extra]]

    def test_bluetooth_skips_ocr_install_when_supported_engine_is_already_installed(
        self, tmp_path, monkeypatch, stub_side_effects,
    ):
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(ocr_models, "installed_local_engines", lambda: ["rapidocr"])
        _run_cli(
            monkeypatch,
            ["quickstart", "--yes", "--platform", "bluetooth", "--name", "ble-ready", "--path", str(tmp_path)],
        )

        config = yaml.safe_load((tmp_path / "ble-ready" / "config.yaml").read_text(encoding="utf-8"))
        assert _enabled_sources(config, "text_detection") == ["rapidocr"]
        assert stub_side_effects.calls["install"] == [["ble"]]

    def test_cli_platform_choices_match_quickstart_platforms(self):
        assert cli._QUICKSTART_PLATFORMS == quickstart.PLATFORM_CHOICES

    def test_runs_first_test_automatically_when_doctor_reports_ready(self, tmp_path, monkeypatch, stub_side_effects):
        stub_side_effects.ready["value"] = True
        _run_cli(
            monkeypatch,
            ["quickstart", "--yes", "--platform", "web", "--name", "smoke", "--path", str(tmp_path)],
        )

        assert stub_side_effects.calls["run"] == [str(tmp_path / "smoke")]

    def test_failed_install_still_creates_project(self, tmp_path, monkeypatch, stub_side_effects):
        stub_side_effects.install_result["value"] = (False, "pip refused")
        _run_cli(
            monkeypatch,
            ["quickstart", "--yes", "--platform", "web", "--name", "offline", "--path", str(tmp_path)],
        )

        assert (tmp_path / "offline" / "config.yaml").is_file()

    def test_existing_project_fails_fast_without_overwriting_or_installing(
        self, tmp_path, monkeypatch, stub_side_effects, capsys,
    ):
        existing = tmp_path / "taken"
        existing.mkdir()
        sentinel = existing / "keep.txt"
        sentinel.write_text("original", encoding="utf-8")

        argv = ["quickstart", "--yes", "--platform", "web", "--name", "taken", "--path", str(tmp_path)]
        with pytest.raises(SystemExit) as exc:
            _run_cli(monkeypatch, argv)

        assert exc.value.code == 3
        assert "already exists" in capsys.readouterr().err
        assert sentinel.read_text(encoding="utf-8") == "original"
        assert stub_side_effects.calls["install"] == []

    @pytest.mark.parametrize(
        ("extra_args", "expected_error"),
        [
            (["--yes", "--template", "nonexistent"], "not found"),
            (["--yes", "--platform", "web", "--template", "android"], "does not match"),
            (["--yes", "--platform", "android", "--template", "ios"], "does not match"),
            (["--yes", "--platform", "ios", "--template", "android"], "does not match"),
            (["--yes", "--platform", "ios", "--template", "lg_tv"], "does not match"),
            (["--yes", "--platform", "android", "--template", "samsung_tv"], "does not match"),
            (["--yes", "--platform", "ios", "--template", "mobile_web"], "does not match"),
            (["--yes", "--platform", "web-selenium", "--template", "electron"], "does not match"),
            (["--yes", "--platform", "web-selenium", "--template", "browser_profile"], "does not match"),
            (["--yes", "--platform", "web-selenium", "--template", "two_browsers"], "does not match"),
            (["--yes", "--platform", "web-chrome", "--template", "browser"], "does not match"),
            (["--yes", "--platform", "web-playwright", "--template", "browser_profile"], "does not match"),
            (["--yes", "--platform", "mainframe", "--template", "android"], "does not match"),
            (["--yes", "--name", "   "], "cannot be empty"),
        ],
    )
    def test_invalid_flags_exit_3_before_any_side_effects(
        self, tmp_path, monkeypatch, stub_side_effects, capsys, extra_args, expected_error,
    ):
        argv = ["quickstart", "--path", str(tmp_path), *extra_args]
        with pytest.raises(SystemExit) as exc:
            _run_cli(monkeypatch, argv)

        assert exc.value.code == 3
        assert expected_error in capsys.readouterr().err
        assert stub_side_effects.calls["install"] == []


class TestQuickstartPartialInteractive:
    def test_explicit_flags_skip_only_their_own_prompts(self, tmp_path, monkeypatch, typed, stub_side_effects):
        # Remaining prompts when --platform web --name demo --path <tmp> are passed:
        # 1. Which web platform? -> default (web-playwright)
        # 2. Install engines? -> n
        # 3. Start from 'browser' example? -> y
        # 4. Overwrite shipped config.yaml? -> n
        typed("", "n", "y", "n")
        monkeypatch.setattr(cli.sys, "argv", [
            "optics", "quickstart", "--platform", "web", "--name", "demo", "--path", str(tmp_path),
        ])
        cli.main()

        project = tmp_path / "demo"
        assert (project / "config.yaml").is_file()
        assert stub_side_effects.calls["install"] == []

    def test_interactive_conflict_prompts_before_installing(self, tmp_path, monkeypatch, typed, stub_side_effects):
        # 1. Use mobile_web anyway with --platform ios? -> n
        # 2. Pick template -> 1 (blank)
        # 3. Install Appium? -> n
        # 4-9. iOS config defaults (device, platform, bundle_id, appium_url, ocr, log_level)
        typed("n", "1", "n", "", "", "", "", "n", "INFO")
        monkeypatch.setattr(cli.sys, "argv", [
            "optics", "quickstart", "--platform", "ios", "--template", "mobile_web",
            "--name", "ios-clean", "--path", str(tmp_path),
        ])
        cli.main()

        config = yaml.safe_load((tmp_path / "ios-clean" / "config.yaml").read_text(encoding="utf-8"))
        appium = next(item["appium"] for item in config["driver_sources"] if "appium" in item)
        assert appium["capabilities"]["automationName"] == "XCUITest"
        assert "browserName" not in appium["capabilities"]
