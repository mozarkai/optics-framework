import asyncio
import base64
import pathlib
import tempfile
import threading
from typing import Any

import pytest
from fastapi.testclient import TestClient

from optics_framework.api.flow_control import FlowControl
from optics_framework.common import expose_api
from optics_framework.common.config_handler import Config
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.execution import ExecutionEngine, ExecutionParams
from optics_framework.common.factories import DeviceFactory
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.models import (
    ElementData,
    KeywordNode,
    SessionState,
    SessionStatus,
    TemplateData,
)
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.session_manager import (
    MAX_INLINE_TEMPLATE_BYTES,
    InMemorySessionStore,
    SessionManager,
    SessionOwnedElsewhere,
    resolve_driver_binding,
)
from optics_framework.optics import Optics
from tests.units.popup_helpers import rule_dict


class _DummyDriver(DriverInterface):
    supports_session_migration = False

    def __init__(self, *, migratable: bool = False, fail_strict: bool = False):
        self.supports_session_migration = migratable
        self.fail_strict = fail_strict
        self.terminated = False
        self.detached = False
        self.reattached_with = None

    def launch_app(self, app_identifier=None, app_activity=None, event_name=None):
        return "drv-1"

    def launch_other_app(self, app_name, event_name):
        pass

    def get_app_version(self):
        return "1.0"

    def press_coordinates(self, coor_x, coor_y, event_name=None):
        pass

    def press_element(self, element, repeat, event_name=None):
        pass

    def press_percentage_coordinates(self, percentage_x, percentage_y, repeat, event_name=None):
        pass

    def enter_text(self, text, event_name=None):
        pass

    def enter_text_element(self, element, text, event_name=None):
        pass

    def enter_text_keyboard(self, text, event_name=None):
        pass

    def press_keycode(self, keycode, event_name=None):
        pass

    def enter_text_using_keyboard(self, input_text, event_name=None):
        pass

    def clear_text(self, event_name=None):
        pass

    def clear_text_element(self, element, event_name=None):
        pass

    def swipe(self, x_coor, y_coor, direction, swipe_length, event_name=None):
        pass

    def swipe_percentage(self, x_percentage, y_percentage, direction, swipe_percentage, event_name=None):
        pass

    def swipe_element(self, element, direction, swipe_length, event_name=None):
        pass

    def scroll(self, direction, duration, event_name=None):
        pass

    def get_text_element(self, element):
        return ""

    def force_terminate_app(self, app_name, event_name=None):
        pass

    def terminate(self):
        self.terminated = True

    def get_driver_session_id(self):
        return "drv-session-123"

    def pixel_to_percentage(self, x, y):
        return (0.0, 0.0)

    def percentage_to_pixel(self, x_pct, y_pct):
        return (0, 0)

    def execute_script(self, script, *args):
        return None

    def get_reattach_params(self):
        if not self.supports_session_migration:
            return {}
        return {
            "endpoint": "http://127.0.0.1:4723",
            "device_id": "emulator-5554",
            "reattach_handle": "drv-session-123",
        }

    def detach(self):
        if not self.supports_session_migration:
            self.terminate()
            return
        self.detached = True

    def reattach(self, reattach_params, *, strict=True):
        if not self.supports_session_migration or self.fail_strict:
            if strict:
                raise OpticsError(Code.E0105, message="Strict reattach failed")
            return
        self.reattached_with = (reattach_params, strict)


def test_a_session_that_cannot_start_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))
    (tmp_path / "temp").mkdir()
    output = str(tmp_path / "output")
    manager = SessionManager()
    config = Config(driver_sources=[{"nodriver": {"enabled": True}}], execution_output_path=output)
    with pytest.raises(OpticsError) as caught:
        manager.create_session(config, None, None, None, None)
    assert caught.value.code == Code.E0601
    assert list((tmp_path / "temp").iterdir()) == []

    session_id = manager.create_session(Config(execution_output_path=output), None, None, None, None)
    manager.terminate_session(session_id)
    assert sorted(path.name for path in (tmp_path / "output").glob("junit_output*.xml")) == ["junit_output.xml"]


def test_session_store_rehydrates_across_managers(tmp_path):
    store = InMemorySessionStore()
    manager_a = SessionManager(store=store, instance_id="inst-a")
    manager_b = SessionManager(store=store, instance_id="inst-b")

    config = Config(execution_output_path=str(tmp_path / "out"))
    sid = manager_a.create_session(config, None, None, None, None)
    assert sid in manager_a.sessions
    assert sid not in manager_b.sessions

    manager_a._local_runtimes.pop(sid)
    rehydrated = manager_b.get_or_rehydrate(sid)
    assert rehydrated is not None
    assert rehydrated.session_id == sid
    assert rehydrated.state.owner_instance_id == "inst-b"
    assert rehydrated.state.status == SessionStatus.ACTIVE
    manager_b.terminate_session(sid)
    assert store.get_state(sid) is None


def test_sticky_driver_refuses_migration_and_terminates_on_detach(tmp_path):
    manager = SessionManager()
    sid = manager.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)
    sticky_drv = _DummyDriver(migratable=False)
    manager.sessions[sid].driver = InstanceFallback([sticky_drv])

    with pytest.raises(OpticsError) as caught:
        manager.migrate_session(sid)
    assert caught.value.code == Code.E0105

    detached_state = manager.detach_session(sid)
    assert detached_state.status == SessionStatus.DETACHED
    assert sticky_drv.terminated is True
    assert sticky_drv.detached is False


def test_migratable_driver_detach_and_strict_reattach(tmp_path, monkeypatch):
    store = InMemorySessionStore()
    manager_a = SessionManager(store=store, instance_id="inst-a")
    manager_b = SessionManager(store=store, instance_id="inst-b")

    sid = manager_a.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)
    drv_a = _DummyDriver(migratable=True)
    manager_a.sessions[sid].driver = InstanceFallback([drv_a])

    migrated_state = manager_a.migrate_session(sid)
    assert migrated_state.status == SessionStatus.DETACHED
    assert migrated_state.driver_binding.migratable is True
    assert migrated_state.driver_binding.reattach_params["reattach_handle"] == "drv-session-123"
    assert drv_a.detached is True
    assert drv_a.terminated is False
    assert sid not in manager_a.sessions

    drv_b = _DummyDriver(migratable=True)
    monkeypatch.setattr(
        OpticsBuilder,
        "instantiate_driver",
        lambda self, reattach_params=None, strict=False: (
            drv_b.reattach(reattach_params, strict=strict) or InstanceFallback([drv_b])
            if reattach_params is not None
            else InstanceFallback([drv_b])
        ),
    )
    # Enable a driver source in stored config so _open calls instantiate_driver
    stored = store.get_state(sid)
    stored.config["driver_sources"] = [{"appium": {"enabled": True, "url": "http://127.0.0.1:4723"}}]
    store.save_state(stored)

    rehydrated = manager_b.get_or_rehydrate(sid)
    assert rehydrated is not None
    assert drv_b.reattached_with == (migrated_state.driver_binding.reattach_params, True)


def test_strict_attach_failure_raises_without_silent_launch(tmp_path, monkeypatch):
    store = InMemorySessionStore()
    manager = SessionManager(store=store, instance_id="inst-b")
    state = SessionState(
        session_id="sid-strict-fail",
        status=SessionStatus.DETACHED,
        config=Config(
            driver_sources=[{"appium": {"enabled": True, "url": "http://127.0.0.1:4723"}}],
            execution_output_path=str(tmp_path / "out"),
        ).model_dump(),
    )
    state.driver_binding.migratable = True
    state.driver_binding.reattach_params = {"reattach_handle": "stale-handle"}
    store.save_state(state)

    failing_drv = _DummyDriver(migratable=True, fail_strict=True)
    monkeypatch.setattr(
        OpticsBuilder,
        "instantiate_driver",
        lambda self, reattach_params=None, strict=False: failing_drv.reattach(reattach_params, strict=strict),
    )

    with pytest.raises(OpticsError) as caught:
        manager.get_or_rehydrate("sid-strict-fail")
    assert caught.value.code == Code.E0105
    assert "sid-strict-fail" not in manager.sessions


def test_export_import_round_trip_with_inline_templates(tmp_path):
    manager_a = SessionManager(instance_id="inst-a")
    manager_b = SessionManager(instance_id="inst-b")

    sid = manager_a.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)
    img_path = tmp_path / "btn.png"
    img_bytes = b"png-bytes-123"
    img_path.write_bytes(img_bytes)
    manager_a.sessions[sid].inline_templates["btn"] = str(img_path)

    exported = manager_a.export_state(sid)
    assert exported.inline_templates_b64["btn"] == base64.b64encode(img_bytes).decode("ascii")

    imported_sid = manager_b.create_session_from_state(exported)
    assert imported_sid == sid
    rebuilt = manager_b.get_session(imported_sid)
    assert rebuilt is not None
    assert "btn" in rebuilt.inline_templates
    with open(rebuilt.inline_templates["btn"], "rb") as f:
        assert f.read() == img_bytes


def test_resolve_driver_binding_seam():
    cfg = Config(
        driver_sources=[
            {"appium": {"enabled": True, "url": "http://localhost:4723", "capabilities": {"udid": "dev-9"}}}
        ]
    )
    drv = _DummyDriver(migratable=True)
    binding = resolve_driver_binding(cfg, InstanceFallback([drv]))
    assert binding.driver_name == "appium"
    assert binding.endpoint == "http://127.0.0.1:4723"
    assert binding.device_id == "emulator-5554"
    assert binding.migratable is True


def test_api_export_import_and_migrate_endpoints(tmp_path, monkeypatch):
    store = InMemorySessionStore()
    test_manager = SessionManager(store=store, instance_id="api-inst")
    monkeypatch.setattr(expose_api, "session_manager", test_manager)

    client = TestClient(expose_api.app)
    sid = test_manager.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)

    resp_export = client.post(f"/v1/sessions/{sid}/export")
    assert resp_export.status_code == 200
    exported_payload = resp_export.json()
    assert exported_payload["session_id"] == sid

    resp_migrate_sticky = client.post(f"/v1/sessions/{sid}/migrate")
    assert resp_migrate_sticky.status_code == 400

    test_manager.terminate_session(sid)
    resp_import = client.post("/v1/sessions/import", json=exported_payload)
    assert resp_import.status_code == 200
    assert resp_import.json()["session_id"] == sid


class _NamedDummyDriver(_DummyDriver):
    def __init__(self, name: str, handle: str, *, migratable: bool = True, fail_strict: bool = False):
        super().__init__(migratable=migratable, fail_strict=fail_strict)
        self.NAME = name
        self._handle = handle

    def get_driver_session_id(self):
        return self._handle

    def get_reattach_params(self):
        if not self.supports_session_migration:
            return {}
        return {
            "endpoint": f"http://127.0.0.1/{self.NAME}",
            "device_id": f"dev-{self.NAME}",
            "reattach_handle": self._handle,
        }


class _TrackingStore(InMemorySessionStore):
    def __init__(self):
        super().__init__()
        self.renew_calls: list[tuple[str, str]] = []
        self.release_calls: list[tuple[str, str]] = []

    def renew_lease(self, session_id: str, instance_id: str, ttl: float = 60.0) -> bool:
        self.renew_calls.append((session_id, instance_id))
        return super().renew_lease(session_id, instance_id, ttl)

    def release_lease(self, session_id: str, instance_id: str) -> None:
        self.release_calls.append((session_id, instance_id))
        super().release_lease(session_id, instance_id)


def test_keyword_node_method_ref_excluded_from_serialization():
    node = KeywordNode(name="Press Element", params=["btn"], method_ref=lambda: "ok")
    dumped = node.model_dump_json()
    assert "method_ref" not in dumped
    assert "Press Element" in dumped


def test_instantiate_driver_per_driver_matching_and_mixed_fallback(tmp_path, monkeypatch):
    cfg = Config(
        driver_sources=[
            {"sticky": {"enabled": True}},
            {"mig_a": {"enabled": True, "url": "http://127.0.0.1/mig_a"}},
            {"mig_b": {"enabled": True, "url": "http://127.0.0.1/mig_b"}},
        ],
        execution_output_path=str(tmp_path / "out"),
    )
    sticky = _NamedDummyDriver("sticky", "h-sticky", migratable=False)
    mig_a = _NamedDummyDriver("mig_a", "handle-a", migratable=True)
    mig_b = _NamedDummyDriver("mig_b", "handle-b", migratable=True)
    binding = resolve_driver_binding(cfg, InstanceFallback([sticky, mig_a, mig_b]))
    assert binding.migratable is True
    assert binding.driver_name == "mig_a"

    rebuilt_sticky = _NamedDummyDriver("sticky", "old", migratable=False)
    rebuilt_a = _NamedDummyDriver("mig_a", "old", migratable=True)
    rebuilt_b = _NamedDummyDriver("mig_b", "old", migratable=True)
    monkeypatch.setattr(
        DeviceFactory,
        "get_driver",
        classmethod(lambda cls, name, event_sdk=None: InstanceFallback([rebuilt_sticky, rebuilt_a, rebuilt_b])),
    )

    manager = SessionManager()
    sid = manager.create_session(Config(execution_output_path=str(tmp_path / "out2")), None, None, None, None)
    builder = OpticsBuilder(manager.sessions[sid])
    builder.add_driver([{"sticky": {}}, {"mig_a": {}}, {"mig_b": {}}])
    driver = builder.instantiate_driver(reattach_params=binding.reattach_params, strict=True)
    assert len(driver.instances) == 3
    assert rebuilt_sticky.reattached_with is None
    assert rebuilt_a.reattached_with == (
        {"endpoint": "http://127.0.0.1/mig_a", "device_id": "dev-mig_a", "reattach_handle": "handle-a"},
        True,
    )
    assert rebuilt_b.reattached_with == (
        {"endpoint": "http://127.0.0.1/mig_b", "device_id": "dev-mig_b", "reattach_handle": "handle-b"},
        True,
    )


def test_instantiate_driver_strict_all_sticky_raises_e0105(tmp_path, monkeypatch):
    sticky_only = _NamedDummyDriver("sticky", "h-0", migratable=False)
    monkeypatch.setattr(
        DeviceFactory,
        "get_driver",
        classmethod(lambda cls, name, event_sdk=None: InstanceFallback([sticky_only])),
    )
    manager = SessionManager()
    sid = manager.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)
    builder = OpticsBuilder(manager.sessions[sid])
    builder.add_driver([{"sticky": {}}])
    with pytest.raises(OpticsError) as caught:
        builder.instantiate_driver(reattach_params={"reattach_handle": "x"}, strict=True)
    assert caught.value.code == Code.E0105


def test_reconstruct_runtime_empty_reattach_params_raises_and_releases_lease(tmp_path):
    store = _TrackingStore()
    manager = SessionManager(store=store, instance_id="inst-lease")
    state = SessionState(
        session_id="sid-empty-reattach",
        status=SessionStatus.DETACHED,
        config=Config(execution_output_path=str(tmp_path / "out")).model_dump(),
    )
    state.driver_binding.migratable = True
    state.driver_binding.reattach_params = {}
    store.save_state(state)

    with pytest.raises(OpticsError) as caught:
        manager.get_or_rehydrate("sid-empty-reattach")
    assert caught.value.code == Code.E0105
    assert ("sid-empty-reattach", "inst-lease") in store.release_calls
    assert "sid-empty-reattach" not in manager.sessions


def test_inline_templates_safe_unique_paths_and_size_limit(tmp_path, monkeypatch):
    manager_a = SessionManager(instance_id="inst-a")
    manager_b = SessionManager(instance_id="inst-b")
    sid = manager_a.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)
    session = manager_a.sessions[sid]

    file_a = tmp_path / "a_btn.png"
    file_b = tmp_path / "b_btn.png"
    file_c = tmp_path / "dotdot.bin"
    file_d = tmp_path / "dirslash.bin"
    file_a.write_bytes(b"img-a")
    file_b.write_bytes(b"img-b")
    file_c.write_bytes(b"img-c")
    file_d.write_bytes(b"img-d")
    session.inline_templates = {
        "a/btn.png": str(file_a),
        "b/btn.png": str(file_b),
        "..": str(file_c),
        "dir/": str(file_d),
    }

    exported = manager_a.export_state(sid)
    manager_b.create_session_from_state(exported)
    rebuilt = manager_b.get_session(sid)
    assert rebuilt is not None
    assert len(set(rebuilt.inline_templates.values())) == 4
    assert pathlib.Path(rebuilt.inline_templates["a/btn.png"]).read_bytes() == b"img-a"
    assert pathlib.Path(rebuilt.inline_templates["b/btn.png"]).read_bytes() == b"img-b"
    assert pathlib.Path(rebuilt.inline_templates[".."]).read_bytes() == b"img-c"
    assert pathlib.Path(rebuilt.inline_templates["dir/"]).read_bytes() == b"img-d"

    oversized = SessionState(
        session_id="sid-big",
        status=SessionStatus.DETACHED,
        config=Config(execution_output_path=str(tmp_path / "out-big")).model_dump(),
        inline_templates_b64={
            "big": base64.b64encode(b"x" * (MAX_INLINE_TEMPLATE_BYTES + 1)).decode("ascii")
        },
    )
    with pytest.raises(OpticsError) as too_big:
        manager_b.create_session_from_state(oversized)
    assert too_big.value.code == Code.E0503

    monkeypatch.setattr(expose_api, "session_manager", manager_b)
    with TestClient(expose_api.app) as client:
        resp = client.post("/v1/sessions/import", json=oversized.model_dump())
    assert resp.status_code == 400


def test_create_session_from_state_replaces_existing_local_runtime(tmp_path):
    store = InMemorySessionStore()
    manager = SessionManager(store=store, instance_id="inst-a")
    sid = manager.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)
    old_drv = _DummyDriver(migratable=False)
    manager.sessions[sid].driver = InstanceFallback([old_drv])

    new_state = SessionState(
        session_id=sid,
        status=SessionStatus.DETACHED,
        config=Config(execution_output_path=str(tmp_path / "out2")).model_dump(),
        elements=ElementData(elements={"user": ["alice"]}),
    )
    manager.create_session_from_state(new_state)
    assert old_drv.terminated is True
    assert manager.sessions[sid].elements.elements == {"user": ["alice"]}


def test_sync_state_across_mutations_and_detach_preserves_all_fields(tmp_path, monkeypatch):
    store = _TrackingStore()
    manager_a = SessionManager(store=store, instance_id="inst-a")
    manager_b = SessionManager(store=store, instance_id="inst-b")
    monkeypatch.setattr(expose_api, "session_manager", manager_a)

    drv_a = _NamedDummyDriver("appium", "live-app-id", migratable=True)
    drv_b = _NamedDummyDriver("appium", "rebuilt", migratable=True)
    monkeypatch.setattr(
        DeviceFactory,
        "get_driver",
        classmethod(lambda cls, name, event_sdk=None: InstanceFallback([drv_a])),
    )

    with TestClient(expose_api.app) as client:
        sid = manager_a.create_session(
            Config(
                driver_sources=[{"appium": {"enabled": True, "url": "http://127.0.0.1/appium"}}],
                execution_output_path=str(tmp_path / "out"),
            ),
            None,
            None,
            ElementData(),
            None,
        )

        png_b64 = base64.b64encode(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
            b"\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
        ).decode("ascii")
        assert client.post(f"/v1/sessions/{sid}/templates", json={"name": "logo", "image_base64": png_b64}).status_code == 200
        assert client.put(
            f"/v1/sessions/{sid}/modules",
            json={"modules_csv": "module_name,module_step,param_1\nM1,press element,${el}\n", "elements_csv": "Element_Name,Element_ID\nel,Login\n"},
        ).status_code == 200
        assert client.put(
            f"/v1/sessions/{sid}/popup_rules",
            json={"popup_rules": [rule_dict("Allow")]},
        ).status_code == 200
        assert client.post(
            f"/v1/sessions/{sid}/api",
            json={"api": {"collections": {"auth": {"name": "auth", "base_url": "https://example.com", "apis": {}}}}},
        ).status_code == 204

        saved_http = store.get_state(sid)
        assert saved_http is not None
        assert "logo" in saved_http.inline_templates_b64
        assert "M1" in saved_http.modules.modules
        assert saved_http.config["popup_rules"][0]["name"] == "Allow"
        assert "auth" in saved_http.apis.collections
        assert (sid, "inst-a") in store.renew_calls

        manager_a.sessions[sid].elements = None
        fc = FlowControl(manager_a.sessions[sid], {})
        fc.evaluate("${extracted}", "21 + 21")

        saved = store.get_state(sid)
        assert saved is not None
        assert saved.elements.elements == {"extracted": ["42"]}

        detached = manager_a.migrate_session(sid)
        assert "logo" in detached.inline_templates_b64
        assert detached.driver_binding.reattach_params["reattach_handle"] == "live-app-id"

        monkeypatch.setattr(
            DeviceFactory,
            "get_driver",
            classmethod(lambda cls, name, event_sdk=None: InstanceFallback([drv_b])),
        )
        rehydrated = manager_b.get_or_rehydrate(sid)
        assert rehydrated is not None
        assert drv_b.reattached_with is not None
        assert "logo" in rehydrated.inline_templates
        assert "M1" in rehydrated.modules.modules
        assert rehydrated.elements.elements == {"extracted": ["42"]}
        manager_b.terminate_session(sid)


def test_optics_facade_mutations_sync_state(tmp_path, monkeypatch):
    monkeypatch.setattr(
        DeviceFactory,
        "get_driver",
        classmethod(lambda cls, name, event_sdk=None: InstanceFallback([_DummyDriver()])),
    )
    optics = Optics()
    optics.setup(
        {"driver_sources": [{"appium": {"enabled": True}}], "elements_sources": []},
        execution_output_path_param=str(tmp_path / "out"),
    )
    sid = optics.session_id
    assert sid is not None
    optics.add_element("k", "v")
    optics.add_api({"collections": {"c1": {"name": "c1", "base_url": "https://example.com", "apis": {}}}})
    optics.add_module("mod1", [("press element", ["${k}"])])
    optics.add_error_definitions({"E1": {"match_string": "Crash", "description": "boom", "severity": "high"}})
    optics.add_popup_rules([rule_dict("P1")])

    stored = optics.session_manager.store.get_state(sid)
    assert stored is not None
    assert stored.elements.elements == {"k": ["v"]}
    assert "c1" in stored.apis.collections
    assert "mod1" in stored.modules.modules
    assert "E1" in stored.error_definitions.get_all()
    assert stored.config["popup_rules"][0]["name"] == "P1"
    optics.quit()


def test_execution_sets_busy_renews_lease_and_syncs_driver_binding(tmp_path):
    store = _TrackingStore()
    manager = SessionManager(store=store, instance_id="inst-exec")
    sid = manager.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)

    class _LaunchDriver(_DummyDriver):
        def __init__(self):
            super().__init__(migratable=True)
            self.session_handle = ""

        def launch_app(self, app_identifier=None, app_activity=None, event_name=None):
            assert manager.sessions[sid].state.busy is True
            with pytest.raises(OpticsError) as busy_err:
                manager.detach_session(sid)
            assert "busy" in busy_err.value.message.lower()
            self.session_handle = "created-after-launch"
            return self.session_handle

        def get_reattach_params(self):
            return {"endpoint": "http://127.0.0.1:4723", "device_id": "emu", "reattach_handle": self.session_handle}

    drv = _LaunchDriver()
    fallback_drv = InstanceFallback([drv])
    manager.sessions[sid].driver = fallback_drv
    manager.sessions[sid].optics._instances["driver"] = fallback_drv
    engine = ExecutionEngine(manager)

    async def _run():
        return await engine.execute(
            ExecutionParams(session_id=sid, mode="keyword", keyword="launch_app", runner_type="keyword_runner")
        )

    result = asyncio.run(_run())
    assert result == "created-after-launch"
    assert manager.sessions[sid].state.busy is False
    stored = store.get_state(sid)
    assert stored is not None
    assert stored.driver_binding.reattach_params["reattach_handle"] == "created-after-launch"
    assert (sid, "inst-exec") in store.renew_calls


def test_active_streams_block_detach_and_migrate_and_stop_on_termination(tmp_path, monkeypatch):
    store = InMemorySessionStore()
    manager = SessionManager(store=store, instance_id="inst-stream")
    monkeypatch.setattr(expose_api, "session_manager", manager)
    sid = manager.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)
    drv = _DummyDriver(migratable=True)
    session = manager.sessions[sid]
    session.driver = InstanceFallback([drv])

    async def _exercise_event_stream():
        gen = expose_api.event_generator(session)
        await session.event_queue.put({"status": "RUNNING"})
        first = await anext(gen)
        assert "RUNNING" in first["data"]
        assert session.active_streams == 1
        with pytest.raises(OpticsError) as caught:
            manager.migrate_session(sid)
        assert "busy" in caught.value.message.lower()
        with TestClient(expose_api.app) as client:
            resp = client.post(f"/v1/sessions/{sid}/migrate")
            assert resp.status_code == 409
        manager.terminate_session(sid)
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
        assert session.active_streams == 0

    asyncio.run(_exercise_event_stream())


def test_workspace_generator_fetches_current_session_and_tracks_active_streams(tmp_path, monkeypatch):
    store = InMemorySessionStore()
    manager = SessionManager(store=store, instance_id="inst-ws")
    monkeypatch.setattr(expose_api, "session_manager", manager)
    sid = manager.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)
    session = manager.sessions[sid]
    session.driver = InstanceFallback([_DummyDriver(migratable=True)])

    async def _fake_gather(cur_session, include_source=False, filter_config=None):
        return {"screenshot": f"shot-{id(cur_session)}", "elements": [], "screenshot_failed": False}

    monkeypatch.setattr(expose_api, "_gather_workspace_data", _fake_gather)

    async def _exercise_workspace_stream():
        gen = expose_api.workspace_generator(session, 0.0)
        first = await anext(gen)
        assert f"shot-{id(session)}" in first["data"]
        assert session.active_streams == 1
        with pytest.raises(OpticsError) as caught:
            manager.detach_session(sid)
        assert "busy" in caught.value.message.lower()

        manager._local_runtimes.pop(sid)
        second = await anext(gen)
        rehydrated = manager.sessions[sid]
        assert rehydrated is not session
        assert f"shot-{id(rehydrated)}" in second["data"]
        assert rehydrated.active_streams == 1
        assert session.active_streams == 0

        manager.terminate_session(sid)
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
        assert rehydrated.active_streams == 0

    asyncio.run(_exercise_workspace_stream())


def test_terminate_detached_session_terminates_backend_and_deletes_state(tmp_path, monkeypatch):
    store = InMemorySessionStore()
    manager = SessionManager(store=store, instance_id="inst-term")
    sid = manager.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)
    drv_live = _DummyDriver(migratable=True)
    manager.sessions[sid].driver = InstanceFallback([drv_live])
    manager.migrate_session(sid)

    stored = store.get_state(sid)
    assert stored is not None
    stored.config["driver_sources"] = [{"appium": {"enabled": True, "url": "http://127.0.0.1:4723"}}]
    store.save_state(stored)

    reattached_drv = _DummyDriver(migratable=True)
    monkeypatch.setattr(
        DeviceFactory,
        "get_driver",
        classmethod(lambda cls, name, event_sdk=None: InstanceFallback([reattached_drv])),
    )
    manager.terminate_session(sid)
    assert reattached_drv.reattached_with is not None
    assert reattached_drv.terminated is True
    assert store.get_state(sid) is None


@pytest.mark.parametrize(
    "bad_config,bad_templates",
    [
        ({"project_path": "/etc"}, None),
        ({"driver_sources": [{"playwright": {"enabled": True, "capabilities": {"app": "/bin/sh"}}}]}, None),
        ({"driver_sources": [{"playwright": {"enabled": True, "capabilities": {"user_data_dir": "/tmp/p"}}}]}, None),
        ({"driver_sources": [{"playwright": {"enabled": True, "capabilities": {"storage_state": "/etc/passwd"}}}]}, None),
        ({"driver_sources": [{"appium": {"enabled": True, "url": "$SECRET_URL"}}]}, None),
        ({"elements_sources": [{"usb_screenshot": {"enabled": True}}]}, None),
        ({"driver_sources": [{"ble": {"enabled": True, "capabilities": {"port": "/dev/ttyUSB0"}}}]}, None),
        ({"llm_models": [{"gemini": {"enabled": True, "capabilities": {"credentials_path": "/etc/key.json"}}}]}, None),
        ({}, TemplateData(templates={"btn": "/etc/passwd"})),
    ],
)
def test_api_import_enforces_remote_security_policy(tmp_path, monkeypatch, bad_config: dict[str, Any], bad_templates):
    store = InMemorySessionStore()
    manager = SessionManager(store=store, instance_id="sec-inst")
    monkeypatch.setattr(expose_api, "session_manager", manager)
    monkeypatch.setattr(expose_api, "server_reads_allowed", False)

    payload = SessionState(
        session_id="sid-bad-import",
        status=SessionStatus.DETACHED,
        config=bad_config,
        templates=bad_templates,
    ).model_dump()
    with TestClient(expose_api.app) as client:
        resp = client.post("/v1/sessions/import", json=payload)
    assert resp.status_code == 400
    assert store.get_state("sid-bad-import") is None


def test_api_import_forces_remote_caller_and_reconfigures_logging(tmp_path, monkeypatch):
    store = InMemorySessionStore()
    manager = SessionManager(store=store, instance_id="sec-inst")
    monkeypatch.setattr(expose_api, "session_manager", manager)
    monkeypatch.setattr(expose_api, "server_reads_allowed", False)
    logged_configs = []
    monkeypatch.setattr(expose_api, "reconfigure_logging", logged_configs.append)

    payload = SessionState(
        session_id="sid-safe-import",
        status=SessionStatus.DETACHED,
        config=Config(remote_caller=False, execution_output_path=str(tmp_path / "out")).model_dump(),
    ).model_dump()
    with TestClient(expose_api.app) as client:
        resp = client.post("/v1/sessions/import", json=payload)
        assert resp.status_code == 200
        rebuilt = manager.get_session("sid-safe-import")
        assert rebuilt is not None
        assert rebuilt.config.remote_caller is True
        assert len(logged_configs) == 1
        assert logged_configs[0].remote_caller is True


def test_unstarted_and_mixed_appium_fallback_migration_semantics(tmp_path, monkeypatch):
    from tests.units.fake_appium import AppiumServer, appium_driver

    caps = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}
    server = AppiumServer(answers={"getSession": {"value": {"capabilities": caps}}})
    cfg = Config(
        driver_sources=[{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": caps}}],
        execution_output_path=str(tmp_path / "out"),
    )

    monkeypatch.setattr(
        DeviceFactory,
        "get_driver",
        classmethod(lambda cls, name, event_sdk=None: InstanceFallback([appium_driver(monkeypatch, server, caps)])),
    )
    store = InMemorySessionStore()
    manager_a = SessionManager(store=store, instance_id="inst-a")
    manager_b = SessionManager(store=store, instance_id="inst-b")
    sid = manager_a.create_session(cfg, None, None, None, None)

    with pytest.raises(OpticsError) as migrate_err:
        manager_a.migrate_session(sid)
    assert migrate_err.value.code == Code.E0105
    assert sid in manager_a.sessions

    exported = manager_a.export_state(sid)
    assert exported.driver_binding.migratable is False
    imported_sid = manager_b.create_session_from_state(exported)
    assert imported_sid == sid
    assert manager_b.sessions[sid].driver.instances[0].get_driver_session_id() is None

    live_drv = appium_driver(monkeypatch, server, caps)
    live_id = live_drv.start_session()
    unstarted_drv = appium_driver(monkeypatch, server, caps)
    fallback_cfg = Config(
        driver_sources=[
            {"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": caps}},
            {"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": caps}},
        ],
        execution_output_path=str(tmp_path / "out2"),
    )
    sid_mixed = manager_a.create_session(fallback_cfg, None, None, None, None)
    manager_a.sessions[sid_mixed].driver = InstanceFallback([unstarted_drv, live_drv])
    detached_mixed = manager_a.migrate_session(sid_mixed)
    drivers_meta = detached_mixed.driver_binding.reattach_params["__drivers__"]
    assert drivers_meta[0]["migratable"] is False
    assert drivers_meta[1]["migratable"] is True

    rebuilt_0 = appium_driver(monkeypatch, server, caps)
    rebuilt_1 = appium_driver(monkeypatch, server, caps)
    monkeypatch.setattr(
        DeviceFactory,
        "get_driver",
        classmethod(lambda cls, name, event_sdk=None: InstanceFallback([rebuilt_0, rebuilt_1])),
    )
    manager_b.create_session_from_state(detached_mixed)
    assert rebuilt_0.get_driver_session_id() is None
    assert rebuilt_1.get_driver_session_id() == live_id


def test_import_rejects_reversed_duplicate_driver_placement_and_driverless_migratable(tmp_path, monkeypatch):
    cfg = Config(
        driver_sources=[
            {"appium": {"enabled": True, "url": "http://h1:4723"}},
            {"appium": {"enabled": True, "url": "http://h2:4723"}},
        ],
        execution_output_path=str(tmp_path / "out"),
    )
    d1 = _NamedDummyDriver("appium", "s1", migratable=True)
    d1.get_reattach_params = lambda: {"endpoint": "http://h1:4723", "device_id": "u1", "reattach_handle": "s1"}  # type: ignore[method-assign]
    d2 = _NamedDummyDriver("appium", "s2", migratable=True)
    d2.get_reattach_params = lambda: {"endpoint": "http://h2:4723", "device_id": "u2", "reattach_handle": "s2"}  # type: ignore[method-assign]

    binding = resolve_driver_binding(cfg, InstanceFallback([d1, d2]))
    rebuilt_1 = _NamedDummyDriver("appium", "old1", migratable=True)
    rebuilt_2 = _NamedDummyDriver("appium", "old2", migratable=True)
    monkeypatch.setattr(
        DeviceFactory,
        "get_driver",
        classmethod(lambda cls, name, event_sdk=None: InstanceFallback([rebuilt_1, rebuilt_2])),
    )

    manager = SessionManager(instance_id="inst-dup")
    reversed_state = SessionState(
        session_id="sid-dup",
        status=SessionStatus.DETACHED,
        config=Config(
            driver_sources=[
                {"appium": {"enabled": True, "url": "http://h2:4723"}},
                {"appium": {"enabled": True, "url": "http://h1:4723"}},
            ],
            execution_output_path=str(tmp_path / "out2"),
        ).model_dump(),
        driver_binding=binding,
    )
    with pytest.raises(OpticsError) as dup_err:
        manager.create_session_from_state(reversed_state)
    assert dup_err.value.code == Code.E0105

    same_order_state = reversed_state.model_copy(deep=True)
    same_order_state.config = cfg.model_dump()
    assert manager.create_session_from_state(same_order_state) == "sid-dup"
    assert rebuilt_1.reattached_with[0]["reattach_handle"] == "s1"
    assert rebuilt_2.reattached_with[0]["reattach_handle"] == "s2"

    driverless_state = SessionState(
        session_id="sid-driverless",
        status=SessionStatus.DETACHED,
        config=Config(driver_sources=[], execution_output_path=str(tmp_path / "out3")).model_dump(),
        driver_binding=binding,
    )
    with pytest.raises(OpticsError) as drvless_err:
        manager.create_session_from_state(driverless_state)
    assert drvless_err.value.code == Code.E0105


def test_store_lease_denial_blocks_create_sync_and_preserves_idle_runtime_on_failed_import(tmp_path, monkeypatch):
    class _DenyingStore(InMemorySessionStore):
        deny_acquire = False
        deny_renew = False

        def acquire_lease(self, session_id: str, instance_id: str, ttl: float = 60.0) -> bool:
            if self.deny_acquire:
                return False
            return super().acquire_lease(session_id, instance_id, ttl)

        def renew_lease(self, session_id: str, instance_id: str, ttl: float = 60.0) -> bool:
            if self.deny_renew:
                return False
            return super().renew_lease(session_id, instance_id, ttl)

    store = _DenyingStore()
    manager = SessionManager(store=store, instance_id="inst-deny")
    store.deny_acquire = True
    deny_cfg = Config(execution_output_path=str(tmp_path / "out"))
    with pytest.raises(OpticsError):
        manager.create_session(deny_cfg, None, None, None, None)
    assert store.list_session_ids() == []
    assert manager.sessions == {}

    store.deny_acquire = False
    sid = manager.create_session(Config(execution_output_path=str(tmp_path / "out2")), None, None, None, None)
    old_drv = _DummyDriver(migratable=False)
    manager.sessions[sid].driver = InstanceFallback([old_drv])

    store.deny_renew = True
    with pytest.raises(OpticsError):
        manager.sync_state(sid)

    store.deny_renew = False
    monkeypatch.setattr(
        OpticsBuilder,
        "instantiate_driver",
        lambda *args, **kwargs: (_ for _ in ()).throw(OpticsError(Code.E0105, message="boom")),
    )
    bad_replacement = SessionState(
        session_id=sid,
        status=SessionStatus.DETACHED,
        config=Config(
            driver_sources=[{"appium": {"enabled": True, "url": "http://127.0.0.1:4723"}}],
            execution_output_path=str(tmp_path / "out3"),
        ).model_dump(),
    )
    with pytest.raises(OpticsError) as rep_err:
        manager.create_session_from_state(bad_replacement)
    assert rep_err.value.code == Code.E0105
    assert old_drv.terminated is False
    assert manager.sessions[sid].driver.instances[0] is old_drv


def test_execution_busy_cleanup_cancellation_and_detach_race(tmp_path, monkeypatch):
    manager = SessionManager(instance_id="inst-busy")
    sid = manager.create_session(
        Config(execution_output_path=str(tmp_path / "out")),
        test_cases=None,
        modules=None,
        elements=None,
        apis=None,
    )
    session = manager.sessions[sid]
    session.test_cases = object()  # type: ignore[assignment]
    session.driver = InstanceFallback([_DummyDriver(migratable=True)])

    engine = ExecutionEngine(manager)
    started = threading.Event()
    release = threading.Event()

    def _blocking_kw():
        started.set()
        release.wait(timeout=2.0)
        return "done"

    class _FakeKeywords:
        keyword_map = {"blocking_kw": _blocking_kw}

    monkeypatch.setattr("optics_framework.common.execution.build_keywords", lambda *a, **kw: _FakeKeywords())

    async def _exercise():
        bad_exec = engine.execute(ExecutionParams(session_id=sid, mode="batch", runner_type="unknown"))
        with pytest.raises(OpticsError):
            await bad_exec
        assert session.state.busy is False
        assert session.runtime.busy_count == 0

        task = asyncio.create_task(
            engine.execute(ExecutionParams(session_id=sid, mode="keyword", keyword="blocking_kw"))
        )
        await asyncio.to_thread(started.wait, 2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session.is_busy() is True
        with pytest.raises(OpticsError) as busy_err:
            manager.migrate_session(sid)
        assert "busy" in busy_err.value.message.lower()
        release.set()
        for _ in range(100):
            if not session.is_busy():
                break
            await asyncio.sleep(0.01)
        assert session.is_busy() is False

    asyncio.run(_exercise())
    detached = manager.migrate_session(sid)
    assert detached.status == SessionStatus.DETACHED
    with pytest.raises(OpticsError):
        session.begin_busy()


def test_api_rollback_sync_failure_streaming_and_stop_resilience(tmp_path, monkeypatch):
    from urllib3.exceptions import MaxRetryError, NewConnectionError

    from tests.units.fake_appium import AppiumServer, appium_driver

    class _ControllableStore(InMemorySessionStore):
        fail_renew = False

        def renew_lease(self, session_id: str, instance_id: str, ttl: float = 60.0) -> bool:
            if self.fail_renew:
                return False
            return super().renew_lease(session_id, instance_id, ttl)

    store = _ControllableStore()
    manager = SessionManager(store=store, instance_id="inst-api")
    monkeypatch.setattr(expose_api, "session_manager", manager)
    monkeypatch.setattr(expose_api, "server_reads_allowed", False)

    png_b64 = base64.b64encode(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
    ).decode("ascii")

    with TestClient(expose_api.app) as client:
        sid = manager.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, ElementData(), None)
        assert client.post(f"/v1/sessions/{sid}/templates", json={"name": "logo", "image_base64": png_b64}).status_code == 200
        orig_logo_path = manager.sessions[sid].inline_templates["logo"]

        store.fail_renew = True
        assert client.post(f"/v1/sessions/{sid}/templates", json={"name": "logo", "image_base64": png_b64}).status_code >= 400
        assert manager.sessions[sid].inline_templates["logo"] == orig_logo_path
        assert client.put(
            f"/v1/sessions/{sid}/modules",
            json={"modules_csv": "module_name,module_step,param_1\nM1,press element,x\n", "elements_csv": ""},
        ).status_code >= 400
        assert manager.sessions[sid].modules is None
        assert client.put(f"/v1/sessions/{sid}/popup_rules", json={"popup_rules": [rule_dict("Allow")]}).status_code >= 400
        assert manager.sessions[sid].config.popup_rules == []
        assert client.post(
            f"/v1/sessions/{sid}/api",
            json={"api": {"collections": {"auth": {"name": "auth", "base_url": "https://example.com", "apis": {}}}}},
        ).status_code >= 400
        assert manager.sessions[sid].apis is None

        store.fail_renew = False
        session = manager.sessions[sid]

        def _fake_keywords(*_args, **_kwargs):
            return type("K", (), {
                "keyword_map": {"ping_kw": lambda: "ok"},
                "action_keyword": type("A", (), {"_start_popup_run": lambda self: None})(),
            })()

        monkeypatch.setattr(expose_api, "build_keywords", _fake_keywords)
        monkeypatch.setattr("optics_framework.common.execution.build_keywords", _fake_keywords)
        monkeypatch.setattr(expose_api, "_sync_session_state", lambda _sid: (_ for _ in ()).throw(RuntimeError("store down")))
        resp_exec = client.post(
            f"/v1/sessions/{sid}/action",
            json={"mode": "keyword", "keyword": "ping_kw", "params": [], "template_images": {"tmp": png_b64}},
        )
        assert resp_exec.status_code == 500
        assert resp_exec.json()["detail"]["executed"] is True
        assert session.request_template_overrides == {}

        for bad_binding in (
            {"driver_name": "appium", "migratable": True, "reattach_params": {"endpoint": "http://169.254.169.254/meta", "reattach_handle": "h1"}},
            {"driver_name": "appium", "migratable": True, "reattach_params": {"capabilities": {"storage_state": "/etc/passwd"}, "reattach_handle": "h1"}},
            {"driver_name": "appium", "migratable": True, "reattach_params": {"__drivers__": [{"index": 0, "driver_name": "appium", "migratable": True, "reattach_params": {"endpoint": "http://evil:4723", "reattach_handle": "h1"}}]}},
        ):
            bad_import = SessionState(
                session_id="sid-ssrf",
                status=SessionStatus.DETACHED,
                config=Config(driver_sources=[{"appium": {"enabled": True, "url": "http://127.0.0.1:4723"}}]).model_dump(),
                driver_binding=bad_binding,
            ).model_dump()
            assert client.post("/v1/sessions/import", json=bad_import).status_code == 400

    caps = {"platformName": "Android", "appium:automationName": "UiAutomator2"}
    srv = AppiumServer(answers={"getSession": {"value": {"capabilities": caps}}})
    drv = appium_driver(monkeypatch, srv, caps)
    drv.start_session()
    monkeypatch.setattr(
        DeviceFactory,
        "get_driver",
        classmethod(lambda cls, name, event_sdk=None: InstanceFallback([appium_driver(monkeypatch, srv, caps)])),
    )
    sid_det = manager.create_session(
        Config(
            driver_sources=[{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": caps}}],
            execution_output_path=str(tmp_path / "out-det"),
        ),
        None,
        None,
        None,
        None,
    )
    manager.sessions[sid_det].driver = InstanceFallback([drv])
    manager.migrate_session(sid_det)
    srv.answers["get_window_size"] = MaxRetryError(
        pool=None,  # type: ignore[arg-type]
        url="http://appium.test:4723/session/session-1/window/rect",
        reason=NewConnectionError(None, "down"),  # type: ignore[arg-type]
    )
    srv.answers["getSession"] = RuntimeError("down")
    with TestClient(expose_api.app) as client:
        assert client.delete(f"/v1/sessions/{sid_det}/stop").status_code == 503
        assert store.get_state(sid_det) is not None
        srv.answers.pop("get_window_size", None)
        srv.answers["getSession"] = {"value": {"capabilities": caps}}
        assert client.delete(f"/v1/sessions/{sid_det}/stop").status_code == 200
        assert store.get_state(sid_det) is None


def test_workspace_and_event_stream_cancellation_and_stop_safety(tmp_path, monkeypatch):
    store = InMemorySessionStore()
    manager = SessionManager(store=store, instance_id="inst-stream")
    monkeypatch.setattr(expose_api, "session_manager", manager)
    sid = manager.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)
    s1 = manager.sessions[sid]

    capture_started = asyncio.Event()
    release_capture = asyncio.Event()

    async def _slow_gather(_s, include_source=False, filter_config=None):
        capture_started.set()
        await release_capture.wait()
        return {"screenshot": "x", "elements": [], "screenshot_failed": False}

    monkeypatch.setattr(expose_api, "_gather_workspace_data", _slow_gather)

    async def _exercise_workspace_stop():
        gen = expose_api.workspace_generator(s1, 0.0)
        task = asyncio.create_task(anext(gen))
        await capture_started.wait()
        manager.terminate_session(sid)
        release_capture.set()
        with pytest.raises(StopAsyncIteration):
            await task
        assert store.get_state(sid) is None

    asyncio.run(_exercise_workspace_stop())

    sid2 = manager.create_session(Config(execution_output_path=str(tmp_path / "out2")), None, None, None, None)
    orig = manager.get_session(sid2)
    assert orig is not None
    exported2 = manager.export_state(sid2)
    poll_entered = asyncio.Event()
    real_poll = expose_api._poll_session_event

    async def _spy_poll(cur_session, poll_timeout):
        poll_entered.set()
        return await real_poll(cur_session, poll_timeout)

    monkeypatch.setattr(expose_api, "_poll_session_event", _spy_poll)

    async def _exercise_event_cancel():
        gen = expose_api.event_generator(orig)
        await orig.event_queue.put({"status": "RUNNING"})
        await anext(gen)
        assert orig.active_streams == 1

        manager.terminate_session(sid2)
        manager.create_session_from_state(exported2)
        replacement = manager.get_session(sid2)
        assert replacement is not None
        assert replacement is not orig

        poll_entered.clear()
        task = asyncio.create_task(anext(gen))
        await poll_entered.wait()
        assert orig.active_streams == 0
        assert replacement.active_streams == 1
        task.cancel()
        cancelled_payload = await task
        assert "CANCELLED" in cancelled_payload["data"]
        await gen.aclose()
        assert orig.active_streams == 0
        assert replacement.active_streams == 0

    asyncio.run(_exercise_event_cancel())


def test_stop_vs_same_id_import_preserves_replacement_and_cleans_failed_rehydrate(tmp_path, monkeypatch):
    terminate_started = threading.Event()
    release_terminate = threading.Event()

    class _SlowTerminateDriver(_DummyDriver):
        def terminate(self):
            terminate_started.set()
            release_terminate.wait(timeout=2.0)
            super().terminate()

    store = InMemorySessionStore()
    manager = SessionManager(store=store, instance_id="inst-race")
    sid = manager.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)
    manager.sessions[sid].driver = InstanceFallback([_SlowTerminateDriver(migratable=False)])

    import_state = SessionState(
        session_id=sid,
        status=SessionStatus.DETACHED,
        config=Config(execution_output_path=str(tmp_path / "out2")).model_dump(),
        elements=ElementData(elements={"kept": ["yes"]}),
    )

    t_stop = threading.Thread(target=manager.terminate_session, args=(sid,))
    t_import = threading.Thread(target=manager.create_session_from_state, args=(import_state,))
    t_stop.start()
    assert terminate_started.wait(timeout=2.0)
    t_import.start()
    release_terminate.set()
    t_stop.join(timeout=2.0)
    t_import.join(timeout=2.0)

    assert not t_stop.is_alive()
    assert not t_import.is_alive()
    assert store.get_state(sid) is not None
    assert manager.get_session(sid) is not None

    class _FailSaveOnceStore(InMemorySessionStore):
        fail_save = False

        def save_state(self, state: SessionState) -> None:
            if self.fail_save:
                raise RuntimeError("store offline")
            super().save_state(state)

    fail_store = _FailSaveOnceStore()
    m_fail = SessionManager(store=fail_store, instance_id="inst-fail-save")
    drv_reattach = _NamedDummyDriver("appium", "h-live", migratable=True)
    monkeypatch.setattr(
        DeviceFactory,
        "get_driver",
        classmethod(lambda cls, name, event_sdk=None: InstanceFallback([drv_reattach])),
    )
    detached_state = SessionState(
        session_id="sid-fail-save",
        status=SessionStatus.DETACHED,
        config=Config(
            driver_sources=[{"appium": {"enabled": True, "url": "http://127.0.0.1/appium"}}],
            execution_output_path=str(tmp_path / "out3"),
        ).model_dump(),
    )
    detached_state.driver_binding.migratable = True
    detached_state.driver_binding.driver_name = "appium"
    detached_state.driver_binding.reattach_params = {"reattach_handle": "h-live", "endpoint": "http://127.0.0.1/appium"}
    fail_store.save_state(detached_state)
    fail_store.fail_save = True
    with pytest.raises(RuntimeError):
        m_fail.get_or_rehydrate("sid-fail-save")
    assert drv_reattach.detached is True
    assert drv_reattach.terminated is False
    assert "sid-fail-save" not in m_fail.sessions


def test_bounded_template_pack_invalid_base64_and_malformed_drivers(tmp_path, monkeypatch):
    manager = SessionManager(instance_id="inst-tpl")
    sid = manager.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)

    exact_file = tmp_path / "exact.bin"
    with open(exact_file, "wb") as f:
        f.truncate(MAX_INLINE_TEMPLATE_BYTES)
    manager.sessions[sid].inline_templates["exact"] = str(exact_file)
    exported = manager.export_state(sid)
    assert "exact" in exported.inline_templates_b64

    huge_file = tmp_path / "huge.bin"
    with open(huge_file, "wb") as f:
        f.truncate(50 * 1024 * 1024)
    manager.sessions[sid].inline_templates = {"huge": str(huge_file)}
    with pytest.raises(OpticsError) as cap_err:
        manager.export_state(sid)
    assert cap_err.value.code == Code.E0503

    bad_b64_state = SessionState(
        session_id="sid-bad-b64",
        status=SessionStatus.DETACHED,
        config=Config(execution_output_path=str(tmp_path / "out2")).model_dump(),
        inline_templates_b64={"bad": "!!!"},
    )
    with pytest.raises(OpticsError) as b64_err:
        manager.create_session_from_state(bad_b64_state)
    assert b64_err.value.code == Code.E0503

    monkeypatch.setattr(expose_api, "session_manager", manager)
    bad_drivers_payload = SessionState(
        session_id="sid-bad-drivers",
        status=SessionStatus.DETACHED,
        config=Config(driver_sources=[{"appium": {"enabled": True, "url": "http://127.0.0.1:4723"}}]).model_dump(),
    ).model_dump()
    bad_drivers_payload["driver_binding"] = {
        "driver_name": "appium",
        "migratable": True,
        "reattach_params": {"reattach_handle": "h1", "__drivers__": ["not-a-dict"]},
    }
    with TestClient(expose_api.app) as client:
        assert client.post("/v1/sessions/import", json=bad_drivers_payload).status_code == 400


def test_http_lookup_error_translation_initial_workspace_frame_and_credential_auth(tmp_path, monkeypatch):
    from optics_framework.common import http_guard

    store = InMemorySessionStore()
    manager = SessionManager(store=store, instance_id="inst-sec")
    monkeypatch.setattr(expose_api, "session_manager", manager)

    bad_det = SessionState(
        session_id="sid-dead-reattach",
        status=SessionStatus.DETACHED,
        config=Config(driver_sources=[], execution_output_path=str(tmp_path / "out")).model_dump(),
    )
    bad_det.driver_binding.migratable = True
    bad_det.driver_binding.reattach_params = {"reattach_handle": "x"}
    store.save_state(bad_det)

    with TestClient(expose_api.app) as client:
        assert client.get("/v1/sessions/sid-dead-reattach/variables").status_code == 400

    class _DenyLeaseStore(InMemorySessionStore):
        def acquire_lease(self, session_id: str, instance_id: str, ttl: float = 60.0) -> bool:
            return False

    lease_store = _DenyLeaseStore()
    lease_store.save_state(bad_det)
    monkeypatch.setattr(expose_api, "session_manager", SessionManager(store=lease_store, instance_id="inst-deny"))
    with TestClient(expose_api.app) as client:
        assert client.get("/v1/sessions/sid-dead-reattach/variables").status_code == 409

    monkeypatch.setattr(expose_api, "session_manager", manager)
    sid_ws = manager.create_session(Config(execution_output_path=str(tmp_path / "out-ws")), None, None, None, None)
    s_ws = manager.sessions[sid_ws]

    async def _fixed_gather(_s, include_source=False, filter_config=None):
        return {"screenshot": "same", "elements": [], "screenshot_failed": False}

    monkeypatch.setattr(expose_api, "_gather_workspace_data", _fixed_gather)

    async def _check_initial_frame():
        gen1 = expose_api.workspace_generator(s_ws, 0.0)
        first_frame = await anext(gen1)
        assert "same" in first_frame["data"]
        await gen1.aclose()

        gen2 = expose_api.workspace_generator(s_ws, 0.0)
        restarted_frame = await anext(gen2)
        assert "same" in restarted_frame["data"]
        await gen2.aclose()

    asyncio.run(_check_initial_frame())

    from optics_framework.common.factories import DeviceFactory

    monkeypatch.setattr(
        DeviceFactory,
        "get_driver",
        staticmethod(lambda *_a, **_kw: InstanceFallback([_DummyDriver(migratable=True)])),
    )
    sid_cred = manager.create_session(
        Config(
            driver_sources=[{
                "appium": {
                    "enabled": True,
                    "url": "http://127.0.0.1:4723",
                    "capabilities": {"headers": {"Authorization": "Bearer secret"}, "storage_state": {"cookies": []}},
                }
            }],
            execution_output_path=str(tmp_path / "out-cred"),
        ),
        None,
        None,
        None,
        None,
    )

    with TestClient(expose_api.app) as client:
        assert client.post(f"/v1/sessions/{sid_cred}/export").status_code == 401
        assert client.post(f"/v1/sessions/{sid_cred}/migrate").status_code == 401
        assert sid_cred in manager.sessions

        monkeypatch.setenv(http_guard.ENV_API_TOKEN, "tok-123")
        assert client.post(f"/v1/sessions/{sid_cred}/export").status_code == 401
        headers = {"Authorization": "Bearer tok-123"}
        resp_ok = client.post(f"/v1/sessions/{sid_cred}/export", headers=headers)
        assert resp_ok.status_code == 200
        assert resp_ok.json()["config"]["driver_sources"][0]["appium"]["capabilities"]["headers"]["Authorization"] == "Bearer secret"
        assert client.post(f"/v1/sessions/{sid_cred}/migrate", headers=headers).status_code == 200

    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    sid_url_cred = manager.create_session(
        Config(
            driver_sources=[{"appium": {"enabled": True, "url": "https://user:pass@hub.example.com:4723"}}],
            execution_output_path=str(tmp_path / "out-url-cred"),
        ),
        None,
        None,
        None,
        None,
    )
    with TestClient(expose_api.app) as client:
        assert client.post(f"/v1/sessions/{sid_url_cred}/export").status_code == 401

    sid_plain_url = manager.create_session(
        Config(
            driver_sources=[{"appium": {"enabled": True, "url": "http://127.0.0.1:4723/wd/hub"}}],
            execution_output_path=str(tmp_path / "out-plain-url"),
        ),
        None,
        None,
        None,
        None,
    )
    with TestClient(expose_api.app) as client:
        assert client.post(f"/v1/sessions/{sid_plain_url}/export").status_code == 200


def test_foreign_owner_conflict_routes_and_concurrent_override_isolation(tmp_path, monkeypatch):
    import cv2
    import httpx
    import numpy as np

    store = InMemorySessionStore()
    owner_mgr = SessionManager(store=store, instance_id="inst-owner")
    peer_mgr = SessionManager(store=store, instance_id="inst-peer")
    sid = owner_mgr.create_session(
        Config(driver_sources=[], execution_output_path=str(tmp_path / "out-owner")),
        None,
        None,
        None,
        None,
    )

    with pytest.raises(SessionOwnedElsewhere):
        peer_mgr.terminate_session(sid)
    with pytest.raises(SessionOwnedElsewhere):
        peer_mgr.detach_session(sid)
    assert store.get_state(sid) is not None

    monkeypatch.setattr(expose_api, "session_manager", peer_mgr)
    with TestClient(expose_api.app) as client:
        assert client.delete(f"/v1/sessions/{sid}/stop").status_code == 409

    snapshot = owner_mgr.export_state(sid)

    class _ConflictStore(InMemorySessionStore):
        def acquire_lease(self, session_id: str, instance_id: str, ttl: float = 60.0) -> bool:
            return False

    conflict_store = _ConflictStore()
    conflict_store.save_state(snapshot)
    conflict_mgr = SessionManager(store=conflict_store, instance_id="inst-conflict")

    def _raise_owned(_session_id: str) -> SessionState:
        raise SessionOwnedElsewhere(sid)

    monkeypatch.setattr(conflict_mgr, "export_state", _raise_owned)
    monkeypatch.setattr(expose_api, "session_manager", conflict_mgr)
    with TestClient(expose_api.app) as client:
        assert client.post(f"/v1/sessions/{sid}/export").status_code == 409
        assert client.post(f"/v1/sessions/{sid}/migrate").status_code == 409
        assert client.post("/v1/sessions/import", json=snapshot.model_dump(mode="json")).status_code == 409

    action_mgr = SessionManager(store=InMemorySessionStore(), instance_id="inst-act")
    action_sid = action_mgr.create_session(
        Config(driver_sources=[], execution_output_path=str(tmp_path / "out-act")),
        None,
        None,
        None,
        None,
    )
    action_session = action_mgr.sessions[action_sid]
    loop = asyncio.new_event_loop()
    loop.close()
    action_session.runtime.event_loop = loop
    action_session.close_event_stream()

    observed_overrides: list[tuple[str, bytes]] = []

    def _slow_kw(name: str = "") -> str:
        resolved = action_session._template_resolver.get_template_path(name)
        assert resolved is not None
        observed_overrides.append((name, pathlib.Path(resolved).read_bytes()))
        return name

    class _FakeKeywords:
        class _FakeActionKeyword:
            def _start_popup_run(self) -> None:
                return None

        action_keyword = _FakeActionKeyword()
        keyword_map = {"slow_kw": _slow_kw}

    monkeypatch.setattr(expose_api, "session_manager", action_mgr)
    monkeypatch.setattr(expose_api, "build_keywords", lambda _s: _FakeKeywords())

    raw_png = cv2.imencode(".png", np.zeros((2, 2, 3), np.uint8))[1].tobytes()
    png_b64 = base64.b64encode(raw_png).decode("ascii")

    async def _run_concurrent() -> tuple[httpx.Response, httpx.Response, list[str]]:
        a_entered = asyncio.Event()
        release_a = asyncio.Event()

        async def _gated_exec(engine, s_id, kw, params, method):
            key = params[0]
            assert list(action_session.request_template_overrides.keys()) == [key]
            if key == "tpl_a":
                a_entered.set()
                await release_a.wait()
            return await asyncio.to_thread(method, *params)

        monkeypatch.setattr(expose_api, "_execute_keyword_with_fallback", _gated_exec)
        transport = httpx.ASGITransport(app=expose_api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            task_a = asyncio.create_task(
                ac.post(
                    f"/v1/sessions/{action_sid}/action",
                    json={"mode": "keyword", "keyword": "slow_kw", "params": ["tpl_a"], "template_images": {"tpl_a": png_b64}},
                )
            )
            await a_entered.wait()
            task_b = asyncio.create_task(
                ac.post(
                    f"/v1/sessions/{action_sid}/action",
                    json={"mode": "keyword", "keyword": "slow_kw", "params": ["tpl_b"], "template_images": {"tpl_b": png_b64}},
                )
            )
            await asyncio.wait({task_b}, timeout=0)
            while_b_waiting = list(action_session.request_template_overrides.keys())
            release_a.set()
            resp_a, resp_b = await asyncio.gather(task_a, task_b)
            return resp_a, resp_b, while_b_waiting

    resp_a, resp_b, while_b_waiting = asyncio.run(_run_concurrent())
    assert resp_a.status_code == 200, resp_a.text
    assert resp_b.status_code == 200, resp_b.text
    assert while_b_waiting == ["tpl_a"]
    assert observed_overrides == [("tpl_a", raw_png), ("tpl_b", raw_png)]
    assert action_session.request_template_overrides == {}

    stale_busy_store = InMemorySessionStore()
    stale_state = SessionState(
        session_id="sid-stale-busy",
        status=SessionStatus.DETACHED,
        busy=True,
        config=Config(driver_sources=[], execution_output_path=str(tmp_path / "out-stale")).model_dump(),
    )
    stale_busy_store.save_state(stale_state)
    rehydrated_mgr = SessionManager(store=stale_busy_store, instance_id="inst-rehy")
    rehydrated = rehydrated_mgr.get_or_rehydrate("sid-stale-busy")
    assert rehydrated is not None
    assert not rehydrated.is_busy()

    created_dirs: list[pathlib.Path] = []
    real_mkdtemp = tempfile.mkdtemp

    def _tracking_mkdtemp(*args, **kwargs):
        d = pathlib.Path(real_mkdtemp(*args, **kwargs))
        created_dirs.append(d)
        return str(d)

    monkeypatch.setattr(expose_api.tempfile, "mkdtemp", _tracking_mkdtemp)
    write_calls = 0

    def _fail_second_write(path: str, data: bytes) -> None:
        nonlocal write_calls
        write_calls += 1
        if write_calls == 2:
            raise OSError("disk full")
        pathlib.Path(path).write_bytes(data)

    monkeypatch.setattr(expose_api, "_write_bytes_to_path", _fail_second_write)
    with TestClient(expose_api.app) as client:
        resp_err = client.post(
            f"/v1/sessions/{action_sid}/action",
            json={
                "mode": "keyword",
                "keyword": "slow_kw",
                "params": ["tpl_a"],
                "template_images": {"tpl_a": png_b64, "tpl_b": png_b64},
            },
        )
        assert resp_err.status_code == 500
    assert created_dirs
    assert not created_dirs[-1].exists()
    assert action_session.request_template_overrides == {}

    def _cancel_write(_path: str, _data: bytes) -> None:
        raise asyncio.CancelledError()

    monkeypatch.setattr(expose_api, "_write_bytes_to_path", _cancel_write)
    cancelled_coro = expose_api._setup_request_template_overrides(action_session, {"tpl_a": png_b64})
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cancelled_coro)
    assert not created_dirs[-1].exists()
    assert action_session.request_template_overrides == {}


def test_greptile_p1_step_secrets_disabled_driver_index_state_rollback_and_busy_upload(tmp_path, monkeypatch):
    import cv2
    import numpy as np
    from optics_framework.common import http_guard
    from optics_framework.common.models import ModuleData

    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    store = InMemorySessionStore()
    manager = SessionManager(store=store, instance_id="inst-p1")
    monkeypatch.setattr(expose_api, "session_manager", manager)

    sid_secret = manager.create_session(
        Config(driver_sources=[], execution_output_path=str(tmp_path / "out-sec")),
        None,
        ModuleData(modules={"login": [("Enter Text", ["user", "@:top-secret"])]}),
        None,
        None,
    )
    with TestClient(expose_api.app) as client:
        assert client.post(f"/v1/sessions/{sid_secret}/export").status_code == 401

    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    monkeypatch.setattr(
        DeviceFactory,
        "get_driver",
        staticmethod(lambda *_a, **_kw: InstanceFallback([_DummyDriver(migratable=True), _DummyDriver(migratable=True)])),
    )
    sid_disabled = manager.create_session(
        Config(
            driver_sources=[
                {"selenium": {"enabled": False}},
                {"appium": {"enabled": True, "url": "http://127.0.0.1:4723"}},
                {"appium": {"enabled": True, "url": "http://127.0.0.1:4723"}},
            ],
            execution_output_path=str(tmp_path / "out-dis"),
        ),
        None,
        None,
        None,
        None,
    )
    with TestClient(expose_api.app) as client:
        exp_resp = client.post(f"/v1/sessions/{sid_disabled}/export")
        assert exp_resp.status_code == 200
        snapshot_json = exp_resp.json()
        assert [d["index"] for d in snapshot_json["driver_binding"]["reattach_params"]["__drivers__"]] == [0, 1]
        imp_resp = client.post("/v1/sessions/import", json=snapshot_json)
        assert imp_resp.status_code == 200, imp_resp.text

    sid_rb = manager.create_session(
        Config(driver_sources=[], execution_output_path=str(tmp_path / "out-rb")),
        None,
        None,
        None,
        None,
    )
    sess_rb = manager.sessions[sid_rb]

    def _boom_sync(_sid: str):
        sess_rb.state.modules = ModuleData(modules={"bad": [("Wait", ["1"])]})
        raise OSError("store down")

    monkeypatch.setattr(expose_api, "_sync_session_state", _boom_sync)
    with TestClient(expose_api.app) as client:
        assert client.put(
            f"/v1/sessions/{sid_rb}/modules",
            json={"modules_csv": "module_name,module_step\nm1,Wait 1\n", "elements_csv": ""},
        ).status_code == 500
        assert sess_rb.modules is None
        assert sess_rb.state.modules is None
        assert not sess_rb.is_busy()

        raw_png = cv2.imencode(".png", np.zeros((2, 2, 3), np.uint8))[1].tobytes()
        png_b64 = base64.b64encode(raw_png).decode("ascii")
        snap_rb = manager.export_state(sid_rb)

        def _sync_checking_busy(_sid: str):
            assert sess_rb.is_busy()
            with pytest.raises(OpticsError):
                manager.create_session_from_state(snap_rb)
            return None

        monkeypatch.setattr(expose_api, "_sync_session_state", _sync_checking_busy)
        up_resp = client.post(
            f"/v1/sessions/{sid_rb}/templates",
            json={"name": "btn", "image_base64": png_b64},
        )
        assert up_resp.status_code == 200
    assert not sess_rb.is_busy()


def test_keyword_sync_holds_busy_import_acquires_lease_before_reconstruct_and_settings_renew_lease(
    tmp_path, monkeypatch
):
    class _SyncBusyDriver(_DummyDriver):
        def __init__(self):
            super().__init__(migratable=True)
            self.settings_calls = []

        def update_appium_settings(self, settings):
            self.settings_calls.append(dict(settings))

    drv = _SyncBusyDriver()
    monkeypatch.setattr(
        DeviceFactory,
        "get_driver",
        classmethod(lambda cls, *_a, **_kw: InstanceFallback([drv])),
    )
    store = InMemorySessionStore()
    mgr = SessionManager(store=store, instance_id="inst-race")
    monkeypatch.setattr(expose_api, "session_manager", mgr)

    sid = mgr.create_session(
        Config(
            driver_sources=[{"appium": {"enabled": True, "url": "http://127.0.0.1:4723"}}],
            execution_output_path=str(tmp_path / "out-race"),
        ),
        None,
        None,
        None,
        None,
    )
    session = mgr.sessions[sid]

    from types import SimpleNamespace

    class _SyncFakeKeywords:
        def __init__(self):
            self.action_keyword = SimpleNamespace(_start_popup_run=lambda: None)
            self.keyword_map = {"noop_kw": lambda: "ok"}

    monkeypatch.setattr(expose_api, "build_keywords", lambda _s: _SyncFakeKeywords())

    async def _fast_exec(engine, s_id, kw, params, method):
        return method()

    monkeypatch.setattr(expose_api, "_execute_keyword_with_fallback", _fast_exec)

    orig_sync = mgr.sync_state
    seen_busy_during_sync = []

    def _sync_checking_busy_and_migrate(target_sid: str):
        seen_busy_during_sync.append(session.is_busy())
        with pytest.raises(OpticsError):
            mgr.migrate_session(target_sid)
        return orig_sync(target_sid)

    monkeypatch.setattr(mgr, "sync_state", _sync_checking_busy_and_migrate)
    with TestClient(expose_api.app) as client:
        resp_kw = client.post(
            f"/v1/sessions/{sid}/action",
            json={"mode": "keyword", "keyword": "noop_kw", "params": []},
        )
        assert resp_kw.status_code == 200, resp_kw.text
        assert seen_busy_during_sync == [True]
        assert not session.is_busy()
        monkeypatch.setattr(mgr, "sync_state", orig_sync)

        seen_busy_in_settings = []

        def _settings_checking_busy(settings):
            seen_busy_in_settings.append(session.is_busy())
            drv.settings_calls.append(dict(settings))

        monkeypatch.setattr(drv, "update_appium_settings", _settings_checking_busy)
        resp_set = client.put(
            f"/v1/sessions/{sid}/appium_settings",
            json={"settings": {"allowInvisibleElements": True}},
        )
        assert resp_set.status_code == 200
        assert seen_busy_in_settings == [True]
        assert not session.is_busy()

        monkeypatch.setattr(store, "renew_lease", lambda *_a, **_kw: False)
        resp_set_conflict = client.put(
            f"/v1/sessions/{sid}/appium_settings",
            json={"settings": {"allowInvisibleElements": False}},
        )
        assert resp_set_conflict.status_code == 409
        assert not session.is_busy()

        monkeypatch.setattr(store, "renew_lease", InMemorySessionStore.renew_lease.__get__(store, InMemorySessionStore))
        detached_snap = mgr.migrate_session(sid)

    class _DenyLeaseStore(InMemorySessionStore):
        def acquire_lease(self, session_id: str, instance_id: str, ttl: float = 60.0) -> bool:
            return False

    deny_store = _DenyLeaseStore()
    deny_store.save_state(detached_snap)
    peer_mgr = SessionManager(store=deny_store, instance_id="inst-peer-deny")
    reconstruct_calls = []
    monkeypatch.setattr(peer_mgr, "_reconstruct_runtime", lambda *_a, **_kw: reconstruct_calls.append(True))
    with pytest.raises(SessionOwnedElsewhere):
        peer_mgr.create_session_from_state(detached_snap)
    assert reconstruct_calls == []
