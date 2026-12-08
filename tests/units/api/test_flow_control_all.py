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
    @pytest.mark.parametrize("expr", ['__import__("os")', "open('x')", "(1).__class__"])
    def test_rejects_unsafe_expression(self, flow_control, expr):
        with pytest.raises(OpticsError):
            flow_control.evaluate("${result}", expr)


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
        ("expected_status", "jsonpath", "expected_code", "expect_log_hint", "reason"),
        [
            (201, None, "E0410", True, "returned status 200, expected 201"),
            (None, "$.data.value", "E0410", True, "JSONPath assertion failed"),
            (None, "$.missing", "E0410", True, "found no match"),
            (None, "$.[", "E0503", False, "Error evaluating JSONPath assertion"),
        ],
    )
    def test_response_assertion_failures_use_optics_error(
        self, flow_control, monkeypatch, fake_response, expected_status, jsonpath, expected_code, expect_log_hint, reason,
    ):
        assertions = [{"path": jsonpath, "condition": '$ == "99"'}] if jsonpath else None
        _api(flow_control, monkeypatch, fake_response,
             jsonpath=assertions, resp=fake_response(json_data={"data": {"value": "42"}}))
        api = flow_control.session.apis.collections["testcol"].apis["bar"]
        api.expected_result.expected_status = expected_status

        with pytest.raises(OpticsError, match=reason) as error:
            flow_control.invoke_api("testcol.bar")

        assert error.value.code == Code(expected_code)
        hint = explain(error.value).hint or ""
        assert ("api_details.log" in hint) is expect_log_hint

    @pytest.mark.parametrize(
        ("base", "endpoint", "timeout", "expected_url", "expected_timeout"),
        [
            ("http://dummy/v1/", "/${resource}?limit=2", 7, "http://dummy/v1/orders?limit=2", 7),
            ("http://dummy/v1", "orders", None, "http://dummy/v1/orders", 30),
            ("http://dummy/v1", "https://other.test/orders", None, "https://other.test/orders", 30),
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

    def test_tuple_values_in_request_params_resolve_placeholders_and_keep_type(
        self, flow_control, monkeypatch, fake_response,
    ):
        response = fake_response(json_data={"ok": True})
        _api(flow_control, monkeypatch, fake_response, resp=response)
        api = flow_control.session.apis.collections["testcol"].apis["bar"]
        api.request.params = {"tag": ("${resource}", "static"), "token": ("${unregistered}",)}
        flow_control.session.elements.add_element("resource", "a+b&c")
        flow_control.session.elements.add_element("unregistered", "tup+sec&1")
        calls = []

        def request(_self, _method, url, *, headers, json, timeout, allow_redirects=False):
            calls.append(url)
            return response

        monkeypatch.setattr("requests.Session.request", request)

        resolved = flow_control._resolve_placeholders(("hello_${resource}", "${resource}"))
        assert resolved == ("hello_a+b&c", "a+b&c")
        assert isinstance(resolved, tuple)
        assert flow_control.invoke_api("testcol.bar")["body"] == {"ok": True}
        assert calls == ["http://dummy/foo?tag=a%2Bb%26c&tag=static&token=tup%2Bsec%261"]
        assert "tup+sec&1" in flow_control.session.elements.secrets
        assert "tup%2Bsec%261" in flow_control.session.elements.secrets

    def test_artifact_writers_mask_process_wide_secrets_in_non_secret_query_params(
        self, flow_control, monkeypatch, fake_response, tmp_path,
    ):
        from optics_framework.common import logging_config

        secret_value = "cfg+sec&99"
        monkeypatch.setattr(logging_config, "_config_secrets", frozenset({secret_value}))
        monkeypatch.setattr(logging_config, "_process_order", (secret_value,))
        flow_control.config_handler.config.execution_output_path = str(tmp_path)
        response = fake_response(json_data={"ok": True})
        _api(flow_control, monkeypatch, fake_response, resp=response)
        api = flow_control.session.apis.collections["testcol"].apis["bar"]
        api.request.params = {"q": "${cfg_val}"}
        flow_control.session.elements.add_element("cfg_val", secret_value)
        sent_urls = []
        debug_messages = []

        def request(_self, _method, url, *, headers, json, timeout, allow_redirects=False):
            sent_urls.append(url)
            return response

        monkeypatch.setattr("requests.Session.request", request)
        monkeypatch.setattr(logging_config.internal_logger, "debug", debug_messages.append)

        assert flow_control.invoke_api("testcol.bar")["body"] == {"ok": True}
        assert sent_urls == ["http://dummy/foo?q=cfg%2Bsec%2699"]
        assert any("q=****" in msg for msg in debug_messages)
        assert all(secret_value not in msg and "cfg%2Bsec%2699" not in msg for msg in debug_messages)

        api_log = (tmp_path / "api_details.log").read_text(encoding="utf-8")
        assert secret_value not in api_log
        assert "cfg%2Bsec%2699" not in api_log
        assert "q=****" in api_log

        har_req = json.loads((tmp_path / "api_details.har").read_text(encoding="utf-8"))["log"]["entries"][0]["request"]
        assert "cfg%2Bsec%2699" not in har_req["url"]
        assert "q=****" in har_req["url"]
        assert har_req["queryString"] == [{"name": "q", "value": "****"}]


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
        '${count} == "3"', '${count} in ["2", "3"]',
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
    pytest.param([], None, None, marks=pytest.mark.xfail(reason=_MODULE_CONDITION_BUG, strict=True)),
], ids=["truthy runs target", "raising runs else", "falsy runs else", "falsy without else"])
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
    ['"quoted"', "[1,2]", "a\nb", "a,b\n1,2\n3,4"],
    ids=["quoted", "json_list", "multiline", "csv_like"],
)
def test_read_data_env_with_raw_query_preserves_value_verbatim(flow_control, monkeypatch, secret_value):
    monkeypatch.setenv("RAW_SECRET_VAR", secret_value)
    assert flow_control.read_data("${secret_pw}", "ENV:RAW_SECRET_VAR", "raw") == [secret_value]
    assert flow_control.session.elements.get_first("secret_pw") == secret_value
