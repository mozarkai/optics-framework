import json
from types import SimpleNamespace

import pytest

from optics_framework.api.flow_control import FlowControl
from optics_framework.common.error import Code, OpticsError, explain
from optics_framework.common.expression import MAX_CHARS
from optics_framework.common.models import (
    ApiCollection,
    ApiData,
    ApiDefinition,
    ElementData,
    ExpectedResultDefinition,
    RequestDefinition,
)

_MODULE_CONDITION_BUG = (
    "Module-condition truth is decided by exception-presence, not bool(result) "
    "(mozarkai/optics-framework#385). Remove this marker when the fix lands."
)


class _Modules:
    """Minimal stand-in for the session's module registry."""

    def __init__(self):
        self.modules = {}

    def get_module_definition(self, name):
        return self.modules.get(name)


class _Session:
    def __init__(self, output_dir):
        self.elements = ElementData()
        self.modules = _Modules()
        self.apis = ApiData()
        self.apis.collections = {}
        self.config_handler = SimpleNamespace(
            config=SimpleNamespace(
                execution_output_path=str(output_dir), project_path=None
            )
        )


@pytest.fixture
def flow_control(tmp_path):
    session = _Session(tmp_path)
    return FlowControl(session, {
        "add": lambda a, b: int(a) + int(b),
        "concat": lambda a, b: f"{a}{b}",
    })


def _module_runner(behaviors):
    """Build a fake execute_module from {name: result-list | Exception} and record calls."""
    calls = []

    def run(name):
        calls.append(name)
        outcome = behaviors[name]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    run.calls = calls
    return run


def _register(flow_control, run, *module_names):
    flow_control.execute_module = run
    for name in module_names:
        flow_control.session.modules.modules[name] = object()


class TestEvaluate:
    @pytest.mark.parametrize("expr", ['__import__("os")', "(1).__class__"])
    def test_rejects_unsafe_expression(self, flow_control, expr):
        with pytest.raises(OpticsError):
            flow_control.evaluate("${result}", expr)

    def test_unescapes_literal_var_ref(self, flow_control):
        assert flow_control.evaluate("${e}", "'$${lit}'") == "${lit}"
        assert flow_control.session.elements.get_first("e") == "${lit}"
        flow_control.session.elements.add_element("lit", "VALUE")
        assert flow_control.evaluate("${e}", "'$${lit}'") == "${lit}"
        assert flow_control.session.elements.get_first("e") == "${lit}"
        assert flow_control.evaluate("${e}", "'$${a\'b}'") == "${a'b}"
        assert flow_control.session.elements.get_first("e") == "${a'b}"


class TestReadData:
    def test_json_single_object(self, tmp_path, flow_control):
        (tmp_path / "s.json").write_text(json.dumps({"serialId": "123", "foo": "bar"}))
        flow_control.session.config_handler.config.project_path = str(tmp_path)
        assert flow_control.read_data("e", "s.json", "select=serialId") == ["123"]

    def test_variable_resolved_in_query(self, tmp_path, flow_control):
        (tmp_path / "d.csv").write_text("serial,pkg\nAAA,com.a\nBBB,com.b")
        flow_control.session.config_handler.config.project_path = str(tmp_path)
        flow_control.session.elements.add_element("target", "BBB")
        assert flow_control.read_data("e", "d.csv", "serial == '${target}';select=pkg") == ["com.b"]

    @pytest.mark.parametrize("source", ["csv", "env_csv", "json", "env_json"])
    @pytest.mark.parametrize(
        "query, expected",
        [
            ("user == 'asha';select=pin", "0042"),
            ("user == 'asha';select=phone", "+919876543210"),
            ("user == 'asha';select=amount", "10.50"),
            ("user == 'ravi';select=amount", "7"),
            ("user == 'asha';select=note", ""),
            ("user == 'ravi';select=note", "NA"),
            ("pin == '0042';select=user", "asha"),
        ],
    )
    def test_a_cell_keeps_the_text_of_its_source(self, tmp_path, flow_control, monkeypatch, source, query, expected):
        as_csv = "user,pin,phone,amount,note\nasha,0042,+919876543210,10.50,\nravi,1234,+14155550100,7,NA\n"
        as_json = (
            '[{"user": "asha", "pin": "0042", "phone": "+919876543210", "amount": 10.50, "note": null},'
            ' {"user": "ravi", "pin": "1234", "phone": "+14155550100", "amount": 7, "note": "NA"}]'
        )
        (tmp_path / "people.csv").write_text(as_csv)
        (tmp_path / "people.json").write_text(as_json)
        monkeypatch.setenv("PEOPLE_CSV", as_csv)
        monkeypatch.setenv("PEOPLE_JSON", as_json)
        flow_control.session.config_handler.config.project_path = str(tmp_path)
        path = {"csv": "people.csv", "env_csv": "ENV:PEOPLE_CSV", "json": "people.json", "env_json": "ENV:PEOPLE_JSON"}[source]
        assert flow_control.read_data("e", path, query) == [expected]

    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ('serial == "${target}";select=pkg', ["com.b"]),
            ("serial == 'pre_${target}';select=pkg", ["com.pre"]),
            ('serial == "pre_${target}";select=pkg', ["com.pre"]),
            ("serial == '$${literal}';select=pkg", ["com.lit"]),
            ('serial == "$${target}";select=pkg', ["com.esc_target"]),
            ("serial == '${target}';select=${col}", ["com.b"]),
            ('serial == "${quoted_val}";select=${col}', ["com.quote"]),
            ("left == ${a'b} and right == '${target}';select=pkg", ["com.ab"]),
            ('left == "$${a\'b}" and right == \'${target}\';select=pkg', ["com.esc_ab"]),
            ("left == '$${a\'b}' and right == '${target}';select=pkg", ["com.esc_ab"]),
            ("left == 'a\\\\' and right == '${target}';select=pkg", ["com.bs"]),
            ("serial == 'a\\${n_val}';select=pkg", ["com.bs_n"]),
            ("serial == 'a\\\\${n_val}';select=pkg", ["com.bs_n"]),
            ("serial == 'a\\${sq_val}';select=pkg", ["com.bs_sq"]),
            ("serial == 'a\\$${literal}';select=pkg", ["com.bs_lit"]),
            ("`${serial_col}` == 'BBB';select=pkg", ["com.b"]),
        ],
    )
    def test_query_variable_quoting_escaping_and_select(self, flow_control, query, expected):
        data = [
            ["serial", "left", "right", "pkg"],
            ["BBB", "", "", "com.b"],
            ["pre_BBB", "", "", "com.pre"],
            ["${literal}", "", "", "com.lit"],
            ["${target}", "", "", "com.esc_target"],
            ['a"b', "", "", "com.quote"],
            ["", "AAA", "BBB", "com.ab"],
            ["", "${a'b}", "BBB", "com.esc_ab"],
            ["", "a\\", "BBB", "com.bs"],
            ["a\\n", "", "", "com.bs_n"],
            ["a\\'", "", "", "com.bs_sq"],
            ["a\\${literal}", "", "", "com.bs_lit"],
        ]
        flow_control.session.elements.add_element("target", "BBB")
        flow_control.session.elements.add_element("col", "pkg")
        flow_control.session.elements.add_element("serial_col", "serial")
        flow_control.session.elements.add_element("quoted_val", 'a"b')
        flow_control.session.elements.add_element("a'b", "AAA")
        flow_control.session.elements.add_element("n_val", "n")
        flow_control.session.elements.add_element("sq_val", "'")
        assert flow_control.read_data("e", data, query) == expected

    def test_query_variable_rejects_embedded_backtick_in_identifier(self, flow_control):
        data = [["serial", "pkg"], ["BBB", "com.b"]]
        flow_control.session.elements.add_element("bad_col", "serial` == 'BBB' or `pkg")
        with pytest.raises(OpticsError) as err:
            flow_control.read_data("e", data, "`${bad_col}` == 'BBB';select=pkg")
        assert err.value.code == Code.E0403


def _api(flow_control, monkeypatch, fake_response, *, extract=None, jsonpath=None, resp):
    api_def = ApiDefinition(
        name="bar",
        endpoint="/foo",
        request=RequestDefinition(method="GET"),
        expected_result=ExpectedResultDefinition(extract=extract, jsonpath_assertions=jsonpath),
    )
    collection = ApiCollection(name="testcol", base_url="http://dummy", apis={"bar": api_def})
    flow_control.session.apis.collections["testcol"] = collection
    monkeypatch.setattr("requests.Session.request", lambda *a, **kw: resp)


class TestInvokeApi:
    @pytest.mark.parametrize(
        ("base", "endpoint", "timeout", "expected_url", "expected_timeout"),
        [
            ("http://dummy/v1/", "/${resource}?limit=2", 7, "http://dummy/v1/orders?limit=2", 7),
            ("http://dummy/v1", "orders", None, "http://dummy/v1/orders", 30),
            ("http://dummy/v1", "HTTPS://other.test/orders", None, "HTTPS://other.test/orders", 30),
            ("http://dummy/v1", "//other.test/orders", None, "http://dummy/v1/other.test/orders", 30),
            ("http://dummy/v1", "?limit=2", None, "http://dummy/v1?limit=2", 30),
            ("http://dummy/v1", "#details", None, "http://dummy/v1#details", 30),
            ("http://dummy/v1", "", None, "http://dummy/v1", 30),
        ],
    )
    def test_request_preserves_base_path_and_uses_configured_timeout(
        self, flow_control, monkeypatch, fake_response, base, endpoint, timeout, expected_url, expected_timeout,
    ):
        response = fake_response(json_data={"ok": True})
        _api(flow_control, monkeypatch, fake_response, resp=response)
        collection = flow_control.session.apis.collections["testcol"]
        collection.base_url = base
        api = collection.apis["bar"]
        api.endpoint = endpoint
        api.request.timeout = timeout
        flow_control.session.elements.add_element("resource", "orders")
        calls = []

        def request(_self, _method, url, *, headers, json, timeout, allow_redirects=False):
            calls.append((url, timeout))
            return response

        monkeypatch.setattr("requests.Session.request", request)

        assert flow_control.invoke_api("testcol.bar")["body"] == {"ok": True}
        assert calls == [(expected_url, expected_timeout)]

    @pytest.mark.parametrize("bad_timeout", [0, -5])
    def test_nonpositive_timeout_is_rejected_at_model_and_before_sending_request(
        self, flow_control, monkeypatch, fake_response, bad_timeout,
    ):
        with pytest.raises(ValueError, match="greater than 0"):
            RequestDefinition(method="GET", timeout=bad_timeout)

        _api(flow_control, monkeypatch, fake_response, resp=fake_response(json_data={"ok": True}))
        api = flow_control.session.apis.collections["testcol"].apis["bar"]
        api.request.timeout = bad_timeout
        monkeypatch.setattr("requests.Session.request", lambda *a, **kw: pytest.fail("An invalid request was sent"))

        with pytest.raises(OpticsError, match="timeout must be greater than zero") as error:
            flow_control.invoke_api("testcol.bar")

        assert error.value.code == Code.E0503
        assert "api_details.log" not in (explain(error.value).hint or "")


class TestExpressionCondition:
    def test_a_variable_inside_quotes_is_refused(self, flow_control):
        run = _module_runner({"modA": ["ran:modA"], "modElse": ["ran:modElse"]})
        _register(flow_control, run)
        flow_control.session.elements.add_element("x", "foo")
        with pytest.raises(OpticsError) as excinfo:
            flow_control.condition("'${x}' == 'foo'", "modA", "modElse")
        assert excinfo.value.code == Code.E0403
        assert run.calls == []

    @pytest.mark.parametrize("cond", [
        "${count} == 3", "${count} < 10", "${ratio} > 0.5", "${count} in [1, 2, 3]", '${code} == "007"', "${code} != 7",
        '${count} == "3"',
    ])
    def test_a_stored_number_compares_as_a_number(self, flow_control, cond):
        run = _module_runner({"modA": ["ran:modA"]})
        _register(flow_control, run)
        flow_control.evaluate("${count}", "1 + 2")
        flow_control.session.elements.add_element("ratio", "0.75")
        flow_control.session.elements.add_element("code", "007")
        assert flow_control.condition(cond, "modA") == ["ran:modA"]

    @pytest.mark.parametrize("terms, reason", [(MAX_CHARS // 2 + 1, "longer than"), (40_000, "nested too deeply")])
    def test_a_huge_condition_is_refused_by_the_evaluator(self, flow_control, terms, reason):
        run = _module_runner({"modA": ["ran:modA"]})
        _register(flow_control, run)
        flow_control.session.elements.add_element("x", "1")
        with pytest.raises(OpticsError) as excinfo:
            flow_control.condition("${x} == " + "1+" * terms + "1", "modA")
        assert excinfo.value.code == Code.E0406
        assert reason in excinfo.value.message
        assert run.calls == []


@pytest.mark.parametrize("cond, els, result", [
    (["c"], ["E"], ["T"]),
    (RuntimeError("boom"), ["E"], ["E"]),
    pytest.param([], ["E"], ["E"], marks=pytest.mark.xfail(reason=_MODULE_CONDITION_BUG, strict=True)),
], ids=["truthy runs target", "raising runs else", "falsy runs else"])
def test_a_module_condition_runs_the_target_only_when_the_module_holds(flow_control, cond, els, result):
    modules = {"cond": cond, "target": ["T"], **({"els": els} if els else {})}
    run = _module_runner(modules)
    _register(flow_control, run, *modules)
    assert flow_control.condition(*modules) == result
    assert ("target" in run.calls) == (result == ["T"])


class TestDateEvaluate:
    @pytest.mark.parametrize(
        "input_date, expression, out_fmt, expected",
        [
            ("2025-08-14", "+1 day", "%d %B", "15 August"),
            ("2025-08-14", "-2 days", "%d %B", "12 August"),
            ("2025-08-14", "today", "%Y-%m-%d", "2025-08-14"),
            ("08/14/2025", "+1 day", "%Y-%m-%d", "2025-08-15"),
        ],
    )
    def test_valid_expressions(self, flow_control, input_date, expression, out_fmt, expected):
        result = flow_control.date_evaluate("${d}", input_date, expression, out_fmt)
        assert result == expected
        assert flow_control.session.elements.get_first("d") == expected


@pytest.mark.parametrize(
    ("raw_val", "expected_default"),
    [
        ('[{"a":"1"},{"a":"2"}]', ["['1']", "['2']"]),
        ("a,b\n1,2\n3,4", ["['1', '2']", "['3', '4']"]),
        ('"quoted"', ["quoted"]),
    ],
    ids=["json_rows", "csv_rows", "quoted_json_string"],
)
def test_read_data_env_without_query_keeps_json_and_csv_parsing(flow_control, monkeypatch, raw_val, expected_default):
    monkeypatch.setenv("PARSED_ENV_VAR", raw_val)
    assert flow_control.read_data("${parsed}", "ENV:PARSED_ENV_VAR") == expected_default


@pytest.mark.parametrize(
    "secret_value",
    ['"quoted"', "a,b\n1,2\n3,4"],
    ids=["quoted", "csv_like"],
)
def test_read_data_env_with_raw_query_preserves_value_verbatim(flow_control, monkeypatch, secret_value):
    monkeypatch.setenv("RAW_SECRET_VAR", secret_value)
    assert flow_control.read_data("${secret_pw}", "ENV:RAW_SECRET_VAR", "raw") == [secret_value]
    assert flow_control.session.elements.get_first("secret_pw") == secret_value
