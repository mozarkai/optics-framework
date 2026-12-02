import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from optics_framework.api.flow_control import FlowControl
from optics_framework.common.error import Code, OpticsError, explain
from optics_framework.common.expression import MAX_CHARS
from optics_framework.common.logging_config import internal_logger, mask_secrets, register_secret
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

    def test_2d_list(self, flow_control):
        data = [["col1", "col2"], ["a", "b"], ["c", "d"]]
        assert flow_control.read_data("e", data, "col1 == 'c';select=col2") == ["d"]

    def test_variable_resolved_in_query(self, tmp_path, flow_control):
        (tmp_path / "d.csv").write_text("serial,pkg\nAAA,com.a\nBBB,com.b")
        flow_control.session.config_handler.config.project_path = str(tmp_path)
        flow_control.session.elements.add_element("target", "BBB")
        assert flow_control.read_data("e", "d.csv", "serial == '${target}';select=pkg") == ["com.b"]

    @pytest.mark.parametrize(
        "env_value, expected",
        [
            ("simplevalue", ["simplevalue"]),
            ("12345", ["12345"]),
            ("3.14159", ["3.14159"]),
        ],
    )
    def test_env_scalar(self, flow_control, monkeypatch, env_value, expected):
        monkeypatch.setenv("SCALAR", env_value)
        assert flow_control.read_data("e", "ENV:SCALAR") == expected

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

    def test_env_csv_with_filter(self, flow_control, monkeypatch):
        monkeypatch.setenv("MYCSV", "x,y\n7,8\n9,10")
        assert flow_control.read_data("e", "ENV:MYCSV", "x == '9';select=y") == ["10"]


def _api(flow_control, monkeypatch, fake_response, *, extract=None, jsonpath=None, resp):
    api_def = ApiDefinition(
        name="bar",
        endpoint="/foo",
        request=RequestDefinition(method="GET"),
        expected_result=ExpectedResultDefinition(extract=extract, jsonpath_assertions=jsonpath),
    )
    collection = ApiCollection(name="testcol", base_url="http://dummy", apis={"bar": api_def})
    flow_control.session.apis.collections["testcol"] = collection
    monkeypatch.setattr("requests.request", lambda *a, **kw: resp)


class TestInvokeApi:
    def test_jsonpath_assertion_fails(self, flow_control, monkeypatch, fake_response):
        _api(flow_control, monkeypatch, fake_response,
             jsonpath=[{"path": "$.data.value", "condition": '$ == "99"'}],
             resp=fake_response(json_data={"data": {"value": "42"}}))
        with pytest.raises(AssertionError):
            flow_control.invoke_api("testcol.bar")

    def test_non_json_response_raises(self, flow_control, monkeypatch, fake_response):
        _api(flow_control, monkeypatch, fake_response,
             extract={"foo": "foo"},
             resp=fake_response(json_data=None, text="not json", content_type="text/plain"))
        with pytest.raises(OpticsError, match="API response is not valid JSON"):
            flow_control.invoke_api("testcol.bar")

    def test_redacts_secrets_in_api_log_and_har_without_mutating_wire_request(
        self, flow_control, monkeypatch, fake_response
    ):
        register_secret(flow_control.session.elements.secrets, "token", "SYNTH_REG_SECRET_999")
        sent = []
        resp_payload = {"access_token": "SYNTH_JWT_RESP", "status": "ok", "note": "uses SYNTH_REG_SECRET_999"}
        resp = fake_response(
            json_data=resp_payload,
            text=json.dumps(resp_payload),
        )
        resp.headers["Set-Cookie"] = "sid=SYNTH_SET_COOKIE; HttpOnly"
        resp.headers["X-Trace-Id"] = "trace-77"
        resp.headers["Location"] = "https://auth.example.test/cb?code=1234&token=SYNTH_LOC_TOK&step=done"

        def capture_request(method, url, headers=None, json=None, timeout=None):
            sent.append((method, url, dict(headers or {}), json))
            return resp

        monkeypatch.setattr(requests, "request", capture_request)

        api_def = ApiDefinition(
            name="login",
            endpoint="/v1/auth?api_key=SYNTH_QKEY&sig=SYNTH_QSIG&page=2",
            request=RequestDefinition(
                method="POST",
                headers={
                    "Authorization": "Bearer SYNTH_BEARER_12345",
                    "X-Signature": "SYNTH_HSIG",
                    "X-Correlation-Id": "corr-001",
                },
                body={
                    "username": "alice",
                    "password": "SYNTH_PASSWORD",
                    "oauth": {"client_secret": "SYNTH_CLIENT_SECRET", "grant_type": "password"},
                },
            ),
            expected_result=ExpectedResultDefinition(expected_status=200),
        )
        flow_control.session.apis.collections["testcol"] = ApiCollection(
            name="testcol",
            base_url="https://svc:SYNTH_URL_PASS@api.example.test:8443",
            global_headers={"Cookie": "sess=SYNTH_REQ_COOKIE", "X-API-Key": "SYNTH_GLOBAL_KEY"},
            apis={"login": api_def},
        )

        result = flow_control.invoke_api("testcol.login")
        # Run a second call to verify sequential HAR append integrity
        flow_control.invoke_api("testcol.login")

        out_dir = Path(flow_control.session.config_handler.config.execution_output_path)
        log_lines = (out_dir / "api_details.log").read_text(encoding="utf-8").splitlines()
        har_text = (out_dir / "api_details.har").read_text(encoding="utf-8")
        har_doc = json.loads(har_text)

        secrets = (
            "SYNTH_BEARER_12345", "SYNTH_HSIG", "SYNTH_REQ_COOKIE", "SYNTH_GLOBAL_KEY",
            "SYNTH_QKEY", "SYNTH_QSIG", "SYNTH_URL_PASS", "SYNTH_PASSWORD",
            "SYNTH_CLIENT_SECRET", "SYNTH_SET_COOKIE", "SYNTH_JWT_RESP",
            "SYNTH_REG_SECRET_999", "SYNTH_LOC_TOK",
        )
        for secret in secrets:
            assert secret not in "\n".join(log_lines)
            assert secret not in har_text

        # Non-sensitive diagnostics and return value remain intact
        log_entry = json.loads(log_lines[0])
        assert log_entry["url"] == "https://svc:****@api.example.test:8443/v1/auth?api_key=****&sig=****&page=2"
        assert log_entry["headers"]["X-Correlation-Id"] == "corr-001"
        assert log_entry["body"]["username"] == "alice"
        assert log_entry["response_body"]["status"] == "ok"

        assert har_doc["log"]["version"] == "1.2"
        assert len(har_doc["log"]["entries"]) == 2
        entry = har_doc["log"]["entries"][0]
        assert entry["request"]["url"] == log_entry["url"]
        assert {"name": "page", "value": "2"} in entry["request"]["queryString"]
        assert {"name": "api_key", "value": "****"} in entry["request"]["queryString"]
        assert {"name": "sig", "value": "****"} in entry["request"]["queryString"]
        assert {"name": "Set-Cookie", "value": "****"} in entry["response"]["headers"]
        assert {"name": "X-Trace-Id", "value": "trace-77"} in entry["response"]["headers"]
        assert entry["response"]["redirectURL"] == "https://auth.example.test/cb?code=1234&token=****&step=done"
        assert json.loads(entry["request"]["postData"]["text"])["oauth"] == {
            "client_secret": "****", "grant_type": "password",
        }
        assert json.loads(entry["response"]["content"]["text"]) == {
            "access_token": "****", "status": "ok", "note": "uses ****",
        }

        # Wire HTTP call and invoke_api return contract keep original values
        assert sent[0] == (
            "POST",
            "https://svc:SYNTH_URL_PASS@api.example.test:8443/v1/auth?api_key=SYNTH_QKEY&sig=SYNTH_QSIG&page=2",
            {
                "Cookie": "sess=SYNTH_REQ_COOKIE",
                "X-API-Key": "SYNTH_GLOBAL_KEY",
                "Authorization": "Bearer SYNTH_BEARER_12345",
                "X-Signature": "SYNTH_HSIG",
                "X-Correlation-Id": "corr-001",
            },
            {
                "username": "alice",
                "password": "SYNTH_PASSWORD",
                "oauth": {"client_secret": "SYNTH_CLIENT_SECRET", "grant_type": "password"},
            },
        )
        assert result["headers"]["Set-Cookie"] == "sid=SYNTH_SET_COOKIE; HttpOnly"
        assert result["body"]["access_token"] == "SYNTH_JWT_RESP"

    def test_redacts_plain_text_response_in_log_and_har(self, flow_control, monkeypatch, fake_response):
        register_secret(flow_control.session.elements.secrets, "token", "SYNTH_PLAIN_TOK")
        _api(
            flow_control,
            monkeypatch,
            fake_response,
            resp=fake_response(json_data=None, text="issued token=SYNTH_PLAIN_TOK ok", content_type="text/plain"),
        )
        flow_control.session.apis.collections["testcol"].apis["bar"].expected_result = None
        result = flow_control.invoke_api("testcol.bar")
        assert result["body"] == "issued token=SYNTH_PLAIN_TOK ok"

        out_dir = Path(flow_control.session.config_handler.config.execution_output_path)
        log_entry = json.loads((out_dir / "api_details.log").read_text(encoding="utf-8").splitlines()[0])
        har_doc = json.loads((out_dir / "api_details.har").read_text(encoding="utf-8"))
        assert log_entry["response_body"] == "issued token=**** ok"
        assert har_doc["log"]["entries"][0]["response"]["content"]["text"] == "issued token=**** ok"

    def test_redacts_secrets_in_debug_logs_and_request_exceptions(
        self, flow_control, monkeypatch, fake_response, internal_log
    ):
        orig_level = internal_logger.level
        internal_logger.setLevel(logging.DEBUG)
        try:
            _api(
                flow_control,
                monkeypatch,
                fake_response,
                resp=fake_response(json_data={"ok": True}),
            )
            col = flow_control.session.apis.collections["testcol"]
            col.base_url = "https://svc:SYNTH_ERR_PASS@api.example.test:8443"
            api_def = col.apis["bar"]
            api_def.endpoint = "/v1/login?api_key=SYNTH_ERR_KEY&sig=SYNTH_ERR_SIG&page=2"
            api_def.request.method = "POST"
            api_def.request.headers = {"Authorization": "Bearer SYNTH_DBG_BEARER", "X-Correlation-Id": "corr-9"}
            api_def.request.body = {"username": "bob", "password": "SYNTH_DBG_PASSWORD"}
            api_def.expected_result = None

            flow_control.invoke_api("testcol.bar")
            debug_text = "\n".join(msg for _, msg in internal_log)
            for secret in ("SYNTH_ERR_PASS", "SYNTH_ERR_KEY", "SYNTH_ERR_SIG", "SYNTH_DBG_BEARER", "SYNTH_DBG_PASSWORD"):
                assert secret not in debug_text
            assert "X-Correlation-Id" in debug_text
            assert "corr-9" in debug_text

            internal_log.clear()

            def fail_request(method, url, headers=None, json=None, timeout=None):
                raise requests.exceptions.ConnectionError(
                    f"HTTPSConnectionPool(host='api.example.test', port=8443): "
                    f"Max retries exceeded with url: /v1/login?api_key=SYNTH_ERR_KEY&sig=SYNTH_ERR_SIG&page=2 "
                    f"from {url}"
                )

            monkeypatch.setattr(requests, "request", fail_request)
            with pytest.raises(OpticsError) as caught:
                flow_control.invoke_api("testcol.bar")

            err = caught.value
            full_error = f"{err}\n{explain(err)}\n" + "\n".join(msg for _, msg in internal_log)
            for secret in ("SYNTH_ERR_PASS", "SYNTH_ERR_KEY", "SYNTH_ERR_SIG"):
                assert secret not in full_error
            assert "https://svc:****@api.example.test:8443/v1/login?api_key=****&sig=****&page=2" in err.message
        finally:
            internal_logger.setLevel(orig_level)

    def test_extracted_secret_is_registered_and_masked_in_extraction_logs(
        self, flow_control, monkeypatch, fake_response, internal_log
    ):
        orig_level = internal_logger.level
        internal_logger.setLevel(logging.DEBUG)
        try:
            _api(
                flow_control,
                monkeypatch,
                fake_response,
                extract={"access_token": "access_token", "userId": "userId"},
                resp=fake_response(json_data={"access_token": "SYNTH_EXTRACTED_JWT", "userId": "usr-42"}),
            )
            flow_control.invoke_api("testcol.bar")

            assert flow_control.session.elements.get_first("access_token") == "SYNTH_EXTRACTED_JWT"
            assert "SYNTH_EXTRACTED_JWT" in flow_control.session.elements.secrets
            assert mask_secrets("Authorization: Bearer SYNTH_EXTRACTED_JWT") == "Authorization: Bearer ****"
            log_text = "\n".join(msg for _, msg in internal_log)
            assert "SYNTH_EXTRACTED_JWT" not in log_text
            assert "usr-42" in log_text
        finally:
            internal_logger.setLevel(orig_level)


class TestExpressionCondition:
    def test_no_else_returns_none(self, flow_control):
        run = _module_runner({"modA": ["a"]})
        _register(flow_control, run)
        flow_control.session.elements.add_element("x", "no")
        assert flow_control.condition('${x} == "yes"', "modA") is None
        assert run.calls == []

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


class TestRunLoop:
    @pytest.mark.parametrize(
        "args",
        [
            ("mod", "${foo}", "[1,2]", "${bar}"),  # dangling variable, no iterable
            ("mod", "${foo}", "notalist"),          # iterable is not a list
        ],
    )
    def test_invalid_args_raise(self, flow_control, args):
        with pytest.raises(OpticsError):
            flow_control.run_loop(*args)


def test_condition_requires_at_least_one_pair(flow_control):
    with pytest.raises(OpticsError):
        flow_control.condition()
    with pytest.raises(OpticsError):
        flow_control.condition("only_one")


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
