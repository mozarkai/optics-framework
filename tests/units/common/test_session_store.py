"""A session whose state is in a store: another server instance carries on with it (#351)."""
import base64

import pytest
from appium import webdriver as appium_webdriver
from fastapi.testclient import TestClient

from optics_framework.common import expose_api
from optics_framework.common.config_handler import Config, DependencyConfig
from optics_framework.common.models import ElementData
from optics_framework.common.session_manager import SessionManager
from optics_framework.common.session_store import (
    FileSessionStore, InMemorySessionStore, SessionOwnedElsewhere, SessionState,
)
from tests.units.fake_appium import AppiumServer

PIXEL = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


def _phone_config():
    capabilities = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "com.shop"}
    return Config(driver_sources=[{"appium": DependencyConfig(enabled=True, url="http://appium.test:4723", capabilities=capabilities)}])


@pytest.fixture
def phone(monkeypatch):
    """An Appium server every instance in the test reaches."""
    server = AppiumServer()
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
    return server


@pytest.fixture
def instances():
    """Two server instances on one store; what they still hold is released after the test."""
    store = InMemorySessionStore()
    first, second = SessionManager(store), SessionManager(store)
    yield first, second
    for manager in (first, second):
        for session_id in list(manager.sessions):
            manager._let_go(session_id)


def _started(manager, elements=None):
    """A session whose phone session is open, as the start route leaves one."""
    session_id = manager.create_session(_phone_config(), None, None, elements, None)
    session = manager.get_session(session_id)
    with session.turn():
        session.driver.launch_app()
    return session


@pytest.mark.parametrize("make", [lambda tmp_path: InMemorySessionStore(), lambda tmp_path: FileSessionStore(str(tmp_path / "store"))])
def test_a_store_returns_the_state_it_was_given_until_it_is_deleted(tmp_path, make):
    store = make(tmp_path)
    state = SessionState(session_id="abc-1", config=Config(), elements=ElementData(elements={"user": ["sanika"]}), version=3)
    store.put_state(state)

    assert store.get_state("abc-1").elements.elements == {"user": ["sanika"]}
    assert [s.session_id for s in store.list_states()] == ["abc-1"]
    assert store.get_state("other") is None
    store.delete_state("abc-1")
    assert store.get_state("abc-1") is None


@pytest.mark.parametrize("make", [lambda tmp_path: InMemorySessionStore(), lambda tmp_path: FileSessionStore(str(tmp_path / "store"))])
def test_one_instance_holds_a_session_at_a_time(tmp_path, make):
    store = make(tmp_path)

    assert store.acquire_lease("abc-1", "first") is True
    assert store.acquire_lease("abc-1", "second") is False
    store.release_lease("abc-1", "second")
    assert store.acquire_lease("abc-1", "second") is False
    store.release_lease("abc-1", "first")
    assert store.acquire_lease("abc-1", "second") is True


def test_a_lease_whose_holder_died_can_be_taken(tmp_path):
    store = FileSessionStore(str(tmp_path / "store"))

    assert store.acquire_lease("abc-1", "dead", ttl_s=-1) is True
    assert store.acquire_lease("abc-1", "alive") is True
    assert store.acquire_lease("abc-1", "third") is False


def test_a_session_id_that_is_a_path_reaches_no_file(tmp_path):
    store = FileSessionStore(str(tmp_path / "store"))
    (tmp_path / "secret.json").write_text(SessionState(session_id="secret", config=Config()).model_dump_json())

    evil = SessionState(session_id="../evil", config=Config())

    assert store.get_state("../secret") is None
    with pytest.raises(ValueError, match="not a session id"):
        store.put_state(evil)
    assert not (tmp_path / "evil.json").exists()


def test_another_instance_carries_on_with_the_same_phone_session(phone, instances):
    first, second = instances
    session = _started(first, ElementData(elements={"user": ["sanika"]}))

    moved = second.get_session(session.session_id)

    assert moved is not session
    assert moved.driver.active_instance.get_session_id() == session.driver.active_instance.get_session_id()
    assert moved.elements.elements == {"user": ["sanika"]}
    assert phone.sessions == 1


def test_the_owning_caller_travels_to_another_instance(phone, instances):
    # #314 ties a session to the API-token caller that started it; that ownership must hold on any
    # worker, so the caller is kept in the shared state, not only in the starting worker's memory.
    first, second = instances
    session = _started(first)
    session.caller = "team-a"
    first.save_session(session)

    moved = second.get_session(session.session_id)

    assert moved.caller == "team-a"


def test_what_one_instance_changes_the_other_sees(phone, instances):
    first, second = instances
    session = _started(first, ElementData())
    moved = second.get_session(session.session_id)

    with moved.turn():
        moved.elements.store("order", "A-17")

    assert first.get_session(session.session_id).elements.elements == {"order": ["A-17"]}


def test_an_uploaded_template_reaches_the_other_instance_as_an_image(phone, instances, tmp_path):
    first, second = instances
    session = _started(first)
    image = tmp_path / "logo.png"
    image.write_bytes(PIXEL)
    with session.turn():
        session.inline_templates["logo"] = str(image)

    moved = second.get_session(session.session_id)

    with open(moved.inline_templates["logo"], "rb") as stored:
        assert stored.read() == PIXEL
    assert moved.inline_templates["logo"] != str(image)


def test_a_session_one_instance_ends_is_gone_on_the_other_and_the_phone_is_quit_once(phone, instances):
    first, second = instances
    session = _started(first)
    second.get_session(session.session_id)

    second.terminate_session(session.session_id)

    assert first.get_session(session.session_id) is None
    assert first.sessions == {}
    assert len(phone.commands("quit")) == 1


def test_a_session_ended_by_an_instance_that_never_held_it_quits_the_phone(phone, instances):
    first, second = instances
    session = _started(first)

    second.terminate_session(session.session_id)

    assert len(phone.commands("quit")) == 1
    assert first.get_session(session.session_id) is None


def test_a_server_that_shuts_down_leaves_a_movable_session_to_the_next_one(phone, instances):
    first, second = instances
    session = _started(first)

    first.terminate_all()

    assert first.sessions == {}
    assert phone.commands("quit") == []
    assert second.get_session(session.session_id).driver.active_instance.get_session_id() == "session-1"


def test_a_session_whose_driver_cannot_move_is_refused_elsewhere_and_ends_with_its_instance(instances):
    first, second = instances
    session_id = first.create_session(Config(), None, None, None, None)

    with pytest.raises(SessionOwnedElsewhere, match="another server instance"):
        second.get_session(session_id)
    assert first.get_session(session_id) is not None

    first.terminate_all()
    assert second.get_session(session_id) is None


def test_a_step_waits_for_the_instance_that_holds_the_session_then_gives_up(phone, instances, monkeypatch):
    first, second = instances
    session = _started(first)
    moved = second.get_session(session.session_id)
    monkeypatch.setattr(second, "_lease_wait_s", 0)

    def step_on_second():
        with moved.turn():
            return "held"

    with session.turn():
        with pytest.raises(SessionOwnedElsewhere, match="busy"):
            step_on_second()
    assert step_on_second() == "held"
    assert second.store.acquire_lease(session.session_id, "anyone") is True


def test_without_a_store_a_session_stays_in_its_process_and_steps_take_no_hold():
    manager, other = SessionManager(), SessionManager()
    session_id = manager.create_session(Config(), None, None, None, None)
    try:
        assert other.get_session(session_id) is None
        with manager.get_session(session_id).turn() as held:
            assert held is None
    finally:
        manager.terminate_session(session_id)


def test_the_api_says_why_a_pinned_session_cannot_be_served_here(instances, monkeypatch):
    first, second = instances
    session_id = first.create_session(Config(), None, None, None, None)
    monkeypatch.setattr(expose_api, "session_manager", second)

    resp = TestClient(expose_api.app).get(f"/v1/sessions/{session_id}/variables")

    assert resp.status_code == 409
    assert "cannot be reached from this one" in resp.json()["detail"]


def test_the_api_serves_a_session_another_instance_started(phone, instances, monkeypatch):
    first, second = instances
    session = _started(first, ElementData(elements={"user": ["sanika"]}))
    monkeypatch.setattr(expose_api, "session_manager", second)
    client = TestClient(expose_api.app)

    assert client.get(f"/v1/sessions/{session.session_id}/variables").json() == {"variables": {"user": ["sanika"]}}
    assert client.put(f"/v1/sessions/{session.session_id}/popup_rules", json={"popup_rules": []}).status_code == 200
    assert client.delete(f"/v1/sessions/{session.session_id}/stop").json()["status"] == "terminated"
    assert first.get_session(session.session_id) is None
