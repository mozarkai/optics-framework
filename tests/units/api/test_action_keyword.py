"""ActionKeyword on a fake phone: the real strategies over a fake driver and element source."""
import asyncio

import pytest

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.helper.execute import DryRunRunner, RunnerArgs
from optics_framework.common.logging_config import register_secret
from tests.units.fakes import Node, Phone, ScriptedModel, phone_keywords
GROCERIES, DONE = (50, 20), (50, 80)


CONFIG = """\
driver_sources:
  - appium:
      enabled: true
      url: "http://127.0.0.1:9/wd/hub"
      capabilities: {platformName: Android}
elements_sources:
  - appium_find_element: {enabled: true}
"""


def _cell(text):
    """A CSV cell, quoted as the writer quotes one holding a comma or a quote."""
    return f'"{text.replace(chr(34), chr(34) * 2)}"' if "," in text or '"' in text else text


@pytest.fixture
def dry_run(tmp_path, monkeypatch, keywords):
    """A dry run of a module of steps through the runner, as a user's suite runs one: the test case's status."""
    def run(*steps):
        phone, action = keywords()
        monkeypatch.setattr(OpticsBuilder, "build", lambda self, cls: action if cls is ActionKeyword else object())
        (tmp_path / "config.yaml").write_text(CONFIG, encoding="utf-8")
        (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\n", encoding="utf-8")
        width = max(len(step) for step in steps) - 1
        rows = [",".join(["module_name", "module_step"] + [f"param_{i}" for i in range(1, width + 1)])]
        for step in steps:
            cells = ["M", *[_cell(part) for part in step]]
            rows.append(",".join([*cells, *[""] * (width + 2 - len(cells))]))
        (tmp_path / "modules.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
        (tmp_path / "test_cases.csv").write_text("test_case,test_step\nM,M\n", encoding="utf-8")
        args = RunnerArgs(folder_path=str(tmp_path), runner="test_runner", use_printer=False, output=None)
        return asyncio.run(DryRunRunner(args).execute())["M"]
    return run


@pytest.fixture
def keywords(tmp_path, fake_time):
    def build(*nodes, drawing=0, below=(), far=0, loading=(), scrolls=False, **options):
        phone = Phone(nodes, below=below, drawing=drawing, far=far, loading=loading, scrolls=scrolls)
        return phone, phone_keywords(phone, tmp_path, **options).action_keyword
    return build


class TestPressElement:
    def test_a_text_the_camera_reads_once_the_screen_has_drawn_it(self, keywords):
        phone, action = keywords(Node("Pay", (60, 80)), drawing=2, camera=True, ocr=True)
        action.press_element("Pay")
        assert phone.taps == [(60, 80)]


class TestLongPressElement:
    @pytest.mark.parametrize("duration", ["soon", "-1", "61", "nan"])
    def test_a_duration_that_is_not_0_to_60_seconds_is_refused_before_the_lookup(self, keywords, duration):
        phone, action = keywords(Node("Groceries", GROCERIES))
        with pytest.raises(OpticsError) as refused:
            action.long_press_element("Groceries", duration=duration)
        assert (refused.value.code, phone.lookups, phone.holds) == (Code.E0403, [], [])


class TestExecuteScript:
    @pytest.mark.parametrize(("written", "ran"), [
        pytest.param("mobile: pressKey", ("mobile: pressKey", []), id="a plain script"),
        pytest.param('{"script": "mobile: pressKey", "args": {"keycode": 3}}', ("mobile: pressKey", [{"keycode": 3}]),
                     id="the JSON form"),
        pytest.param('{"script": "a", "script": "b"} // note', ('{"script": "a", "script": "b"} // note', []),
                     id="text that only starts like JSON"),
    ])
    def test_the_step_runs_the_script_it_was_given(self, keywords, written, ran):
        phone, action = keywords()
        action.execute_script(written)
        assert phone.scripts == [ran]

    def test_a_key_written_twice_in_the_json_form_is_refused_before_anything_runs(self, keywords):
        phone, action = keywords()
        with pytest.raises(OpticsError) as refused:
            action.execute_script('{"script": "return 1", "token-9f2a": 1, "token-9f2a": 2}')
        assert refused.value.code == Code.E0403
        assert "Execute Script's JSON form: a key is written twice" in refused.value.message
        assert "token-9f2a" not in refused.value.message
        assert phone.scripts == []


class TestEnterText:
    FIELDS = (Node("field", (5, 50)), Node("field", (50, 20)), Node("field", (50, 80)))

    @pytest.mark.parametrize(("args", "typed_at"), [
        pytest.param({"index": "2"}, (50, 80), id="the match an index names"),
        pytest.param({"aoi_x": "10", "index": "1"}, (50, 20), id="a match inside the area of interest"),
    ])
    def test_the_field_it_types_into(self, keywords, args, typed_at):
        phone, action = keywords(*self.FIELDS)
        action.enter_text("field", "hello", **args)
        assert phone.typed == [(typed_at, "hello")]


class TestScrollUntilElementAppears:
    def test_an_element_several_scrolls_down(self, keywords):
        phone, action = keywords(Node("Feed", (50, 50)), below=[Node("Add to cart", (50, 60))], far=3, camera=True, ocr=True)
        action.scroll_until_element_appears("Add to cart", "down", "10")
        assert phone.swipes == ["down"] * 4


class TestDirections:
    @pytest.mark.parametrize(("method", "args"), [
        pytest.param("scroll", ("dwon",), id="Scroll,dwon"),
        pytest.param("swipe", ("10", "20", "sideways"), id="a swipe"),
        pytest.param("swipe_by_percentage", ("50", "50", "dwon"), id="a swipe by percentage"),
        pytest.param("swipe_from_element", ("Terms", "diagonal", "100"), id="a swipe from an element"),
        pytest.param("scroll_from_element", ("Terms", "", "100"), id="an empty direction"),
        pytest.param("swipe_until_element_appears", ("Terms", "dwon", "10"), id="a swipe until an element already shown"),
        pytest.param("scroll_until_element_appears", ("Terms", None, "10"), id="a missing direction"),
    ])
    def test_an_unknown_direction_fails_before_anything_is_located_or_moved(self, keywords, method, args):
        phone, action = keywords(Node("Terms", (50, 50)))
        keyword = getattr(action, method)
        with pytest.raises(OpticsError) as refused:
            keyword(*args)
        assert refused.value.code == Code.E0403
        assert refused.value.message.startswith("'direction' must be one of up, down, left, right, got ")
        assert (phone.swipes, phone.lookups, phone.captures) == ([], [], 0)

    @pytest.mark.parametrize(("method", "args", "moved"), [
        pytest.param("swipe", ("10", "20"), [(10, 20, "right", 50)], id="a swipe keeps its default direction"),
        pytest.param("swipe_from_element", ("Terms", "left", "100"), [(50, 50, "left", 100)], id="a swipe from an element"),
        pytest.param("scroll", ("Down",), ["down"], id="a capital letter"),
        pytest.param("swipe_from_element", ("Terms", " UP ", "100"), [(50, 50, "up", 100)], id="capitals and spaces"),
    ])
    def test_the_direction_that_reaches_the_driver(self, keywords, method, args, moved):
        # Located as a point, so a swipe from the element goes to the driver's swipe, which the phone records.
        phone, action = keywords(Node("Terms", (50, 50), web=True))
        getattr(action, method)(*args)
        assert phone.swipes == moved


class TestDragElement:
    def test_the_element_is_dropped_on_the_target(self, keywords):
        phone, action = keywords(Node("Groceries", GROCERIES, ocr=True), Node("Done", DONE), ocr=True)
        action.drag_element("Groceries", "Done", event_name="moved")
        assert (phone.drags, phone.named) == ([(GROCERIES, DONE)], ["moved"])

    @pytest.mark.parametrize(("element", "target", "missing"), [
        pytest.param("Groceries", "Archive", "Archive", id="the target"),
        pytest.param("Milk", "Done", "Milk", id="the element"),
    ])
    def test_a_missing_element_fails_the_drag_by_its_name_and_self_heal_does_not_pass_it(self, keywords, element, target, missing):
        model = ScriptedModel({"action": "done", "reason": "Groceries is in the list already."})
        phone, action = keywords(Node("Groceries", GROCERIES), Node("Done", DONE), llm=model)
        with pytest.raises(OpticsError) as missed:
            action.drag_element(element, target)
        assert (missed.value.code, missed.value.message) == (Code.E0201, f"'{missing}' is not on the screen.")
        assert (phone.drags, model.prompts) == ([], [])

    @pytest.mark.parametrize("done", [
        pytest.param(Node("Done", DONE), id="an element handle"),
        pytest.param(Node("Done", DONE, web=True), id="a point on its screen"),
    ])
    def test_a_target_that_another_driver_found_is_never_handed_to_the_driver_that_drags(self, keywords, done):
        web = Phone([done])
        phone, action = keywords(Node("Groceries", GROCERIES), second=web)
        with pytest.raises(OpticsError) as refused:
            action.drag_element("Groceries", "Done")
        assert (refused.value.code, refused.value.__cause__.code) == (Code.X0201, Code.E0401)
        assert (phone.drags, web.drags) == ([], [])

    # While the list loads, Done shows higher up and Groceries not at all; the camera sees Groceries on a later frame.
    LOADING = {"drawing": 1, "loading": (Node("Done", (50, 40)),), "camera": True, "ocr": True}
    # A phone's browser brings each element it finds to the middle of the screen, y 50: finding Groceries moves Done.
    SCROLLS = {"scrolls": True}

    @pytest.mark.parametrize(("nodes", "options", "drag"), [
        pytest.param((Node("Groceries", GROCERIES), Node("Done", DONE)), LOADING, (GROCERIES, DONE),
                     id="the camera looks again"),
        pytest.param((Node("Groceries", (50, 300), web=True), Node("Done", (50, 330), web=True)), SCROLLS,
                     ((50, 50), (50, 80)), id="finding the element scrolls the page"),
    ])
    def test_the_drop_is_where_the_screen_that_shows_the_element_shows_the_target(self, keywords, nodes, options, drag):
        phone, action = keywords(*nodes, **options)
        action.drag_element("Groceries", "Done")
        assert phone.drags == [drag]

    @pytest.mark.parametrize(("nodes", "options"), [
        pytest.param((Node("Groceries", GROCERIES),), LOADING, id="the camera looks again"),
        pytest.param((Node("Groceries", (50, 300), web=True), Node("Done", (50, 400), web=True)), SCROLLS,
                     id="finding the element scrolls the target away"),
    ])
    def test_a_target_gone_from_the_screen_that_shows_the_element_fails_the_drag(self, keywords, nodes, options):
        phone, action = keywords(*nodes, **options)
        with pytest.raises(OpticsError) as missed:
            action.drag_element("Groceries", "Done")
        assert (missed.value.code, missed.value.message, phone.drags) == (Code.E0201, "'Done' is not on the screen.", [])

class TestWaitForResponse:
    @pytest.mark.parametrize("method", ["stauts=200", "timout=5", "metod=POST", "STAUTS=200"])
    def test_a_misspelt_param_read_as_the_method_is_refused_before_the_wait(self, keywords, method):
        phone, action = keywords()
        with pytest.raises(OpticsError) as refused:
            action.wait_for_response("/api/x", method=method, timeout="10")
        assert (refused.value.code, phone.waits) == (Code.E0403, [])

    @pytest.mark.parametrize("method", ["POST", "post", "PURGE", "EVENT"])
    def test_a_method_token_still_waits(self, keywords, method):
        phone, action = keywords()
        action.wait_for_response("/api/x", method=method, timeout="10")
        assert phone.waits == [("/api/x", method, None, 10.0)]

    def test_the_refusal_never_names_the_rejected_value_so_a_secret_prefix_cannot_leak(self, keywords):
        secrets = set()
        secret = "tok=a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"
        register_secret(secrets, "password", secret)
        phone, action = keywords()
        with pytest.raises(OpticsError) as refused:
            action.wait_for_response("/api/x", method=secret, timeout="10")
        assert (refused.value.code, phone.waits) == (Code.E0403, [])
        assert (secret[:20] in refused.value.message, secret in refused.value.message) == (False, False)

    def test_no_method_waits(self, keywords):
        phone, action = keywords()
        action.wait_for_response("/api/x", timeout="10")
        assert phone.waits == [("/api/x", None, None, 10.0)]

    @pytest.mark.parametrize("method", ["", "   "])
    def test_a_blank_method_waits_as_a_left_out_one(self, keywords, method):
        phone, action = keywords()
        action.wait_for_response("/api/x", method=method, timeout="10")
        assert phone.waits == [("/api/x", None, None, 10.0)]

    @pytest.mark.parametrize("step", [
        pytest.param(("Wait For Response", "/api/x", "stauts=200", "timeout=10"), id="written positionally"),
        pytest.param(("Wait For Response", "/api/x", "method=metod=POST"), id="written as a named param"),
        pytest.param(("Wait For Response", "/api/x", "status=200", "method=STAUTS=200", "timeout=10"),
                     id="named after other params"),
    ])
    def test_a_dry_run_fails_a_misspelt_param_read_as_the_method(self, dry_run, step):
        result = dry_run(step)
        assert (result.status, result.modules[0].keywords[0].reason.startswith("Not an HTTP method")) == ("FAIL", True)

    @pytest.mark.parametrize("step", [
        pytest.param(("Wait For Response", "/api/x", "POST", "timeout=10"), id="written positionally"),
        pytest.param(("Wait For Response", "/api/x", "method=POST", "timeout=10"), id="written as a named param"),
    ])
    def test_a_dry_run_passes_a_method_token(self, dry_run, step):
        assert dry_run(step).status == "PASS"

    @pytest.mark.parametrize("step", [
        pytest.param(("Wait For Response", "/api/x", "${m}", "timeout=10"), id="a deferred method first"),
        pytest.param(("Wait For Response", "/api/x", "timeout=10", "${m}"), id="a deferred method after a named param"),
    ])
    def test_a_dry_run_leaves_a_method_only_the_run_knows_to_the_run(self, dry_run, step):
        assert dry_run(("Evaluate", "${m}", '"POST"'), step).status == "PASS"
