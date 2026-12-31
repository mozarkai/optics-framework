"""TV accessibility checks over native and web page-source trees, reports, baselines and thresholds."""
import json
from types import SimpleNamespace
import pytest
from optics_framework.api.verifier import Verifier
from optics_framework.common import accessibility
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
NATIVE_TV = """<hierarchy>
<node class="android.widget.FrameLayout" bounds="[0,0][1920,1080]" clickable="false" focusable="false"/>
<node class="android.widget.Button" text="Home" resource-id="com.example.tv:id/home" bounds="[40,40][400,160]" clickable="true" focusable="true" focused="true" enabled="true"/>
<node class="android.widget.Button" text="Search" resource-id="com.example.tv:id/search" bounds="[420,40][800,160]" clickable="true" focusable="false" enabled="true"/>
<node class="android.widget.Button" resource-id="com.example.tv:id/icon" bounds="[820,40][1000,160]" clickable="true" focusable="true" enabled="true"/>
<node class="android.widget.Button" text="Tiny" resource-id="com.example.tv:id/tiny" bounds="[1020,40][1030,50]" clickable="true" focusable="true" enabled="true"/>
</hierarchy>"""
WEB_TV = """<html><body bounds="[0,0][1920,1080]">
<button id="home" tabindex="0" bounds="[10,10][210,70]" focused="true">Home</button>
<button tabindex="-1" bounds="[220,10][420,70]">&lt;script&gt;alert(1)&lt;/script&gt;</button>
<img id="poster" bounds="[10,100][210,260]"/>
<img id="logo" alt="Logo" bounds="[220,100][320,160]"/>
<div id="icon" role="button" tabindex="0" aria-label="Settings" bounds="[340,100][400,160]">*</div>
</body></html>"""

class _ScreenDriver:
    def __init__(self, page, platform, web_ui):
        self.page, self.platform, self.web_ui, self.calls = page, platform, web_ui, []
    def audit_accessibility(self, label=""):
        self.calls.append(label)
        return accessibility.audit_tv_screen(self.page, self.platform, self.web_ui, label)

class _Builder:
    def __init__(self, config, driver):
        self.session_config, self.session, self.event_sdk = config, SimpleNamespace(), None
        self._driver = InstanceFallback([driver])
    def get_driver(self):
        return self._driver
    def get_element_source(self):
        return InstanceFallback([])
    def get_text_detection(self):
        return None
    def get_image_detection(self):
        return None

def _verifier(tmp_path, page, platform="android", web_ui=False):
    config = Config(execution_output_path=str(tmp_path), save_captures=False, project_path=str(tmp_path))
    driver = _ScreenDriver(page, platform, web_ui)
    return Verifier(_Builder(config, driver)), driver

def test_native_tv_report_lists_focus_name_and_size_problems(tmp_path):
    verifier, _ = _verifier(tmp_path, NATIVE_TV)
    with pytest.raises(OpticsError) as failure:
        verifier.check_accessibility(label="Android TV home", fail_on="serious")
    assert failure.value.code == Code.E0401
    assert "tv-focus-reachable" in failure.value.message
    report = json.loads((tmp_path / "accessibility.json").read_text(encoding="utf-8"))
    check = report["checks"][0]
    assert (check["name"], check["platform"], check["surface"]) == ("Android TV home", "Android TV (UiAutomator2)", "native app")
    violations = {(item["rule"], item.get("target")) for item in check["results"] if item["status"] == "violation"}
    assert violations == {
        ("tv-focus-reachable", "id=com.example.tv:id/search"),
        ("tv-accessible-name", "id=com.example.tv:id/icon"),
        ("tv-target-size", "id=com.example.tv:id/tiny"),
    }
    assert (report["disclaimer"], report["standard"]) == (accessibility.DISCLAIMER, accessibility.STANDARD)
    page = (tmp_path / "accessibility.html").read_text(encoding="utf-8")
    assert "does not claim that a screen is accessible or compliant" in page
def test_threshold_and_baseline_only_fail_on_new_violations(tmp_path):
    verifier, driver = _verifier(tmp_path, NATIVE_TV)
    first = verifier.check_accessibility(label="Home")
    assert first["summary"]["violation"] == 3
    known = [item["fingerprint"] for item in first["results"] if item["status"] == "violation"]
    (tmp_path / "known.json").write_text(json.dumps({"known": known}), encoding="utf-8")
    verifier.check_accessibility(label="Home", fail_on="critical", baseline="known.json")
    accepted = verifier.check_accessibility(label="Home", fail_on="serious", baseline="known.json")
    assert accepted["summary"]["known"] == 3
    assert all(item.get("known") for item in accepted["results"] if item["status"] == "violation")
    driver.page = NATIVE_TV.replace("</hierarchy>", '<node class="android.widget.Button" text="Extra" resource-id="com.example.tv:id/extra" bounds="[1200,40][1500,160]" clickable="true" focusable="false" enabled="true"/></hierarchy>')
    with pytest.raises(OpticsError) as failure:
        verifier.check_accessibility(label="Home", fail_on="serious", baseline="known.json")
    assert "1 new accessibility violation" in failure.value.message
    latest = json.loads((tmp_path / "accessibility.json").read_text(encoding="utf-8"))["checks"][-1]
    assert latest["summary"]["violation"] == 4
    assert latest["summary"]["known"] == 3
def test_web_tv_audits_dom_and_escapes_app_text_in_html(tmp_path):
    verifier, _ = _verifier(tmp_path, WEB_TV, "lgtv", True)
    check = verifier.check_accessibility(label="LG TV home")
    violations = {(item["rule"], item.get("target")) for item in check["results"] if item["status"] == "violation"}
    assert violations == {("tv-focus-reachable", "button['<script>alert(1)</script>']"), ("tv-image-alt", "#poster")}
    assert (check["summary"]["violation"], check["summary"]["needs_review"], check["summary"]["passed"]) == (2, 1, 3)
    page = (tmp_path / "accessibility.html").read_text(encoding="utf-8")
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script>alert(1)</script>" not in page
def test_invalid_threshold_and_missing_baseline_are_refused_before_reading(tmp_path):
    verifier, driver = _verifier(tmp_path, NATIVE_TV)
    with pytest.raises(OpticsError) as invalid:
        verifier.check_accessibility(fail_on="loud")
    assert invalid.value.code == Code.E0403
    with pytest.raises(OpticsError) as missing:
        verifier.check_accessibility(baseline="missing.json")
    assert missing.value.code == Code.E0501
    assert driver.calls == []
    assert not (tmp_path / "accessibility.json").exists()
def test_appium_tv_audit_reads_page_source_without_pressing_keys(monkeypatch):
    pytest.importorskip("appium")
    from tests.units.fake_appium import AppiumServer, started_driver
    server = AppiumServer(page=NATIVE_TV)
    driver = started_driver(monkeypatch, server, {
        "platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "com.example.tv",
    })
    before = len(server.log)
    check = driver.audit_accessibility(label="TV home")
    assert check["name"] == "TV home"
    assert any(item["rule"] == "tv-focus-reachable" and item["status"] == "violation" for item in check["results"])
    assert server.log[before:] == [("page_source",)]
