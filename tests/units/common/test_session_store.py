"""A session whose state is in a store: another server instance carries on with it (#351)."""
import asyncio
import base64
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial

import pytest
from appium import webdriver as appium_webdriver
from fastapi.testclient import TestClient
from selenium.common.exceptions import InvalidSessionIdException

from optics_framework.common import expose_api, http_guard, session_manager as manager_module
from optics_framework.common.config_handler import Config, DependencyConfig
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData, ErrorDefinitions
from optics_framework.common.models import TestCaseNode as CaseNode
from optics_framework.common.session_manager import SessionManager
from optics_framework.common.session_store import (
    FileSessionStore, InMemorySessionStore, SessionEnded, SessionOwnedElsewhere, SessionState,
)
from tests.units.fake_appium import AppiumServer

STORES = [lambda tmp_path: InMemorySessionStore(), lambda tmp_path: FileSessionStore(str(tmp_path / "store"))]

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


def _step(copy, change=lambda: None):
    """Run ``change`` as one step of the session on the instance that holds this copy."""
    with copy.turn():
        return change()


def _started(manager, elements=None):
    """A session whose phone session is open, as the start route leaves one."""
    session_id = manager.create_session(_phone_config(), None, None, elements, None)
    session = manager.get_session(session_id)
    with session.turn():
        session.driver.launch_app()
    return session


@pytest.mark.parametrize("make", STORES)
def test_a_store_returns_the_state_it_was_given_until_it_is_deleted(tmp_path, make):
    store = make(tmp_path)
    state = SessionState(session_id="abc-1", config=Config(), elements=ElementData(elements={"user": ["sanika"]}), version=3)
    store.put_state(state)

    assert store.get_state("abc-1").elements.elements == {"user": ["sanika"]}
    assert [s.session_id for s in store.list_states()] == ["abc-1"]
    assert store.get_state("other") is None
    store.delete_state("abc-1")
    assert store.get_state("abc-1") is None


@pytest.mark.parametrize("make", STORES)
def test_one_instance_holds_a_session_at_a_time(tmp_path, make):
    store = make(tmp_path)

    first = store.acquire_lease("abc-1", "first")
    assert first is not None
    assert store.acquire_lease("abc-1", "second") is None
    store.release_lease("abc-1", "not-the-lease")
    assert store.acquire_lease("abc-1", "second") is None
    store.release_lease("abc-1", first)
    assert store.acquire_lease("abc-1", "second") is not None


@pytest.mark.parametrize("make", STORES)
def test_of_many_instances_that_reach_for_a_session_at_once_one_gets_it(tmp_path, make):
    store = make(tmp_path)
    together = threading.Barrier(8)

    def reach(number):
        together.wait()
        return store.acquire_lease("abc-1", f"instance-{number}")

    with ThreadPoolExecutor(8) as instances:
        leases = list(instances.map(reach, range(8)))

    assert len([lease for lease in leases if lease is not None]) == 1


@pytest.mark.parametrize("make", STORES)
def test_a_lease_whose_holder_died_can_be_taken_and_the_dead_holder_cannot_touch_the_new_one(tmp_path, make):
    store = make(tmp_path)
    store.put_state(SessionState(session_id="abc-1", config=Config()))

    dead = store.acquire_lease("abc-1", "same-instance", ttl_s=-1)
    alive = store.acquire_lease("abc-1", "same-instance")

    assert dead is not None
    assert alive not in (None, dead)
    assert store.renew_lease("abc-1", dead) is False
    store.release_lease("abc-1", dead)
    assert store.acquire_lease("abc-1", "third") is None
    assert store.put_state(SessionState(session_id="abc-1", config=Config(), version=9), lease=dead) is False
    assert store.get_state("abc-1").version == 0
    assert store.renew_lease("abc-1", alive) is True
    assert store.put_state(SessionState(session_id="abc-1", config=Config(), version=2), lease=alive) is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_a_store_folder_other_users_can_write_to_is_refused_and_a_private_one_is_used(tmp_path):
    shared, private = tmp_path / "shared", tmp_path / "private"
    shared.mkdir()
    shared.chmod(0o777)
    private.mkdir(mode=0o700)

    folder = str(shared)
    with pytest.raises(OpticsError, match="chmod 700") as refused:
        FileSessionStore(folder)

    assert refused.value.code == Code.E0501
    assert FileSessionStore(str(private)).get_state("abc-1") is None


@pytest.mark.parametrize("make", STORES)
def test_a_caller_at_its_limit_is_refused_by_every_instance_until_a_start_gives_its_place_back(tmp_path, make):
    store = make(tmp_path)
    store.put_state(SessionState(session_id="abc-1", config=Config(), caller="alice"))

    starting, running = store.admit("alice", 2)
    assert starting is not None
    assert running == 1
    assert store.admit("alice", 2) == (None, 2)
    assert store.admit("bob", 2)[0] is not None
    store.settle(starting)
    assert store.admit("alice", 2)[0] is not None


@pytest.mark.parametrize("make", STORES)
def test_an_event_is_handed_out_once_in_the_order_it_came(tmp_path, make):
    store = make(tmp_path)

    store.add_event("abc-1", {"status": "RUNNING"})
    store.add_event("abc-1", {"status": "SUCCESS"})

    assert store.take_events("abc-1") == [{"status": "RUNNING"}, {"status": "SUCCESS"}]
    assert store.take_events("abc-1") == []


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
    assert second.store.acquire_lease(session.session_id, "anyone") is not None


def test_without_a_store_a_session_stays_in_its_process_and_steps_take_no_hold():
    manager, other = SessionManager(), SessionManager()
    session_id = manager.create_session(Config(), None, None, None, None)
    try:
        assert other.get_session(session_id) is None
        with manager.get_session(session_id).turn():
            # No hold to wait for: a second step of the same session starts at once.
            with manager.get_session(session_id).turn():
                assert manager.get_session(session_id).state_version == 0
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


def test_a_step_longer_than_a_hold_lasts_keeps_the_session(phone, instances, monkeypatch):
    first, second = instances
    session = _started(first, ElementData())
    moved = second.get_session(session.session_id)
    monkeypatch.setattr(first, "_lease_s", 0.2)
    monkeypatch.setattr(second, "_lease_wait_s", 0)
    renewed = threading.Event()
    renew = first.store.renew_lease
    monkeypatch.setattr(first.store, "renew_lease", lambda *args: (renew(*args), renewed.set())[0])

    with session.turn():
        session.elements.store("order", "A-17")
        first.store.acquire_lease("another-session", "anyone", ttl_s=0.2)
        while first.store.acquire_lease("another-session", "anyone", ttl_s=0.2) is None:
            pass  # until a hold of 0.2s has run out, so only renewing keeps this step's
        assert renewed.wait(5)
        with pytest.raises(SessionOwnedElsewhere, match="busy"):
            with moved.turn():
                pass

    assert second.store.get_state(session.session_id).elements.elements == {"order": ["A-17"]}


def test_a_step_that_lost_its_hold_says_so_and_does_not_overwrite_the_instance_that_took_over(phone, instances, monkeypatch):
    first, second = instances
    session = _started(first, ElementData())
    moved = second.get_session(session.session_id)
    monkeypatch.setattr(first, "_lease_s", -1)   # a hold that has run out at once, as after a long stall
    monkeypatch.setattr(first.store, "renew_lease", lambda *args: False)

    def overtaken():
        session.elements.store("order", "stale")
        _step(moved, lambda: moved.elements.store("order", "A-17"))

    with pytest.raises(SessionOwnedElsewhere, match="lost its hold"):
        _step(session, overtaken)

    assert first.store.get_state(session.session_id).elements.elements == {"order": ["A-17"]}


def test_a_step_that_waited_while_the_session_ended_is_told_it_is_gone(phone, instances):
    first, second = instances
    session = _started(first)
    moved = second.get_session(session.session_id)
    first.terminate_session(session.session_id)

    ran = []
    step = partial(ran.append, "a step on a session that had ended")

    with pytest.raises(SessionEnded):
        _step(moved, step)

    assert ran == []


def test_a_lookup_never_puts_back_an_older_state(phone, instances):
    first, second = instances
    session = _started(first, ElementData())
    older = first.store.get_state(session.session_id)
    moved = second.get_session(session.session_id)
    with moved.turn():
        moved.elements.store("order", "A-17")
    first.get_session(session.session_id)

    first._refresh(session, older, driver=False)   # a lookup that read the store before that step

    assert session.elements.elements == {"order": ["A-17"]}


def test_a_lookup_leaves_a_session_alone_while_its_step_runs(phone, instances):
    first, second = instances
    session = _started(first, ElementData())
    newer = first.store.get_state(session.session_id)
    newer.elements = ElementData(elements={"order": ["from elsewhere"]})
    newer.version += 1

    with session.turn():
        first.store.put_state(newer)
        assert first.get_session(session.session_id).elements.elements == {}


def test_a_session_whose_first_state_cannot_be_stored_is_not_started(phone, instances, monkeypatch):
    first, _ = instances

    def full_disk(state, lease=None):
        raise OSError("No space left on device")

    monkeypatch.setattr(first.store, "put_state", full_disk)

    config = _phone_config()
    with pytest.raises(OSError, match="No space left"):
        first.create_session(config, None, None, None, None)

    assert first.sessions == {}
    assert first.store.list_states() == []


def test_a_session_is_not_ended_under_a_step_another_instance_runs(phone, instances, monkeypatch):
    first, second = instances
    session = _started(first)
    monkeypatch.setattr(second, "_lease_wait_s", 0)

    with session.turn():
        with pytest.raises(SessionOwnedElsewhere, match="busy"):
            second.terminate_session(session.session_id)

    assert phone.commands("quit") == []
    assert first.get_session(session.session_id) is session


def test_a_step_that_changes_nothing_stores_no_new_version(phone, instances):
    first, second = instances
    session = _started(first, ElementData())
    moved = second.get_session(session.session_id)
    version = first.store.get_state(session.session_id).version

    for instance_copy in (moved, session, moved):
        with instance_copy.turn():
            assert instance_copy.driver.active_instance.get_session_id() == "session-1"

    assert first.store.get_state(session.session_id).version == version


def test_a_driver_that_cannot_say_where_its_session_is_keeps_the_place_it_last_gave(phone, instances, monkeypatch):
    first, second = instances
    session = _started(first)
    monkeypatch.setattr(session.driver.active_instance, "get_reattach_params", lambda: {})

    with session.turn():
        session.config.popup_rules = []

    assert first.store.get_state(session.session_id).driver_binding.reattach["session_id"] == "session-1"
    assert second.get_session(session.session_id).driver.active_instance.get_session_id() == "session-1"


@pytest.mark.parametrize("wait", ["soon", "nan", "inf", "-1"])
def test_a_wait_that_is_no_time_is_refused_when_a_step_first_waits_and_never_without_a_store(phone, instances, monkeypatch, wait):
    monkeypatch.setenv(manager_module.LEASE_WAIT_ENV, wait)
    first, _ = instances
    session = first.get_session(first.create_session(_phone_config(), None, None, None, None))
    ran = []
    step = partial(ran.append, "a step")

    with pytest.raises(OpticsError, match=manager_module.LEASE_WAIT_ENV):
        _step(session, step)

    assert ran == []

    alone = SessionManager()
    local_id = alone.create_session(Config(), None, None, None, None)
    try:
        with alone.get_session(local_id).turn():
            assert alone.get_session(local_id) is not None
    finally:
        alone.terminate_session(local_id)


def test_a_wait_of_zero_answers_a_busy_session_at_once(monkeypatch):
    monkeypatch.setenv(manager_module.LEASE_WAIT_ENV, "0")

    assert manager_module.lease_wait_s() == 0


def test_a_restored_template_and_an_upload_named_like_its_file_do_not_share_a_file(phone, instances, tmp_path):
    first, second = instances
    session = _started(first)
    image = tmp_path / "logo.png"
    image.write_bytes(PIXEL)
    with session.turn():
        session.inline_templates["logo"] = str(image)

    moved = second.get_session(session.session_id)

    assert os.path.dirname(moved.inline_templates["logo"]) != moved._session_dir
    assert os.path.dirname(os.path.dirname(moved.inline_templates["logo"])) == moved._session_dir


def test_a_session_running_a_suite_stays_with_its_instance_as_its_test_cases_are_not_stored(phone, instances):
    first, second = instances
    session_id = first.create_session(_phone_config(), CaseNode(name="Checkout"), None, None, None)
    _step(first.get_session(session_id), first.get_session(session_id).driver.launch_app)

    with pytest.raises(SessionOwnedElsewhere, match="another server instance"):
        second.get_session(session_id)
    assert first.get_session(session_id).test_cases.name == "Checkout"


def test_a_rebuilt_session_knows_the_error_screens_it_was_started_with(phone, instances):
    first, second = instances
    errors = ErrorDefinitions(errors={"E-1": {"match_string": "Payment failed"}})
    session_id = first.create_session(_phone_config(), None, None, None, None, error_definitions=errors)
    _step(first.get_session(session_id), first.get_session(session_id).driver.launch_app)

    assert second.get_session(session_id).error_definitions.errors == {"E-1": {"match_string": "Payment failed"}}


def test_a_session_whose_driver_holds_a_download_stays_with_its_instance_until_it_is_collected(phone, instances, monkeypatch):
    first, second = instances
    session = _started(first)
    downloads = ["report.pdf"]
    monkeypatch.setattr(session.driver.active_instance, "holds_local_state", lambda: bool(downloads), raising=False)
    with session.turn():
        assert session.driver.active_instance.holds_local_state()

    with pytest.raises(SessionOwnedElsewhere, match="download"):
        second.get_session(session.session_id)

    downloads.clear()
    with session.turn():
        assert not session.driver.active_instance.holds_local_state()
    assert second.get_session(session.session_id).driver.active_instance.get_session_id() == "session-1"


def test_a_server_that_stops_frees_the_session_it_kept_for_a_download(phone, instances, monkeypatch):
    first, second = instances
    session = _started(first)
    monkeypatch.setattr(session.driver.active_instance, "holds_local_state", lambda: True, raising=False)
    with session.turn():
        assert first.store.get_state(session.session_id) is not None

    first.terminate_all()

    assert second.get_session(session.session_id).driver.active_instance.get_session_id() == "session-1"


def test_a_phone_session_that_ended_is_not_taken_over(phone, instances):
    first, second = instances
    session = _started(first)
    phone.answers["getTimeouts"] = InvalidSessionIdException("A session is either terminated or not started")

    with pytest.raises(OpticsError) as refused:
        second.get_session(session.session_id)

    assert refused.value.code == Code.E0102
    assert second.sessions == {}


def test_a_phone_session_is_found_again_on_the_server_it_was_attached_through(phone, instances):
    first, second = instances
    session = _started(first)
    driver = session.driver.active_instance
    driver.attach_to_session("session-1", executor_url="http://other-appium.test:4723")

    assert driver.get_reattach_params() == {"session_id": "session-1", "executor_url": "http://other-appium.test:4723"}
    attaches = len(phone.commands("getTimeouts"))
    driver.reattach({"session_id": "session-1", "executor_url": "http://appium.test:4723"})
    assert len(phone.commands("getTimeouts")) == attaches + 1
    driver.reattach({"session_id": "session-1", "executor_url": "http://appium.test:4723"})
    assert len(phone.commands("getTimeouts")) == attaches + 1


@pytest.fixture
def second_worker(phone, instances, monkeypatch):
    """A session the first worker started, and the API of the second, which answers a busy session at once."""
    first, second = instances
    session = _started(first, ElementData())
    monkeypatch.setattr(expose_api, "session_manager", second)
    monkeypatch.setattr(second, "_lease_wait_s", 0)
    return session, TestClient(expose_api.app)


def test_the_api_answers_409_for_a_keyword_on_a_session_another_worker_is_stepping(second_worker):
    session, client = second_worker

    with session.turn():
        busy = client.post(f"/v1/sessions/{session.session_id}/action", json={"mode": "keyword", "keyword": "Sleep", "params": ["0"]})

    assert busy.status_code == 409
    assert "busy on another server instance" in busy.json()["detail"]


def test_an_upload_refused_for_a_busy_session_leaves_its_template_as_it_was(second_worker, instances):
    session, client = second_worker
    upload = {"name": "logo", "image_base64": base64.b64encode(PIXEL).decode()}
    assert client.post(f"/v1/sessions/{session.session_id}/templates", json=upload).status_code == 200
    moved = instances[1].get_session(session.session_id)
    kept = moved.inline_templates["logo"]

    with session.turn():
        newer = {"name": "logo", "image_base64": base64.b64encode(PIXEL + b"newer").decode()}
        refused = client.post(f"/v1/sessions/{session.session_id}/templates", json=newer)

    assert refused.status_code == 409
    assert moved.inline_templates["logo"] == kept
    with open(kept, "rb") as image:
        assert image.read() == PIXEL
    assert [name for name in os.listdir(moved._session_dir) if name.startswith("logo")] == [os.path.basename(kept)]


def test_appium_settings_are_not_changed_under_a_step_another_worker_runs(second_worker, phone):
    session, client = second_worker

    with session.turn():
        busy = client.put(f"/v1/sessions/{session.session_id}/appium_settings", json={"settings": {"autoClickAlertSelector": "ok"}})

    assert busy.status_code == 409
    assert phone.commands("updateSettings", "update_settings") == []


def test_the_api_counts_the_popup_rules_it_was_given(second_worker):
    session, client = second_worker
    rule = {"when": {"text": "Allow"}, "action": {"click": {"text": "Allow"}}}

    replaced = client.put(f"/v1/sessions/{session.session_id}/popup_rules", json={"popup_rules": []})

    assert replaced.json() == {"popup_rules": 0}
    assert rule["when"] == {"text": "Allow"}


def test_another_callers_session_is_not_found_and_not_rebuilt_on_any_worker(phone, instances, monkeypatch):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:tok-alice-1, bob:tok-bob-2")
    first, second = instances
    pinned = first.create_session(Config(), None, None, None, None, caller="alice")
    movable = first.create_session(_phone_config(), None, None, None, None, caller="alice")
    with first.get_session(movable).turn():
        first.get_session(movable).driver.launch_app()
    monkeypatch.setattr(expose_api, "session_manager", second)
    client = TestClient(expose_api.app)
    alice, bob = {"Authorization": "Bearer tok-alice-1"}, {"Authorization": "Bearer tok-bob-2"}

    assert client.get(f"/v1/sessions/{pinned}/variables", headers=bob).status_code == 404
    assert client.get(f"/v1/sessions/{movable}/variables", headers=bob).status_code == 404
    assert second.sessions == {}
    assert client.get(f"/v1/sessions/{pinned}/variables", headers=alice).status_code == 409
    assert client.get(f"/v1/sessions/{movable}/variables", headers=alice).status_code == 200


def test_the_events_of_a_step_reach_the_stream_of_another_worker(second_worker, instances, monkeypatch):
    session, _ = second_worker
    first, second = instances
    moved = second.get_session(session.session_id)

    async def emitted_on_first_read_on_second():
        monkeypatch.setattr(expose_api, "session_manager", first)
        await expose_api._emit(session, {"status": "RUNNING"})
        monkeypatch.setattr(expose_api, "session_manager", second)
        return await asyncio.wait_for(expose_api._next_event(moved, []), 5)

    assert asyncio.run(emitted_on_first_read_on_second()) == {"status": "RUNNING"}
