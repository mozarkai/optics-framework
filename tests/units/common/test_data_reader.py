import pytest

from optics_framework.common.runner.data_reader import (
    CSVDataReader,
    YAMLDataReader,
    parse_module_step,
)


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


class TestYAMLDataReader:
    reader = YAMLDataReader()

    def test_parse_module_step_prefers_a_module_of_the_same_name(self):
        assert parse_module_step("Sleep Well", {"Sleep Well"}) == ("Sleep Well", [])
        assert parse_module_step("Sleep Well") == ("Sleep", ["Well"])

    @pytest.mark.parametrize("step", ["Add Note now", "With Traceback now", "To Payload now", "Log now"])
    def test_parse_module_step_splits_only_at_a_keyword_a_session_can_run(self, step):
        assert parse_module_step(step) == (step, [])

    def test_read_modules_takes_module_names_from_other_files(self, tmp_path):
        caller = _write(tmp_path, "a.yaml", "Modules:\n  - Caller:\n      - Sleep Well\n")
        defined = _write(tmp_path, "b.yaml", "Modules:\n  - Sleep Well:\n      - Sleep 1\n")
        names = self.reader.read_module_names(caller) | self.reader.read_module_names(defined)
        assert names == {"Caller", "Sleep Well"}
        assert self.reader.read_modules(caller, names) == {"Caller": [("Sleep Well", [])]}
