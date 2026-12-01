import asyncio
import base64
import tempfile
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


def test_busy_session_cannot_detach(tmp_path):
    manager = SessionManager()
    sid = manager.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, None, None)
    manager.sessions[sid].state.busy = True

    with pytest.raises(OpticsError) as caught:
        manager.detach_session(sid)
    assert "busy" in caught.value.message.lower()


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
    assert open(rebuilt.inline_templates["a/btn.png"], "rb").read() == b"img-a"
    assert open(rebuilt.inline_templates["b/btn.png"], "rb").read() == b"img-b"
    assert open(rebuilt.inline_templates[".."], "rb").read() == b"img-c"
    assert open(rebuilt.inline_templates["dir/"], "rb").read() == b"img-d"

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

    with TestClient(expose_api.app) as client:
        sid = manager_a.create_session(Config(execution_output_path=str(tmp_path / "out")), None, None, ElementData(), None)
        drv = _NamedDummyDriver("appium", "live-app-id", migratable=True)
        manager_a.sessions[sid].driver = InstanceFallback([drv])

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

        manager_a.sessions[sid].elements = None
        fc = FlowControl(manager_a.sessions[sid], {})
        fc._get_or_create_session_elements().add_element("extracted", "val-1")
        fc._sync_session_state()

        saved = store.get_state(sid)
        assert saved is not None
        assert "logo" in saved.inline_templates_b64
        assert "M1" in saved.modules.modules
        assert saved.elements.elements == {"extracted": ["val-1"]}
        assert saved.config["popup_rules"][0]["name"] == "Allow"
        assert "auth" in saved.apis.collections
        assert (sid, "inst-a") in store.renew_calls

        detached = manager_a.migrate_session(sid)
        assert "logo" in detached.inline_templates_b64
        assert detached.driver_binding.reattach_params["reattach_handle"] == "live-app-id"

        rehydrated = manager_b.get_or_rehydrate(sid)
        assert rehydrated is not None
        assert "logo" in rehydrated.inline_templates
        assert "M1" in rehydrated.modules.modules
        assert rehydrated.elements.elements == {"extracted": ["val-1"]}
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
        await session.event_queue.put(None)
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
