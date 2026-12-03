import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.runner.data_reader import (
    CSVDataReader,
    YAMLDataReader,
    merge_dicts,
    parse_module_step,
    read_popup_rules,
)
from tests.units.popup_helpers import rule, rule_dict


def _write(tmp_path, name, content):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return str(path)


def _with_schema(json_schema: str) -> str:
    """One API collection whose only API checks the response against ``json_schema``, a YAML flow mapping."""
    return (
        "    c1:\n      name: C1\n      base_url: http://x\n      apis:\n        a1:\n          name: A1\n"
        "          endpoint: /a\n          request:\n            method: GET\n          expected_result:\n"
        f"            json_schema: {json_schema}\n"
    )


class _SchemaHost(BaseHTTPRequestHandler):
    """Serves a valid schema at any path and counts the requests for one."""

    def do_GET(self):
        self.server.requests += 1
        body = b'{"type": "object"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/schema+json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class TestCSVDataReader:
    reader = CSVDataReader()

    def test_read_modules_skips_rows_missing_name_or_step(self, tmp_path):
        path = _write(tmp_path, "m.csv", "module_name,module_step,param_1\nM,Launch App,\n,Sleep,1\nM,,2\n")
        assert self.reader.read_modules(path) == {"M": [("Launch App", [])]}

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

    def test_read_error_definitions_parses_and_skips_incomplete(self, tmp_path):
        path = _write(
            tmp_path, "err.csv",
            "error_code,match_string,description,severity\n"
            "E1,Session expired,Auth error,high\n"
            ",no code,skipped,low\n"
            "E2,,skipped too,low\n",
        )
        result = self.reader.read_error_definitions(path)
        assert result == {
            "E1": {"match_string": "Session expired", "description": "Auth error", "severity": "high"}
        }


class TestYAMLDataReader:
    reader = YAMLDataReader()

    def test_read_file_swallows_malformed_yaml(self, tmp_path):
        path = _write(tmp_path, "bad.yaml", "key: [unclosed\n  : :\n")
        assert self.reader.read_file(path) == {}

    def test_read_test_cases(self, tmp_path):
        path = _write(tmp_path, "tc.yaml", "Test Cases:\n  - Login:\n      - M1\n      - M2\n")
        assert self.reader.read_test_cases(path) == {"Login": ["M1", "M2"]}

    def test_read_modules_splits_on_variable(self, tmp_path):
        path = _write(tmp_path, "m.yaml", "Modules:\n  - M:\n      - Press Element ${btn}\n      - Sleep\n")
        assert self.reader.read_modules(path) == {
            "M": [("Press Element", ["${btn}"]), ("Sleep", [])]
        }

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

    def test_read_elements_single_and_list_values(self, tmp_path):
        path = _write(
            tmp_path, "e.yaml",
            "Elements:\n  single: loginBtn\n  fallback:\n    - //a\n    - //b\n",
        )
        assert self.reader.read_elements(path) == {
            "single": ["loginBtn"],
            "fallback": ["//a", "//b"],
        }

    @pytest.mark.parametrize("collection, reason", [
        ("    col1:\n      missing: required\n", "col1.name"),
        (_with_schema("{properties: {id: {type: integr}}}"), "not a valid JSON Schema at $.properties.id.type"),
        (_with_schema('{properties: {user: {$ref: "#/$defs/Missing"}}}'), "$ref #/$defs/Missing is not in the schema"),
        (_with_schema('{type: object, $ref: "#/type"}'),
         "$ref #/type does not point at a valid schema: 'object' is not of type 'object', 'boolean'"),
        (_with_schema('{$ref: "#/x-hidden", x-hidden: {$ref: "#/$defs/Missing"}}'),
         "$ref #/$defs/Missing is not in the schema"),
    ])
    def test_read_api_data_invalid_structure_raises(self, tmp_path, collection, reason):
        path = _write(tmp_path, "api.yaml", "api:\n  collections:\n" + collection)
        with pytest.raises(ValueError, match="Invalid API data structure") as caught:
            self.reader.read_api_data(path)
        assert reason in str(caught.value)

    @pytest.mark.parametrize("json_schema, long_text, explanation", [
        ('{$ref: "#/$defs/' + "m" * 5000 + '"}', "m" * 5000, "is not in the schema"),
        ("{type: " + "t" * 5000 + "}", "t" * 5000, "is not valid under any of the given schemas"),
    ])
    def test_read_api_data_names_a_bad_schema_without_repeating_its_long_text(
        self, tmp_path, json_schema, long_text, explanation,
    ):
        path = _write(tmp_path, "api.yaml", "api:\n  collections:\n" + _with_schema(json_schema))
        with pytest.raises(ValueError, match="Invalid API data structure") as caught:
            self.reader.read_api_data(path)
        assert (long_text in str(caught.value), explanation in str(caught.value)) == (False, True)

    @pytest.mark.parametrize("json_schema, loaded", [
        ('{$defs: {User: {type: object}, Never: false},'
         ' properties: {user: {$ref: "#/$defs/User"}, legacy: {$ref: "#/$defs/Never"}}}',
         {"$defs": {"User": {"type": "object"}, "Never": False},
          "properties": {"user": {"$ref": "#/$defs/User"}, "legacy": {"$ref": "#/$defs/Never"}}}),
        ('{$ref: "#/x-node", x-node: {type: object, properties: {child: {$ref: "#/x-node"}}}}',
         {"$ref": "#/x-node", "x-node": {"type": "object", "properties": {"child": {"$ref": "#/x-node"}}}}),
    ])
    def test_read_api_data_keeps_a_schema_whose_refs_all_resolve(self, tmp_path, json_schema, loaded):
        api = self.reader.read_api_data(_write(tmp_path, "api.yaml", "api:\n  collections:\n" + _with_schema(json_schema)))
        assert api.collections["c1"].apis["a1"].expected_result.json_schema == loaded

    def test_read_api_data_never_downloads_a_schema(self, tmp_path):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _SchemaHost)
        server.requests = 0
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/user.json"
        path = _write(tmp_path, "api.yaml", "api:\n  collections:\n" + _with_schema(f'{{$ref: "{url}"}}'))
        try:
            with pytest.raises(ValueError, match="Invalid API data structure") as caught:
                self.reader.read_api_data(path)
        finally:
            server.shutdown()
            server.server_close()
        assert (f"$ref {url} is not in the schema" in str(caught.value), server.requests) == (True, 0)

    def test_read_api_data_merges_into_existing(self, tmp_path):
        first = _write(
            tmp_path, "a.yaml",
            "api:\n  collections:\n    c1:\n      name: C1\n      base_url: http://x\n"
            "      apis:\n        a1:\n          name: A1\n          endpoint: /a\n          request:\n            method: GET\n",
        )
        second = _write(
            tmp_path, "b.yaml",
            "api:\n  collections:\n    c2:\n      name: C2\n      base_url: http://y\n"
            "      apis:\n        a2:\n          name: A2\n          endpoint: /b\n          request:\n            method: POST\n",
        )
        existing = self.reader.read_api_data(first)
        merged = self.reader.read_api_data(second, existing_api_data=existing)
        assert set(merged.collections) == {"c1", "c2"}


class TestMergeDicts:
    def test_second_source_wins_on_duplicate(self):
        assert merge_dicts({"a": 1}, {"a": 2}, "modules") == {"a": 2}


class TestReadPopupRules:
    @pytest.mark.parametrize(("content", "rules"), [
        pytest.param("[]", [], id="an empty list"),
        pytest.param(json.dumps([rule_dict()]), [rule()], id="one rule"),
    ])
    def test_read_popup_rules(self, tmp_path, content, rules):
        assert read_popup_rules(_write(tmp_path, "popup_rules.json", content)) == rules

    @pytest.mark.parametrize(("content", "problem"), [
        pytest.param("", "cannot read popup rules (Expecting value: line 1 column 1 (char 0))", id="an empty file"),
        pytest.param("{not json",
                     "cannot read popup rules (Expecting property name enclosed in double quotes: line 1 column 2 (char 1))",
                     id="text that is not JSON"),
        pytest.param(json.dumps({"name": "x"}), "popup_rules: expected a list of rules", id="one rule not in a list"),
        pytest.param(json.dumps([{"name": "x"}]), "popup_rules['x'].detect: Field required", id="a rule with no detect"),
    ])
    def test_read_popup_rules_refuses(self, tmp_path, content, problem):
        path = _write(tmp_path, "popup_rules.json", content)
        with pytest.raises(OpticsError) as caught:
            read_popup_rules(path)
        assert (caught.value.code, caught.value.message) == (Code.E0501, f"{path}: {problem}")

    def test_read_popup_rules_from_a_missing_file(self, tmp_path):
        path = str(tmp_path / "popup_rules.json")
        with pytest.raises(OpticsError) as caught:
            read_popup_rules(path)
        assert (caught.value.code, caught.value.message) == (
            Code.E0501, f"{path}: cannot read popup rules ([Errno 2] No such file or directory: {path!r})")
