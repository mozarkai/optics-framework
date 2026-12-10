import contextlib
import logging

import pytest

from optics_framework.common.runner.data_reader import (
    CSVDataReader,
    YAMLDataReader,
    parse_module_step,
)
from optics_framework.common.ai_self_heal import HealRecord
from optics_framework.common.popup_guard import PopupRun
from optics_framework.common.runner.printers import NullResultPrinter
from optics_framework.common.runner.test_runnner import TestRunner as _TestRunner
from tests.units.fakes import FakeSession, Node, Phone, RecordingEvents, phone_keywords


def _write(tmp_path, name, content):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return str(path)


_TOP_LEVEL_SHOP = "collections:\n  shop:\n    name: Shop\n    base_url: http://old\n"


def _under(key: str, collection: str, header: str = "") -> str:
    headers = f"      global_headers:\n        {header}\n" if header else ""
    return f"{key}:\n  collections:\n    {collection}:\n      name: {collection}\n      base_url: http://new\n{headers}"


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

    @pytest.mark.parametrize(("key", "collection", "base_urls"), [
        pytest.param("api", "shop", {"shop": "http://new"}, id="api_naming_a_top_level_collection"),
        pytest.param("api", "orders", {"orders": "http://new"}, id="api_beside_another_top_level_collection"),
        pytest.param("apis", "orders", {"shop": "http://old", "orders": "http://new"}, id="apis_beside_top_level_collections"),
    ])
    def test_read_api_data_reads_an_exact_api_key_alone_beside_top_level_definitions(self, tmp_path, key, collection, base_urls):
        path = _write(tmp_path, "api.yaml", _TOP_LEVEL_SHOP + _under(key, collection))
        read = self.reader.read_api_data(path).collections
        assert {name: found.base_url for name, found in read.items()} == base_urls

    @pytest.mark.parametrize("content", [
        pytest.param(_under("api", "shop", "X-Tenant: eu") + _under("apis", "shop", "X-Tenant: us"), id="the_same_name_under_apis"),
        pytest.param(_under("api", "shop", "X-Tenant: eu") + _under("apis", "shop", "x-tenant: us"), id="another_case_under_apis"),
        pytest.param(_under("apis", "shop", "x-tenant: us") + _under("api", "shop", "X-Tenant: eu"), id="apis_written_before_api"),
    ])
    def test_read_api_data_keeps_the_global_headers_of_an_exact_api_key(self, tmp_path, content):
        read = self.reader.read_api_data(_write(tmp_path, "api.yaml", content)).collections["shop"]
        assert read.global_headers == {"X-Tenant": "eu"}

    @pytest.mark.parametrize("key", ["apis", "API"])
    def test_read_api_data_reads_every_key_an_api_file_is_found_by(self, tmp_path, key):
        path = _write(tmp_path, "api.yaml", f"{key}:\n  collections:\n    c1:\n      name: C1\n      base_url: http://x\n")
        assert set(self.reader.read_api_data(path).collections) == {"c1"}

    @pytest.mark.parametrize(("authorization", "logged"), [
        pytest.param("Bearer project-api-token-7d41", "API collections read from", id="a_header_read"),
        pytest.param("[Bearer project-api-token-7d41]", "headers.Authorization: string_type", id="a_header_refused"),
    ])
    def test_read_api_data_keeps_header_values_out_of_the_log(self, tmp_path, caplog, internal_log, authorization, logged):
        path = _write(tmp_path, "api.yaml", (
            "api:\n  collections:\n    c1:\n      name: C1\n      base_url: http://x\n      apis:\n        login:\n"
            "          name: Login\n          endpoint: /login\n          request:\n            method: GET\n"
            f"            headers:\n              Authorization: {authorization}\n"
        ))
        with caplog.at_level(logging.DEBUG, logger="optics.internal"), contextlib.suppress(ValueError):
            self.reader.read_api_data(path)
        assert any(logged in text for _, text in internal_log)
        assert not [text for _, text in internal_log if "project-api-token" in text]
