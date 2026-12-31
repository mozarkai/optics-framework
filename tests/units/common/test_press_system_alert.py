"""A button on an out-of-band system alert (such as an iOS permission prompt) is located, asserted, and pressed through the driver."""
from types import SimpleNamespace

import pytest
from selenium.common.exceptions import InvalidSessionIdException

from optics_framework.api.keywords import build_keywords
from optics_framework.common import fallback, keyword_outcome
from optics_framework.common.agent_core import Action, AgentSession
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.models import ElementData, ModuleData
from optics_framework.common.popup_guard import PopupRun
from optics_framework.common.screen_snapshot import read_screen
from optics_framework.engines.elementsources.appium_page_source import AppiumPageSource
from tests.units.fake_appium import AppiumServer, started_driver
from tests.units.fakes import Node, Phone, optics_over, phone_keywords
from tests.units.popup_helpers import rule

LOCATION = ("Allow \u201cMaps\u201d to use your location?", ["Allow Once", "Allow While Using App", "Don\u2019t Allow"])


def ios_phone(*nodes, alert=LOCATION):
    phone = Phone(nodes or [Node("Welcome", (50, 10))], platform="ios")
    phone.alert = alert
    return phone


def _with_event_capture(keywords, phone):
    events = SimpleNamespace(
        capture_event=phone.named.append,
        capture_event_with_time_input=lambda name, _ts: phone.named.append(name),
    )
    keywords.action_keyword._event_sdk = events
    keywords.verifier.event_sdk = events
    return keywords


class TestSystemAlertButtons:
    @pytest.mark.parametrize(("label", "pressed"), [
        pytest.param("Allow While Using App", "Allow While Using App", id="exact label"),
        pytest.param("allow while using app", "Allow While Using App", id="case folded"),
        pytest.param("Don't Allow", "Don\u2019t Allow", id="straight apostrophe matches curly"),
        pytest.param("text=Don't Allow", "Don\u2019t Allow", id="text= prefix stripped"),
    ])
    def test_press_element_answers_matching_alert_button_and_records_event_and_outcome(self, tmp_path, label, pressed):
        phone = ios_phone()
        keywords = _with_event_capture(phone_keywords(phone, tmp_path), phone)
        optics = optics_over(action_keyword=keywords.action_keyword)

        with keyword_outcome.capture() as outcome:
            optics.press_element(label, event_name="perm_answered")

        assert (phone.answered, phone.taps, phone.alert, phone.named) == ([pressed], [], None, ["perm_answered"])
        assert (outcome.strategy, outcome.silent, outcome.acted) == ("SystemAlert", None, True)

    def test_detect_and_press_handles_immediate_and_delayed_alerts_while_preferring_page_elements(self, tmp_path, fake_time):
        # 1. Alert already open: answered without waiting out timeout, with event_name captured.
        phone_now = ios_phone()
        kw_now = _with_event_capture(phone_keywords(phone_now, tmp_path), phone_now)
        kw_now.action_keyword.detect_and_press("Allow Once", "30", event_name="immediate")
        assert (phone_now.answered, phone_now.taps, phone_now.named) == (["Allow Once"], [], ["immediate"])
        assert fake_time.now < 5

        # 2. Alert opens mid-wait: detected during polling and answered before timeout expires.
        phone_later = ios_phone(alert=None)
        kw_later = phone_keywords(phone_later, tmp_path)
        checks = 0
        original_find = phone_later.find

        def open_alert_on_third_poll(text, index=0):
            nonlocal checks
            checks += 1
            if checks >= 3:
                phone_later.alert = LOCATION
            return original_find(text, index)

        phone_later.find = open_alert_on_third_poll
        started = fake_time.now
        kw_later.action_keyword.detect_and_press("Allow Once", "10")
        assert (phone_later.answered, phone_later.taps) == (["Allow Once"], [])
        assert fake_time.now - started < 5

        # 3. Same-labelled button on the app page takes precedence over the system alert.
        phone_page = ios_phone(Node("Welcome", (50, 10)), Node("Allow Once", (20, 20)))
        phone_keywords(phone_page, tmp_path).action_keyword.detect_and_press("Allow Once", "30")
        assert (phone_page.taps, phone_page.answered, phone_page.alert) == ([(20, 20)], [], LOCATION)

    @pytest.mark.parametrize("check", [
        pytest.param(lambda v: v.assert_presence("Don't Allow", "0"), id="assert_presence"),
        pytest.param(lambda v: v.assert_visibility("Don't Allow", "0"), id="assert_visibility"),
        pytest.param(lambda v: v.validate_element("Don't Allow", "0"), id="validate_element"),
        pytest.param(lambda v: v.validate_screen("Don't Allow", "0"), id="validate_screen"),
        pytest.param(lambda v: v.is_element("Don't Allow", "visible", 0), id="is_element visible"),
    ])
    def test_assertions_see_open_alert_buttons(self, tmp_path, check):
        phone = ios_phone()
        verifier = phone_keywords(phone, tmp_path).verifier
        assert check(verifier) in (None, True)

    @pytest.mark.parametrize("alert", [None, ("Update available", ["Later", "Install"])])
    def test_missing_or_unrelated_alert_still_fails_with_e0201(self, tmp_path, alert):
        phone = ios_phone(alert=alert)
        action = phone_keywords(phone, tmp_path).action_keyword
        with pytest.raises(OpticsError) as missed:
            action.press_element("Allow While Using App")
        assert (missed.value.code, phone.answered) == (Code.E0201, [])

    def test_page_element_takes_precedence_and_non_press_actions_ignore_alert_buttons(self, tmp_path):
        phone_page = ios_phone(Node("Welcome", (50, 10)), Node("Allow Once", (20, 20)))
        phone_keywords(phone_page, tmp_path).action_keyword.press_element("Allow Once")
        assert (phone_page.taps, phone_page.answered, phone_page.alert) == ([(20, 20)], [], LOCATION)

        # Typing or long-pressing a label that only exists on an alert must not answer or mutate the alert.
        phone_alert = ios_phone()
        keywords = phone_keywords(phone_alert, tmp_path)
        action = keywords.action_keyword
        for call in (
            lambda: action.enter_text("Allow Once", "hello"),
            lambda: action.long_press_element("Allow Once"),
            lambda: action.press_element("TEXT_ONLY:Allow Once"),
            lambda: keywords.verifier.assert_presence("TEXT_ONLY:Allow Once", "0"),
        ):
            with pytest.raises(OpticsError) as missed:
                call()
            assert missed.value.code == Code.E0201
        assert (phone_alert.answered, phone_alert.alert) == ([], LOCATION)

    def test_fallback_locator_health_records_alert_rescue(self, tmp_path):
        phone = ios_phone()
        action = phone_keywords(phone, tmp_path).action_keyword
        with keyword_outcome.capture() as outcome:
            fallback.run(
                [["Allow Always", "Allow While Using App"]],
                lambda combo: action.press_element(*combo),
                "press_element",
            )
        assert phone.answered == ["Allow While Using App"]
        assert outcome.strategy == "SystemAlert"
        assert len(outcome.locators) == 1
        assert outcome.locators[0].locator == "Allow While Using App"
        assert [m.locator for m in outcome.locators[0].missed] == ["Allow Always"]


class TestPopupGuardAndMultiDriverRouting:
    def test_before_every_step_sensitive_rule_stops_before_alert_press_and_on_failure_handles_blocking_alert(self, tmp_path):
        sensitive = rule(
            "Sensitive Location",
            check="before_every_step",
            detect={"text_contains": ["use your location"]},
            sensitive=True,
        )
        phone_stop = ios_phone()
        run = PopupRun(id="s1")
        action_stop = phone_keywords(phone_stop, tmp_path, rules=(sensitive,), popups=run).action_keyword
        with pytest.raises(OpticsError) as stopped:
            action_stop.press_element("Allow While Using App")
        assert (stopped.value.code, stopped.value.details, phone_stop.answered) == (Code.E0408, {"stop_run": True}, [])

        # Pressing an app target behind the alert misses both page and alert, so on_failure dismisses it and retries.
        dismiss_alert = rule(
            "Location",
            detect={"text_contains": ["use your location"]},
            action={"type": "tap", "target": "Don't Allow"},
        )
        phone_retry = ios_phone(Node("Search", (40, 40)))
        # Hide "Search" behind the alert until the alert is answered.
        real_find = phone_retry.find
        phone_retry.find = lambda text, index=0: None if phone_retry.alert is not None else real_find(text, index)
        phone_keywords(phone_retry, tmp_path, rules=(dismiss_alert,), popups=PopupRun(id="s2")).action_keyword.press_element("Search")
        assert (phone_retry.answered, phone_retry.taps) == (["Don\u2019t Allow"], [(40, 40)])

    def test_unsupported_leading_driver_does_not_poison_keyword_outcome_for_live_or_mcp(self, tmp_path):
        android_first = Phone([Node("Home", (10, 10))], platform="android")
        ios_second = ios_phone()
        action = phone_keywords(android_first, tmp_path, second=ios_second).action_keyword

        with keyword_outcome.capture() as outcome:
            action.press_element("Allow While Using App")

        assert (android_first.answered, ios_second.answered) == ([], ["Allow While Using App"])
        assert (outcome.strategy, outcome.silent) == ("SystemAlert", None)

    def test_discovers_alert_on_second_ios_driver_and_answers_only_that_driver(self, tmp_path):
        first_ios = ios_phone(alert=None)
        second_ios = ios_phone(alert=LOCATION)
        unrelated = rule("Banner", detect={"text_contains": ["never matches"]})
        action = phone_keywords(first_ios, tmp_path, rules=(unrelated,), second=second_ios).action_keyword
        # Run a missed step first so the popup guard reads page source from the first driver.
        with pytest.raises(OpticsError) as missed:
            action.press_element("Not Anywhere")
        assert missed.value.code == Code.E0201

        with keyword_outcome.capture() as outcome:
            action.press_element("Allow Once")

        assert (first_ios.answered, second_ios.answered) == ([], ["Allow Once"])
        assert (outcome.strategy, outcome.silent) == ("SystemAlert", None)


def _appium_keywords(driver, tmp_path):
    config = Config(execution_output_path=str(tmp_path))
    source = AppiumPageSource(driver=driver)
    builder = SimpleNamespace(
        session_config=config,
        event_sdk=driver.event_sdk,
        session=None,
        get_driver=lambda: InstanceFallback([driver]),
        get_element_source=lambda: InstanceFallback([source]),
        get_image_detection=lambda: None,
        get_text_detection=lambda: None,
        get_llm=lambda: None,
        get_decider=lambda: None,
    )
    builder.build = lambda cls: cls(builder)
    session = SimpleNamespace(
        optics=builder, modules=ModuleData(modules={}), elements=ElementData(), config_handler=ConfigHandler(config),
    )
    builder.session = session
    return build_keywords(session)


class TestAppiumEndToEnd:
    def test_ios_press_and_detect_send_mobile_alert_accept_and_android_never_probes(self, monkeypatch, tmp_path):
        alert = {"text": LOCATION[0], "buttons": list(LOCATION[1])}

        def mobile_alert(params):
            if params["action"] == "getButtons":
                if not alert["buttons"]:
                    raise RuntimeError("No alert is open")
                return list(alert["buttons"])
            if params["action"] == "accept":
                alert["buttons"] = []
                return None
            return None

        ios_server = AppiumServer(
            answers={"mobile: alert": mobile_alert, "alert_text": lambda: alert["text"]},
            page='<AppiumAUT><XCUIElementTypeApplication name="Maps"/></AppiumAUT>',
        )
        attrs = tmp_path / "events.json"
        attrs.write_text('{"applicationName": "Maps", "appVersion": "1.0"}', encoding="utf-8")
        ios_driver = started_driver(
            monkeypatch, ios_server, {"platformName": "iOS", "appium:bundleId": "com.apple.Maps"},
            event_attributes_json=str(attrs),
        )
        ios_kw = _appium_keywords(ios_driver, tmp_path)

        with keyword_outcome.capture() as outcome:
            ios_kw.action_keyword.press_element("Don't Allow")

        assert ("mobile: alert", {"action": "accept", "buttonLabel": "Don\u2019t Allow"}) in ios_server.log
        assert (outcome.strategy, outcome.silent) == ("SystemAlert", None)

        alert["buttons"] = list(LOCATION[1])
        ios_kw.action_keyword.detect_and_press("Allow Once", "5", event_name="location_allowed")
        assert ("mobile: alert", {"action": "accept", "buttonLabel": "Allow Once"}) in ios_server.log
        assert [e["eventName"] for e in ios_driver.event_sdk.all_events] == ["location_allowed"]

        android_server = AppiumServer(page="<hierarchy/>")
        android_driver = started_driver(
            monkeypatch, android_server, {"platformName": "Android", "appium:appPackage": "com.example.app"},
        )
        android_kw = _appium_keywords(android_driver, tmp_path)

        with keyword_outcome.capture() as android_outcome, pytest.raises(OpticsError) as missed:
            android_kw.action_keyword.press_element("Allow While Using App")

        assert missed.value.code == Code.E0201
        assert android_server.commands("mobile: alert") == []
        assert android_outcome.silent is None

    def test_dead_ios_session_during_alert_read_or_answer_raises_e0106(self, monkeypatch, tmp_path):
        dead = InvalidSessionIdException("session ended")
        server = AppiumServer(
            answers={"mobile: alert": dead},
            page='<AppiumAUT><XCUIElementTypeApplication name="Maps"/></AppiumAUT>',
        )
        driver = started_driver(monkeypatch, server, {"platformName": "iOS", "appium:bundleId": "com.apple.Maps"})
        kw = _appium_keywords(driver, tmp_path)

        with pytest.raises(OpticsError) as caught:
            kw.action_keyword.press_element("Allow Once")
        assert caught.value.code == Code.E0106

        def fail_on_accept(params):
            if params["action"] == "getButtons":
                return ["Allow Once"]
            raise dead

        accept_server = AppiumServer(
            answers={"mobile: alert": fail_on_accept, "alert_text": "Allow location?"},
            page='<AppiumAUT><XCUIElementTypeApplication name="Maps"/></AppiumAUT>',
        )
        accept_driver = started_driver(monkeypatch, accept_server, {"platformName": "iOS", "appium:bundleId": "com.apple.Maps"})
        accept_kw = _appium_keywords(accept_driver, tmp_path)

        with pytest.raises(OpticsError) as accept_caught:
            accept_kw.action_keyword.press_element("Allow Once")
        assert accept_caught.value.code == Code.E0106


class TestScreenObservationAndAgentSurfaces:
    def test_screen_elements_and_screen_text_include_open_system_alert(self, tmp_path):
        phone = ios_phone()
        kw = phone_keywords(phone, tmp_path)

        full = kw.verifier.get_interactive_elements()
        texts = [el["text"] for el in full]
        assert LOCATION[0] in texts
        assert all(button in texts for button in LOCATION[1])

        buttons_only = kw.verifier.get_interactive_elements(filter_config="buttons")
        assert [el["text"] for el in buttons_only if el.get("loc", "").startswith("text=")] == list(LOCATION[1])

        screen = kw.verifier.get_screen_elements()
        assert "Allow While Using App" in [el["text"] for el in screen["elements"]]

        visible_text = kw.action_keyword.strategy_manager.read_screen_text().text
        assert LOCATION[0] in visible_text
        assert "Allow While Using App" in visible_text

    def test_a_message_of_two_lines_is_one_text_of_the_screen(self, tmp_path):
        phone = ios_phone(alert=("Payment\nfailed", ["OK"]))
        text = phone_keywords(phone, tmp_path).action_keyword.strategy_manager.read_screen_text().text
        assert "Payment failed\nOK" in text

    async def test_mcp_agent_observes_checks_and_taps_alert_button_by_ref(self, tmp_path):
        phone = ios_phone()
        kw = phone_keywords(phone, tmp_path)

        async def read(png=None):
            return read_screen(kw.action_keyword, png)

        async def run(name, params):
            with keyword_outcome.capture() as outcome:
                method = kw.keyword_map[name]
                element = params.get("element")
                if isinstance(element, list):
                    result = fallback.run([element], lambda combo: method(combo[0]), name)
                else:
                    result = method(**params)
            if outcome.silent:
                raise OpticsError(Code.E0401, message=outcome.silent)
            return result, outcome.strategy

        agent = AgentSession(read, run, kw.keyword_map)

        snap = await agent.observe()
        allow_row = next(r for r in snap.all_rows if r.label == "Allow While Using App")
        assert allow_row.act == ("tap",)

        present = await agent.check(present=["Allow While Using App"], timeout_s=0)
        assert present.ok is True

        step = await agent.act(Action("tap", target=allow_row.ref, absent=("Allow While Using App",)))
        assert step.ok is True
        assert step.strategy == "SystemAlert"
        assert step.verdict.verified == "pass"
        assert (phone.answered, phone.alert) == (["Allow While Using App"], None)

        gone = await agent.check([], absent=["Allow While Using App"], timeout_s=0)
        assert gone.ok is True
