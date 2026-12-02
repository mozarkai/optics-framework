import tempfile
import time
from pathlib import Path

import pytest

from optics_framework.api.keywords import build_keywords
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.Junit_eventhandler import get_junit_handler_registry
from optics_framework.common.logging_config import mask_secrets, use_secrets
from optics_framework.common.models import DriverBinding, ElementData, SessionState
from optics_framework.common.session_manager import InMemorySessionStore, SessionManager
from optics_framework.common.utils import store_result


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
    assert manager.store.list_states() == []

    session_id = manager.create_session(Config(execution_output_path=output), None, None, None, None)
    manager.terminate_session(session_id)
    assert sorted(path.name for path in (tmp_path / "output").glob("junit_output*.xml")) == ["junit_output.xml"]
    assert manager.store.get_state(session_id) is None


def test_another_manager_rebuilds_a_driverless_recipe_and_leaves_a_driver_where_it_is(tmp_path):
    store = InMemorySessionStore()
    origin = SessionManager(store)
    elements = ElementData()
    elements.add_element("login", "id:login")
    config = Config(execution_output_path=str(tmp_path / "output"))
    session_id = origin.create_session(config, None, None, elements, None)
    origin.get_session(session_id).elements.store("balance", "42")
    store_result(origin.get_session(session_id).elements, "password", "s3cret-value")
    recipe = SessionState.model_validate(store.get_state(session_id).model_dump(mode="json"))
    sticky = recipe.model_copy(deep=True)
    sticky.driver_binding = DriverBinding(driver_type="appium", endpoint="http://127.0.0.1:4723")
    origin.terminate_session(session_id)

    recipe.owner_instance_id = None
    recipe.lease_expires_at = None
    store.put_state(recipe)
    moved = SessionManager(store)
    session = moved.get_session(session_id)
    assert session is not None
    assert (session.session_id, session.elements.get_first("login"), session.elements.get_first("balance"), session.driver) == (
        session_id, "id:login", "42", None,
    )
    use_secrets(session.elements.secrets)
    assert mask_secrets("see s3cret-value here") == "see **** here"
    session.elements.store("after", "1")
    kept = SessionState.model_validate(store.get_state(session_id).model_dump(mode="json"))
    moved.terminate_session(session_id)
    kept.owner_instance_id = None
    kept.lease_expires_at = None
    store.put_state(kept)
    again = SessionManager(store)
    rebuilt = again.get_session(session_id)
    assert rebuilt is not None
    assert rebuilt.elements.get_first("after") == "1"
    again.terminate_session(session_id)

    store.put_state(sticky)
    assert SessionManager(store).get_session(session_id) is None
    assert store.get_state(session_id).driver_binding.driver_type == "appium"
    store.delete_state(session_id)


def test_a_calculation_on_a_session_opened_without_elements_is_in_the_rebuilt_recipe(tmp_path):
    store = InMemorySessionStore()
    origin = SessionManager(store)
    session_id = origin.create_session(
        Config(execution_output_path=str(tmp_path / "output")), None, None, None, None,
    )
    build_keywords(origin.get_session(session_id), device=False).flow_control.evaluate("${saved}", "1 + 1")
    recipe = SessionState.model_validate(store.get_state(session_id).model_dump(mode="json"))
    origin.terminate_session(session_id)

    recipe.owner_instance_id = None
    recipe.lease_expires_at = None
    store.put_state(recipe)
    moved = SessionManager(store)
    rebuilt = moved.get_session(session_id)
    assert rebuilt is not None
    assert rebuilt.elements.get_first("saved") == "2"
    moved.terminate_session(session_id)


def test_a_live_lease_stays_with_its_owner(tmp_path):
    store = InMemorySessionStore()
    origin = SessionManager(store)
    session_id = origin.create_session(
        Config(execution_output_path=str(tmp_path / "output")), None, None, None, None,
    )
    origin_dir = Path(origin.sessions[session_id]._session_dir)
    assert store.acquire_lease(session_id, origin.instance_id, 30) is True
    other = SessionManager(store)
    assert other.get_session(session_id) is None
    other.terminate_session(session_id)
    assert store.get_state(session_id) is not None
    assert store.get_state(session_id).owner_instance_id == origin.instance_id
    assert get_junit_handler_registry().get_handler(session_id) is not None
    assert session_id in get_event_manager_registry().get_active_sessions()

    store.get_state(session_id).lease_expires_at = time.time() - 1
    taken = other.get_session(session_id)
    assert taken is not None
    assert store.get_state(session_id).owner_instance_id == other.instance_id
    taken_dir = Path(taken._session_dir)
    origin.terminate_session(session_id)
    assert store.get_state(session_id) is not None
    assert origin_dir.is_dir()
    assert get_junit_handler_registry().get_handler(session_id) is not None
    other.terminate_session(session_id)
    assert store.get_state(session_id) is None
    assert not taken_dir.exists()
    assert get_junit_handler_registry().get_handler(session_id) is None


def test_a_failed_rebuild_releases_the_lease_and_keeps_the_recipe(tmp_path, monkeypatch):
    store = InMemorySessionStore()
    origin = SessionManager(store)
    session_id = origin.create_session(
        Config(execution_output_path=str(tmp_path / "output")), None, None, None, None,
    )
    recipe = SessionState.model_validate(store.get_state(session_id).model_dump(mode="json"))
    origin.terminate_session(session_id)
    recipe.owner_instance_id = None
    recipe.lease_expires_at = None
    store.put_state(recipe)

    def fail(_session_id, _state):
        raise OpticsError(Code.E0501, message="cannot rebuild")

    monkeypatch.setattr("optics_framework.common.session_manager._session_from_state", fail)
    moved = SessionManager(store)
    with pytest.raises(OpticsError) as caught:
        moved.get_session(session_id)
    assert caught.value.code == Code.E0501
    kept = store.get_state(session_id)
    assert kept is not None
    assert kept.owner_instance_id is None
    assert SessionManager(store).store.acquire_lease(session_id, "later-owner", 30) is True
