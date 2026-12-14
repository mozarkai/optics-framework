import pytest

from optics_framework.common.runner.data_reader import (
    _ModuleNameSet,
    _matched_module_name,
    CSVDataReader,
    YAMLDataReader,
    parse_module_step,
)
from optics_framework.helper.execute import load_modules
from optics_framework.common.ai_self_heal import HealRecord
from optics_framework.common.popup_guard import PopupRun
from optics_framework.common.runner.printers import NullResultPrinter
from optics_framework.common.runner.test_runnner import TestRunner as _TestRunner
from tests.units.fakes import FakeSession, Node, Phone, RecordingEvents, phone_keywords


def test_module_name_index_preserves_exact_match_priority():
    names = _ModuleNameSet({"SLEEP WELL", "Sleep Well"})
    assert _matched_module_name("Sleep Well", names) == "Sleep Well"


def test_module_name_index_preserves_sorted_collision_order():
    names = _ModuleNameSet({"sleep_well", "Sleep Well"})
    assert _matched_module_name("SLEEP WELL", names) == "Sleep Well"


def test_module_name_index_excludes_variable_names_from_normalized_matches():
    names = _ModuleNameSet({"${module} Name"})
    assert _matched_module_name("${module}_Name", names) is None


def test_load_modules_resolves_cross_file_module_references(tmp_path):
    caller = _write(
        tmp_path,
        "a.yaml",
        "Modules:\n  - Caller:\n      - Sleep Well\n",
    )
    defined = _write(
        tmp_path,
        "b.yaml",
        "Modules:\n  - Sleep Well:\n      - Sleep 1\n",
    )

    modules = load_modules([caller, defined]).modules

    assert modules["Caller"] == [("Sleep Well", [])]
    assert modules["Sleep Well"] == [("Sleep", ["1"])]


def _write(tmp_path, name, content):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return str(path)


class TestCSVDataReader:
    reader = CSVDataReader()

    @pytest.mark.parametrize(("content", "read", "expected"), [
        (
            "module_name,module_step,param_1,param_2\nM,Is Element,${x},invisible,10\n",
            "read_modules",
            {"M": [("Is Element", ["${x}", "invisible", "10"])]},
        ),
        ("Element_Name,Element_ID\nok,Ok,OK,text=Ok\n", "read_elements", {"ok": ["Ok", "OK", "text=Ok"]}),
        ("test_case,test_step\nT,Open,,Check\n", "read_test_cases", {"T": ["Open", "Check"]}),
    ])
    def test_cells_past_the_header_are_kept_in_order(self, tmp_path, content, read, expected):
        assert getattr(self.reader, read)(_write(tmp_path, "f.csv", content)) == expected


class TestAnEmptyParamCell:
    async def seen(self, tmp_path, rows):
        phone = Phone([Node("Card", (10, 10)), Node("Card", (10, 30)), Node("Card", (10, 50)), Node("Name", (60, 60))])
        modules = CSVDataReader().read_modules(_write(tmp_path, "m.csv", "module_name,module_step,param_1,param_2\n" + rows))
        events = RecordingEvents()
        keyword_map = phone_keywords(phone, tmp_path, modules=modules).keyword_map
        await _TestRunner(FakeSession({"T": ["M"]}, modules), keyword_map, NullResultPrinter(), events, popup_run=PopupRun(), heals=HealRecord()).run_all()
        got = {"taps": phone.taps, "typed": phone.typed, "named": phone.named, "swipes": phone.swipes,
               "message": events.records()[-1]["message"]}
        return {name: value for name, value in got.items() if value}

    @pytest.mark.parametrize(("rows", "seen"), [
        ("M,Press Element,Card,,,,2\n", {"taps": [(10, 50)]}),
        ("M,Swipe,50,50,,swipe_length=30,swiped\n", {"swipes": [(50, 50, "right", 30)]}),
        ("M,Enter Text,Name,,,,,,typed\n",
         {"message": "Enter Text cannot take these params: missing a required argument: 'text'"}),
    ])
    async def test_the_cells_after_it_keep_their_params(self, tmp_path, rows, seen):
        assert await self.seen(tmp_path, rows) == seen

    @pytest.mark.parametrize(("rows", "seen"), [
        ("M,Press Element,,Card\n", {"taps": [(10, 10)]}),
        ("M,Run Loop,Tap,,2\nTap,Press Element,Card\n", {"taps": [(10, 10), (10, 10)]}),
        ("M,Get Text,Name,,store_as=seen\nM,Enter Text,Name,${seen}\n", {"typed": [((60, 60), "Name")]}),
    ])
    async def test_cells_with_no_param_of_their_own_close_up_as_before(self, tmp_path, rows, seen):
        assert await self.seen(tmp_path, rows) == seen


class TestYAMLDataReader:
    reader = YAMLDataReader()

    def test_parse_module_step_prefers_a_module_of_the_same_name(self):
        assert parse_module_step("Sleep Well", {"Sleep Well"}) == ("Sleep Well", [])
        assert parse_module_step("Sleep Well") == ("Sleep", ["Well"])

    @pytest.mark.parametrize("step", ["To Payload now", "Log now"])
    def test_parse_module_step_splits_only_at_a_keyword_a_session_can_run(self, step):
        assert parse_module_step(step) == (step, [])

    def test_read_modules_takes_module_names_from_other_files(self, tmp_path):
        caller = _write(tmp_path, "a.yaml", "Modules:\n  - Caller:\n      - Sleep Well\n")
        defined = _write(tmp_path, "b.yaml", "Modules:\n  - Sleep Well:\n      - Sleep 1\n")
        names = self.reader.read_module_names(caller) | self.reader.read_module_names(defined)
        assert names == {"Caller", "Sleep Well"}
        assert self.reader.read_modules(caller, names) == {"Caller": [("Sleep Well", [])]}

def test_load_modules_keeps_indexes_isolated_between_loads(tmp_path):
    first = _write(
        tmp_path,
        "first.yaml",
        "Modules:\n  - Sleep Well:\n      - Sleep 1\n",
    )
    second = _write(
        tmp_path,
        "second.yaml",
        "Modules:\n  - Caller:\n      - Sleep Well\n",
    )

    load_modules([first])
    modules = load_modules([second]).modules

    assert modules["Caller"] == [("Sleep", ["Well"])]
