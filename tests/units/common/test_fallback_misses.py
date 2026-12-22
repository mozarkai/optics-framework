"""Which value of a step's element the fallback ladder reports as missed when a later value passes."""
from types import SimpleNamespace

import numpy as np
import pytest

from optics_framework.api.app_management import AppManagement
from optics_framework.api.audio_keyword import AudioKeyword
from optics_framework.common.audio_recorder import Clip

from optics_framework.common import fallback, keyword_outcome, locator_health, test_context
from optics_framework.common.error import Code, ElementNotFound, NotActed, OpticsError
from optics_framework.common.keyword_outcome import LocatorUse, Missed
from optics_framework.common.models import ElementData
from optics_framework.common.runner.step_params import step_arguments
from tests.units.fakes import Layer, Node, Phone, ScriptedModel, phone_keywords
from tests.units.popup_helpers import rule


def drag_element(element_source, element_target):
    """Looks for the source, then the target."""


def enter_text(element, text):
    """Looks for the element only; the text is typed."""


LOOKS_UP = {drag_element: 2, enter_text: 1}


def _keyword(method, screen, variables):
    """``method`` as the runner calls it on each try: its params bound by ``step_arguments``, then each element looked for."""
    elements = ElementData(elements={name: [value] for name, value in variables.items()})
    lookup = object()

    def call(combo):
        args, _ = step_arguments(method, combo, elements)
        for locator in args[:LOOKS_UP[method]]:
            if locator not in screen:
                raise ElementNotFound(locator)
            keyword_outcome.looked(lookup, True)
    return call


@pytest.mark.parametrize(("method", "screen", "candidates", "variables", "reported"), [
    pytest.param(
        drag_element, {"css=#good", "css=#other", "css=#AXB"},
        [["css=#AB", "css=#good"], ["css=#other", "css=#A${v}B"]], {"v": "X"},
        [("css=#good", ["css=#AB"]), ("css=#other", [])],
        id="a target whose ${var} could stand for the source's missing value is not charged with it",
    ),
    pytest.param(
        drag_element, {"css=#good", "css=#other", "css=#AYB"},
        [["css=#A${v}B", "css=#good"], ["css=#other", "css=#A${w}B"]], {"v": "X", "w": "Y"},
        [("css=#good", ["css=#A${v}B"]), ("css=#other", [])],
        id="of two values of one shape, only the one that looked for the missing locator is charged",
    ),
    pytest.param(
        drag_element, {"css=#s", "css=#t"},
        [["css=#s-old", "css=#s"], ["css=#${drop}", "css=#t"]], {"drop": "gone"},
        [("css=#s", ["css=#s-old"]), ("css=#t", ["css=#${drop}"])],
        id="a templated target that missed once is charged, and the source is not",
    ),
    pytest.param(
        drag_element, {"css=#s", "css=#t"},
        [["css=#s-old", "css=#s"], ["css=#x${v}", "css=#t"]], {"v": ""},
        [("css=#s", ["css=#s-old"]), ("css=#t", ["css=#x${v}"])],
        id="a ${var} whose value is empty still names its value",
    ),
    pytest.param(
        enter_text, {"css=#good"},
        [["css=#${id}", "css=#good"], ["css=#missing"]], {"id": "missing"},
        [("css=#good", ["css=#${id}"])],
        id="a text param written as the missing locator does not take the element's miss",
    ),
    pytest.param(
        enter_text, {"css=#good"},
        [["${alias}", "css=#good"], ["css=#${v}"]], {"alias": "css=#gone", "v": "gone"},
        [("css=#good", ["${alias}"])],
        id="an element whose value is another element's ${name} keeps its miss",
    ),
])
def test_a_step_reports_each_missed_value_against_its_own_element(method, screen, candidates, variables, reported):
    with keyword_outcome.capture() as outcome:
        fallback.run(candidates, _keyword(method, screen, variables), f"keyword '{method.__name__}'")

    assert [(use.locator, [miss.locator for miss in use.missed]) for use in outcome.locators] == reported


@pytest.mark.parametrize(("candidates", "missing_on_first", "reported"), [
    pytest.param(
        [["css=#s-old", "css=#s"], ["css=#${a}-${b}-end", "css=#t"]],
        {"css=#s-old": "css=#s-old", "css=#${a}-${b}-end": "css=#foo-bar-end"},
        [("css=#s", ["css=#s-old"]), ("css=#t", ["css=#${a}-${b}-end"])],
        id="multi-variable shape matches its filled locator without step_arguments",
    ),
    pytest.param(
        [["css=#p-${a}-mid-${b}-end", "css=#s"], ["css=#other", "css=#t"]],
        {"css=#p-${a}-mid-${b}-end": "css=#p-x-NOMATCH-y-end"},
        [("css=#s", ["css=#p-${a}-mid-${b}-end"]), ("css=#other", [])],
        id="shape whose middle segment does not appear falls back to charging the failing try",
    ),
    pytest.param(
        [["css=#s-old", "css=#s"], ["css=#${a}-suffix", "css=#t"]],
        {"css=#s-old": "css=#s-old"},
        [("css=#s", ["css=#s-old"]), ("css=#${a}-suffix", [])],
        id="a target shape with a different suffix is not charged with the source's miss",
    ),
])
def test_shape_attribution_without_step_arguments(candidates, missing_on_first, reported):
    lookup = object()

    def call(combo):
        for value in combo:
            if value in missing_on_first:
                raise ElementNotFound(missing_on_first[value])
            keyword_outcome.looked(lookup, True)

    with keyword_outcome.capture() as outcome:
        fallback.run(candidates, call, "keyword 'drag_element'")

    assert [(use.locator, [miss.locator for miss in use.missed]) for use in outcome.locators] == reported


@pytest.mark.parametrize(("entries", "expected"), [
    pytest.param(
        [(None, [LocatorUse("sign_in", "css=#new", 2, 2, (Missed("css=#old", 1, "E0201", 1.2),))])],
        [
            "Locator health: ${sign_in} passed on 'css=#new' in 1 of 1 step; "
            "'css=#old' missed every time, 1.2s in all. Put 'css=#new' first, or fix 'css=#old'.",
        ],
        id="dead first locator advises putting the passing later locator first",
    ),
    pytest.param(
        [(None, [
            LocatorUse("btn", "css=#first", 1, 3),
            LocatorUse("btn", "css=#first", 1, 3),
            LocatorUse("btn", "css=#third", 3, 3, (
                Missed("css=#first", 1, "E0201", 0.5),
                Missed("css=#mid", 2, "E0201", 0.4),
            )),
        ])],
        [
            "Locator health: ${btn} passed on 'css=#first' in 2 of 3 steps, 'css=#third' in 1 of 3 steps; "
            "'css=#first' missed in 1 of 3 tries, 0.5s in all, 'css=#mid' missed every time, 0.4s in all. "
            "Fix or remove 'css=#mid'.",
        ],
        id="dead middle locator does not advise moving locator 1 first when locator 1 already wins",
    ),
    pytest.param(
        [(None, [
            LocatorUse("btn", "css=#first", 1, 3),
            LocatorUse("btn", "css=#third", 3, 3, (
                Missed("css=#first", 1, "E0201", 0.5),
                Missed("css=#mid", 2, "E0201", 0.4),
            )),
        ])],
        [
            "Locator health: ${btn} passed on 'css=#first' in 1 of 2 steps, 'css=#third' in 1 of 2 steps; "
            "'css=#first' missed in 1 of 2 tries, 0.5s in all, 'css=#mid' missed every time, 0.4s in all. "
            "Fix or remove 'css=#mid'.",
        ],
        id="tie between locator 1 and a later locator keeps locator 1 first",
    ),
    pytest.param(
        [(None, [
            LocatorUse("banner", "css=#a", 1, 2),
            LocatorUse("banner", "css=#b", 2, 2, (Missed("css=#a", 1, "E0201", 0.3),)),
        ])],
        [
            "Locator health: ${banner} passed on 'css=#a' in 1 of 2 steps, 'css=#b' in 1 of 2 steps; "
            "'css=#a' missed in 1 of 2 tries, 0.3s in all.",
        ],
        id="flaky locator that still passed once emits no reorder advice",
    ),
    pytest.param(
        [
            ("pixel", [LocatorUse("sign_in", "css=#a", 1, 2)]),
            ("iphone", [LocatorUse("sign_in", "css=#b", 2, 2, (Missed("css=#a", 1, "E0201", 2.0),))]),
        ],
        [
            "Locator health: ${sign_in} on iphone passed on 'css=#b' in 1 of 1 step; "
            "'css=#a' missed every time, 2.0s in all. Put 'css=#b' first, or fix 'css=#a'.",
        ],
        id="devices track locator health separately",
    ),
])
def test_locator_health_summary_and_advice(entries, expected):
    health = locator_health.LocatorHealth()
    for device, uses in entries:
        health.add(uses, device=device)
    assert health.summary_lines() == expected


def test_locator_health_masks_secrets_in_step_extra_and_summary():
    ElementData().add_element("pin", "@:SecretLocator99")
    use = LocatorUse("pin", "id=SecretLocator99-new", 2, 2, (Missed("id=SecretLocator99-old", 1, "E0201", 0.6),))
    extra = locator_health.step_extra([use])
    health = locator_health.LocatorHealth()
    health.add([use])
    summary = health.summary_lines()
    assert "SecretLocator99" not in extra[locator_health.EXTRA_KEY]
    assert "SecretLocator99" not in summary[0]
    described = locator_health.describe(locator_health.rescues(extra)[0])
    assert "${pin} passed on" in described
    assert "SecretLocator99" not in described


def test_validate_screen_rule_all_does_not_credit_failed_non_miss_or_exception(tmp_path):
    phone = Phone([Node("Login", (10, 10))])
    verifier = phone_keywords(phone, tmp_path).verifier

    with keyword_outcome.capture() as outcome:
        result = fallback.run(
            [["Missing", "Login|id:"]],
            lambda combo: verifier.validate_screen(combo[0], "0", "all"),
            "keyword 'validate_screen'",
        )
    assert result is False
    assert outcome.locators == []

    def boom(*_args, **_kwargs):
        raise RuntimeError("transient read error")

    original = verifier._look_for_group

    def fail_second_group(elements, element_type, deadline, rule_name, method_name):
        if element_type == "XPath":
            return boom()
        return original(elements, element_type, deadline, rule_name, method_name)

    verifier._look_for_group = fail_second_group
    with keyword_outcome.capture() as outcome:
        result = fallback.run(
            [["Missing", "Login|//div"]],
            lambda combo: verifier.validate_screen(combo[0], "0", "all"),
            "keyword 'validate_screen'",
        )
    assert result is False
    assert outcome.locators == []


def test_is_element_invisible_does_not_credit_a_stale_first_locator(tmp_path, fake_time):
    phone = Phone([Node("Spinner", (10, 10))])
    verifier = phone_keywords(phone, tmp_path).verifier
    original_sleep = fake_time.sleep

    def disappear(seconds):
        original_sleep(seconds)
        phone.app.clear()

    fake_time.sleep = disappear
    candidates = [["Stale Spinner", "Spinner"]]
    with keyword_outcome.capture() as outcome:
        fallback.run(
            candidates,
            lambda combo: verifier.is_element(combo[0], "invisible", 2),
            "keyword 'is_element'",
            element_pool=candidates[0],
        )
    assert outcome.locators == []


def test_non_native_dropdown_option_miss_is_reported_against_option(tmp_path, fake_time):
    country = Node("Country", (10, 10))
    canada = Node("Canada", (10, 40))
    phone = Phone([country])
    original_tap = phone.tap

    def open_dropdown(x, y):
        original_tap(x, y)
        if (x, y) == country.at and canada not in phone.app:
            phone.app.append(canada)

    phone.tap = open_dropdown
    action = phone_keywords(phone, tmp_path).action_keyword
    names = test_context.element_names.set({"Stale Option": "country_opt", "Canada": "country_opt"})
    try:
        with keyword_outcome.capture() as outcome:
            fallback.run(
                [["Country"], ["Stale Option", "Canada"]],
                lambda combo: action.select_dropdown_option(combo[0], combo[1], timeout="1"),
                "keyword 'select_dropdown_option'",
            )
    finally:
        test_context.element_names.reset(names)

    assert len(outcome.locators) == 1
    use = outcome.locators[0]
    assert (use.element, use.locator, use.position, use.of) == ("country_opt", "Canada", 2, 2)
    assert [miss.locator for miss in use.missed] == ["Stale Option"]


def test_ai_self_heal_never_records_locator_uses_and_does_not_hide_earlier_misses(tmp_path):
    press_login = {"action": "keyword", "keyword": "press_element", "params": ["Login"], "completed": True, "reason": "tap login"}
    press_welcome = {"action": "keyword", "keyword": "press_element", "params": ["Welcome"], "completed": False, "reason": "try"}
    give_up = {"action": "give_up", "reason": "not here"}

    # 1. Direct self-heal (locate missed) records no LocatorUse, even without TestRunner.
    phone = Phone([Node("Login", (10, 10))])
    action = phone_keywords(phone, tmp_path, llm=ScriptedModel(press_login)).action_keyword
    with keyword_outcome.capture() as outcome:
        fallback.run([["Stale 1", "Stale 2"]], lambda combo: action.press_element(combo[0]), "keyword 'press_element'")
    assert outcome.locators == []

    # 2. Failed-act self-heal (locate found covered element, act failed, heal succeeded) records no LocatorUse.
    cover = Layer([Node("Rate Us", (50, 50), "android:id/alertTitle"), Node("Maybe Later", (20, 20), closes=True)], hides=False)
    phone_covered = Phone([Node("Balance card", (10, 10))], cover)
    press_balance = {"action": "keyword", "keyword": "press_element", "params": ["Balance card"], "completed": True, "reason": "tap"}
    action_covered = phone_keywords(
        phone_covered, tmp_path, rules=(rule(),), llm=ScriptedModel(press_balance),
    ).action_keyword
    with keyword_outcome.capture() as outcome:
        fallback.run(
            [["Balance card", "Backup card"]],
            lambda combo: action_covered.press_element(combo[0]),
            "keyword 'press_element'",
        )
    assert outcome.locators == []

    # 3. Failed self-heal that pressed an unrelated node on try 1 still records try 1's miss when try 2 passes.
    phone_retry = Phone([Node("Welcome", (10, 10)), Node("Login", (20, 20))])
    action_retry = phone_keywords(phone_retry, tmp_path, llm=ScriptedModel(press_welcome, give_up)).action_keyword
    with keyword_outcome.capture() as outcome:
        fallback.run([["Stale 1", "Login"]], lambda combo: action_retry.press_element(combo[0]), "keyword 'press_element'")
    assert [(u.locator, [m.locator for m in u.missed]) for u in outcome.locators] == [("Login", ["Stale 1"])]

    # 4. Inside one capture (e.g. Run Loop), a healed second step preserves the first step's fallback rescue.
    phone_loop = Phone([Node("Login", (20, 20))])
    action_loop = phone_keywords(phone_loop, tmp_path, llm=ScriptedModel(give_up, press_login)).action_keyword
    with keyword_outcome.capture() as outcome:
        fallback.run([["Missing A", "Login"]], lambda combo: action_loop.press_element(combo[0]), "keyword 'press_element'")
        fallback.run([["Missing B", "Missing C"]], lambda combo: action_loop.press_element(combo[0]), "keyword 'press_element'")
    assert [(u.locator, [m.locator for m in u.missed]) for u in outcome.locators] == [("Login", ["Missing A"])]


@pytest.mark.parametrize("reason", [
    NotActed("The target was covered"),
    OpticsError(Code.E0205, "The selector is invalid"),
    OpticsError(Code.E0202, "The source cannot read this locator"),
])
def test_a_refused_action_or_locator_is_not_reported_as_a_missing_target(reason):
    def drag(combo):
        keyword_outcome.looked(object(), True)
        if combo[0] == "First":
            raise ElementNotFound(combo[0], cause=reason)

    with keyword_outcome.capture() as outcome:
        fallback.run([["First", "Second"]], drag, "drag_element")
    assert locator_health.step_extra(outcome.locators) == {}


@pytest.mark.parametrize("keyword", ["switch_window", "close_window"])
def test_window_fallback_reports_only_a_title_the_driver_could_use(keyword):
    acted = []
    driver = SimpleNamespace(instances=[], window_titles=lambda: ["Checkout"], switch_window=acted.append, close_window=acted.append)
    app = AppManagement(SimpleNamespace(
        get_driver=lambda: driver, session_config=None, event_sdk=None, get_text_detection=lambda: None,
        get_element_source=lambda: None, get_image_detection=lambda: None,
    ))
    action = getattr(app, keyword)
    options = {"timeout": "0"} if keyword == "switch_window" else {}
    with keyword_outcome.capture() as outcome:
        fallback.run([["Basket", "Checkout"]], lambda combo: action(*combo, **options), keyword)
    assert acted == ["Checkout"]
    use, = outcome.locators
    assert (use.locator, [(m.locator, m.code) for m in use.missed]) == ("Checkout", [("Basket", "E0201")])


@pytest.mark.parametrize(("name", "values", "options"), [
    ("assert_speech", ["Good morning", "Welcome back"], {"timeout": "0"}),
    ("assert_speech_means", ["An alarm", "A greeting"], {"timeout": "0"}),
    ("get_speech", ["0", "1"], {}),
    ("assert_sound", ["alarm.wav", "door.wav"], {"timeout": "0"}),
    ("assert_silence", ["1.5", "0.5"], {"timeout": "2"}),
])
def test_an_audio_fallback_reports_the_match_without_a_screen_lookup(tmp_path, name, values, options):
    clock = iter(range(0, 100, 4))
    t = np.arange(16000) / 16000
    tone = Clip(np.sin(2 * np.pi * 880 * t), 16000, 0)
    quiet = Clip(np.zeros_like(t), 16000, 0)
    if name == "assert_sound":
        (tmp_path / "door.wav").write_bytes(tone.wav())
        (tmp_path / "alarm.wav").write_bytes(Clip(np.sin(2 * np.pi * 330 * t), 16000, 0).wav())
    clips = iter({"get_speech": [quiet, tone], "assert_silence": [quiet, quiet]}.get(name, [tone, tone]))
    recorder = SimpleNamespace(clock=lambda: next(clock), started=0, buffer_s=10, clip=lambda *_: next(clips))
    audio = SimpleNamespace(recording=object(), start=lambda: None, recorder=recorder)
    config = SimpleNamespace(speech_match="exact", capture_dir=None, speech_audio_to_llm=False)
    session = SimpleNamespace(audio=audio, config=config, group=SimpleNamespace(timeline=SimpleNamespace(since=lambda _: None)),
                              _template_resolver=SimpleNamespace(get_template_path=lambda sound: str(tmp_path / sound)))
    judge = SimpleNamespace(HEARS=False, generate_json=lambda prompt, *_args, **_kwargs: {
        "verdict": "true" if "A greeting" in prompt else "false",
    })
    keyword = AudioKeyword(SimpleNamespace(session=session, get_driver=lambda: None, get_llm=lambda: SimpleNamespace(instances=[judge])))
    keyword._to_text = SimpleNamespace(transcribe=lambda *_: "Welcome back")
    action = getattr(keyword, name)
    with keyword_outcome.capture() as outcome:
        fallback.run([values], lambda combo: action(*combo, **options), name)
    use, = outcome.locators
    assert (use.locator, [(m.locator, m.code) for m in use.missed]) == (values[1], [(values[0], "E0207")])


def test_selenium_option_rescue_names_the_missing_label_after_finding_the_select():
    pytest.importorskip("selenium")
    from optics_framework.engines.drivers.selenium import SeleniumDriver

    driver = SeleniumDriver({"capabilities": {"browserName": "chrome"}}, SimpleNamespace(get_current_time_for_events=lambda: 0))
    clicked = []
    large = SimpleNamespace(is_enabled=lambda: True, is_selected=lambda: False, value_of_css_property=lambda _: "visible",
                            click=lambda: clicked.append("Large"))
    menu = SimpleNamespace(tag_name="select", get_dom_attribute=lambda _: None,
                           find_elements=lambda _by, xpath: [large] if "Large" in xpath else [])

    def choose(combo):
        keyword_outcome.looked(driver, True)
        driver.select_option(menu, combo[0])

    with keyword_outcome.capture() as outcome:
        fallback.run([["Old", "Large"]], choose, "select_dropdown_option")
    assert clicked == ["Large"]
    use, = outcome.locators
    assert (use.locator, use.missed[0].locator) == ("Large", "Old")
