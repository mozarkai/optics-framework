"""The test builder page that optics serve serves, driven in Google Chrome as a person uses it.

The project lives in the browser's own private file system (the same FileSystemDirectoryHandle the folder picker
returns), since a test cannot answer the picker's dialog; every read and write goes through that handle as it does
for a folder on disk. The saved files are then run by ``optics execute``'s runner.
"""
import contextlib
import functools
import http.server
import os
import pathlib
import subprocess
import sys
import threading
import time

import pytest
import uvicorn

from optics_framework.common import expose_api
from tests.units.helpers.test_project_edits import only_added

sync_api = pytest.importorskip("playwright.sync_api")
pytestmark = pytest.mark.black_box

FIXTURE = pathlib.Path(__file__).parent / "web_fixture"
PASSWORD = "open sesame"  # what shop.html takes
WAIT_MS = 30_000  # a keyword's own wait on a Chrome session, with room for a slow CI machine

CONFIG = """\
driver_sources:
  - playwright:
      enabled: true
      capabilities:
        headless: true
        channel: chrome
elements_sources:
  - playwright_page_source:
      enabled: true
  - playwright_find_element:
      enabled: true
  - playwright_screenshot:
      enabled: true
"""

PICKER = "window.showDirectoryPicker = async () => navigator.storage.getDirectory();"
WRITE_FILES = """async (files) => {
  const root = await navigator.storage.getDirectory();
  for (const [name, text] of Object.entries(files)) {
    const parts = name.split("/");
    let dir = root;
    for (const part of parts.slice(0, -1)) dir = await dir.getDirectoryHandle(part, {create: true});
    const writable = await (await dir.getFileHandle(parts.at(-1), {create: true})).createWritable();
    await writable.write(text);
    await writable.close();
  }
}"""
READ_FILES = """async () => {
  const files = {};
  const walk = async (dir, prefix) => {
    for await (const [name, handle] of dir.entries()) {
      if (handle.kind === "directory") await walk(handle, `${prefix}${name}/`);
      else files[prefix + name] = new TextDecoder("utf-8", {ignoreBOM: true}).decode(await (await handle.getFile()).arrayBuffer());
    }
  };
  await walk(await navigator.storage.getDirectory(), "");
  return files;
}"""


# The save lock of the folder the page opened, held until window.releaseSaves() is called.
HOLD_SAVES = """async () => {
  const name = `optics-builder:${(await navigator.storage.getDirectory()).name}`;
  await new Promise((held) => navigator.locks.request(name, () => new Promise((release) => {
    window.releaseSaves = release;
    held();
  })));
}"""
SAVE_WAITING = """async () => (await navigator.locks.query()).pending.some((lock) => lock.name.startsWith("optics-builder:"))"""


def project(site):
    return {
        "config.yaml": CONFIG,
        "modules/modules.csv": f"﻿module_name,module_step,param_1,param_2\r\nOpen Shop,Launch App,{site}/shop.html\r\n",
        "test_data/elements.csv": "Element_Name,Element_ID\nwelcome,css=#welcome\n",
        "test_cases/test_cases.csv": "test_case,test_step\r\nSmoke,Open Shop\r\n",
    }


@contextlib.contextmanager
def serving(app):
    """``app`` on a free port over real HTTP, where the page's screen stream arrives as it is sent."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn did not start"
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@contextlib.contextmanager
def static_site(folder):
    handler = functools.partial(QuietHandler, directory=str(folder))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@pytest.fixture
def chrome():
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            yield browser.new_context()
        finally:
            browser.close()


@pytest.fixture
def served(monkeypatch):
    monkeypatch.setenv("OPTICS_BROWSER_ALLOWED_HOSTS", "127.0.0.1")
    with static_site(FIXTURE) as site, serving(expose_api.app) as url:
        try:
            yield site, url
        finally:
            expose_api.session_manager.terminate_all()


def builder(context, url, files=None):
    """A tab with the builder open on the project in the browser's private file system; console errors are kept."""
    page = context.new_page()
    page.errors = []
    page.on("pageerror", lambda error: page.errors.append(str(error)))
    page.on("console", lambda message: page.errors.append(message.text) if message.type == "error" else None)
    page.add_init_script(PICKER)
    page.goto(f"{url}/builder")
    if files is not None:
        page.evaluate(WRITE_FILES, files)
    page.click("#open-project")
    sync_api.expect(page.locator("#project-name")).to_contain_text("project files")
    return page


def add_step(page, keyword, run=False, **params):
    page.select_option("#keyword", keyword)
    for name, value in params.items():
        page.fill(f"#param-{name}", value)
    steps = page.locator("#steps li")
    before = steps.count()
    page.click("#step-form button[name=run]" if run else "#step-form button[name=add]")
    sync_api.expect(steps).to_have_count(before + 1)
    step = steps.last
    if run:
        sync_api.expect(step).to_have_class("pass", timeout=WAIT_MS)
    return step


def click_box(page, label):
    """Click the box, on the screenshot, of the element whose list entry holds ``label``, as a person does."""
    entries = page.locator("#elements option", has_text=label)
    sync_api.expect(entries.first).to_be_attached(timeout=WAIT_MS)
    rect = page.wait_for_function(
        """(label) => {
            const option = [...document.querySelectorAll('#elements option')].find((o) => o.textContent.includes(label));
            if (!option) return null;
            const index = option.id.replace(/^row-/, '');
            const el = document.querySelector(`#boxes div[data-index='${index}']`);
            if (!el) return null;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0 ? {x: r.x + r.width / 2, y: r.y + r.height / 2} : null;
        }""",
        arg=label,
        timeout=WAIT_MS,
    ).json_value()
    page.mouse.click(rect["x"], rect["y"])


def pick(page, label):
    """Pick an element on the screenshot and wait for its measured locators."""
    click_box(page, label)
    sync_api.expect(page.locator("#candidates tbody tr").first).to_be_visible(timeout=WAIT_MS)


def save(page, module, test_case=""):
    page.fill("#module", module)
    page.fill("#test-case", test_case)
    page.click("#preview")
    sync_api.expect(page.locator("#save")).to_be_enabled()
    page.click("#save")


def test_build_a_test_by_pointing_run_each_step_and_save_it_into_the_project(chrome, served, tmp_path):
    site, url = served
    files = project(site)
    page = builder(chrome, url, files)
    assert '"channel": "chrome"' in page.input_value("#sources")  # the session starts from the project's config.yaml
    page.click("#start")
    sync_api.expect(page.locator("#status")).to_contain_text("Using session", timeout=WAIT_MS)

    add_step(page, "execute_module", run=True, module_name="Open Shop")
    # A slow measurement of an earlier pick never replaces the locators of the element picked after it.
    held = []
    page.route("**/locators", lambda route: route.continue_() if held else held.append(route))
    click_box(page, "Password")
    sync_api.expect(page.locator("#candidates-note")).to_contain_text('input "Password"')
    # What was typed before picking stays in the form when it is drawn again for the picked element.
    page.select_option("#keyword", "enter_text")
    page.fill("#param-text", "ava")
    pick(page, "Username")
    with page.expect_response("**/locators"):
        held[0].continue_()
    assert page.input_value("#element-name") != "password"
    assert "username" in page.locator("#candidates").inner_text()
    page.unroute("**/locators")
    add_step(page, "enter_text", run=True)
    pick(page, "Password")
    assert page.locator("#secret-text").is_checked()  # the server measured the field as secret
    page.fill("#env-text", "SHOP_PASSWORD")
    add_step(page, "enter_text", run=True, text=PASSWORD)
    pick(page, "Log in")
    add_step(page, "press_element", run=True)
    add_step(page, "assert_presence", run=True, elements="${welcome}", timeout="10")
    assert PASSWORD not in page.locator("#steps").inner_text()

    save(page, "Sign In", "Smoke")
    sync_api.expect(page.locator("#status")).to_contain_text("Wrote", timeout=WAIT_MS)
    page.click("#stop")
    sync_api.expect(page.locator("#status")).to_contain_text("Stopped session", timeout=WAIT_MS)
    written = page.evaluate(READ_FILES)
    assert not page.errors

    assert written["config.yaml"] == files["config.yaml"]
    assert all(PASSWORD not in text for text in written.values())
    added = {name: only_added(files[name], written[name]) for name in files}
    assert added["test_cases/test_cases.csv"] == ["Smoke,Sign In\r\n"]
    assert [line.split(",")[1] for line in added["modules/modules.csv"]] == [
        "Execute Module", "Enter Text", "Read Data", "Enter Text", "Press Element", "Assert Presence"]
    assert len(added["test_data/elements.csv"]) == 3

    for name, text in written.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    # optics execute runs the saved suite in a process of its own, reading the password where the file says.
    run = subprocess.run(
        [sys.executable, "-m", "optics_framework.helper.cli", "execute", str(tmp_path), "--output", "plain"],
        env={**os.environ, "SHOP_PASSWORD": PASSWORD}, capture_output=True, text=True, timeout=300,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert PASSWORD not in run.stdout + run.stderr


def test_a_save_never_writes_over_a_file_changed_since_it_was_opened(chrome, served):
    """A second tab and an editor change the files while the page is open; its save writes nothing."""
    site, url = served
    files = project(site)
    first = builder(chrome, url, files)
    second = builder(chrome, url)
    # Editing the save form invalidates an earlier preview until Preview is clicked again.
    page_edit = first
    add_step(page_edit, "launch_app", app_identifier=f"{site}/shop.html")
    page_edit.fill("#module", "Alpha")
    page_edit.click("#preview")
    sync_api.expect(page_edit.locator("#save")).to_be_enabled()
    page_edit.fill("#module", "Again")
    sync_api.expect(page_edit.locator("#save")).to_be_disabled()
    add_step(second, "close_and_terminate_app")

    save(first, "Again")
    sync_api.expect(first.locator("#status")).to_contain_text("Wrote")
    after_first = first.evaluate(READ_FILES)
    save(second, "Close")
    sync_api.expect(second.locator("#status")).to_contain_text("Changed on disk since the project was opened: modules/modules.csv")
    assert second.evaluate(READ_FILES) == after_first

    edited = after_first["modules/modules.csv"] + "Edited,Launch App,x\r\n"
    first.evaluate(WRITE_FILES, {"modules/modules.csv": edited})
    add_step(first, "close_and_terminate_app")
    save(first, "Close")
    sync_api.expect(first.locator("#status")).to_contain_text("Changed on disk since the project was opened: modules/modules.csv")
    assert first.evaluate(READ_FILES)["modules/modules.csv"] == edited

    # Saves of two tabs take turns: while the second holds the save lock, the first one's save waits for it.
    third = builder(chrome, url)
    first.evaluate(HOLD_SAVES)
    add_step(third, "close_and_terminate_app")
    save(third, "Waits")
    first.wait_for_function(SAVE_WAITING)
    assert third.evaluate(READ_FILES)["modules/modules.csv"] == edited
    first.evaluate("window.releaseSaves()")
    sync_api.expect(third.locator("#status")).to_contain_text("Wrote")
    assert "Waits,Close And Terminate App" in third.evaluate(READ_FILES)["modules/modules.csv"]
    assert not first.errors + second.errors + third.errors


def test_a_session_that_ends_mid_build_fails_the_step_and_keeps_the_steps(chrome, served):
    site, url = served
    page = builder(chrome, url, project(site))
    page.click("#start")
    sync_api.expect(page.locator("#status")).to_contain_text("Using session", timeout=WAIT_MS)
    session_id = page.input_value("#session-id")
    add_step(page, "execute_module", run=True, module_name="Open Shop")

    page.request.delete(f"{url}/v1/sessions/{session_id}/stop")
    sync_api.expect(page.locator("#status")).to_contain_text("stopped coming", timeout=WAIT_MS)
    step = add_step(page, "execute_module", module_name="Open Shop")
    step.get_by_role("button", name="Run step 2").click()
    sync_api.expect(page.locator("#status")).to_contain_text("Start or pick a session first")
    page.click("#attach")
    sync_api.expect(page.locator("#status")).to_contain_text(expose_api.SESSION_NOT_FOUND)
    assert page.locator("#steps li").count() == 2


def test_an_element_is_picked_on_the_screenshot_after_a_frame_that_came_without_one(chrome, served, monkeypatch):
    from optics_framework.engines.elementsources.playwright_screenshot import PlaywrightScreenshot

    real, missed = PlaywrightScreenshot.capture_screenshot_bytes, []

    def first_two_time_out(self):
        # As Page.screenshot does on a slow machine while the page loads: the frame then holds the elements alone.
        if len(missed) < 2:
            missed.append(True)
            raise RuntimeError("Page.screenshot: Timeout 10000ms exceeded.")
        return real(self)

    monkeypatch.setattr(PlaywrightScreenshot, "capture_screenshot_bytes", first_two_time_out)
    site, url = served
    page = builder(chrome, url, project(site))
    page.click("#start")
    sync_api.expect(page.locator("#status")).to_contain_text("Using session", timeout=WAIT_MS)
    add_step(page, "execute_module", run=True, module_name="Open Shop")
    pick(page, "Password")
    assert missed == [True, True]


FAIL_A_WRITE_AFTER_AN_EDIT = """() => {
  const original = FileSystemFileHandle.prototype.createWritable;
  const written = [];
  let armed = true;
  FileSystemFileHandle.prototype.createWritable = async function (...args) {
    if (armed && written.length === 1) {
      armed = false;
      const writable = await original.call(written[0]);
      await writable.write("edited while the save was half done");
      await writable.close();
      throw new Error("disk full");
    }
    written.push(this);
    return original.apply(this, args);
  };
}"""


def test_a_failed_save_keeps_an_edit_made_after_it_wrote_a_file(chrome, served):
    """A later write fails after an editor changed the first file: the rollback must not overwrite that edit."""
    site, url = served
    page = builder(chrome, url, project(site))
    add_step(page, "launch_app", app_identifier=f"{site}/shop.html")
    page.evaluate(FAIL_A_WRITE_AFTER_AN_EDIT)

    save(page, "Rollback", "Case")

    sync_api.expect(page.locator("#status")).to_contain_text("not rolled back")
    texts = list(page.evaluate(READ_FILES).values())
    assert texts.count("edited while the save was half done") == 1
    assert not page.errors


DELETE_A_WRITTEN_FILE_THEN_FAIL = """() => {
  const original = FileSystemFileHandle.prototype.createWritable;
  const written = [];
  let armed = true;
  const remove = async (folder, name) => {
    for await (const [entry, handle] of folder.entries()) {
      if (handle.kind === "directory") await remove(handle, name);
      else if (entry === name) await folder.removeEntry(name);
    }
  };
  FileSystemFileHandle.prototype.createWritable = async function (...args) {
    if (armed && written.length === 1) {
      armed = false;
      await remove(await navigator.storage.getDirectory(), written[0].name);
      throw new Error("disk full");
    }
    written.push(this);
    return original.apply(this, args);
  };
}"""


def test_a_failed_save_reports_a_written_file_that_vanished(chrome, served):
    """An editor deletes a file the save wrote: the rollback cannot restore it, so the error names it."""
    site, url = served
    page = builder(chrome, url, project(site))
    add_step(page, "launch_app", app_identifier=f"{site}/shop.html")
    page.evaluate(DELETE_A_WRITTEN_FILE_THEN_FAIL)

    save(page, "Gone", "Case")

    sync_api.expect(page.locator("#status")).to_contain_text("not rolled back")
    assert not page.errors


FAIL_WITH_NEW_FILES = """(scenario) => {
  const createWritable = FileSystemFileHandle.prototype.createWritable;
  let first;
  FileSystemFileHandle.prototype.createWritable = async function (...args) {
    if (!first) {
      first = this;
      return createWritable.apply(this, args);
    }
    const root = await navigator.storage.getDirectory();
    const parent = await root.getDirectoryHandle(first.name === "modules.csv" ? "modules" : "test_cases");
    if (scenario === "deleted") {
      await parent.removeEntry(first.name);
    } else if (scenario !== "untouched") {
      const writable = await createWritable.call(first);
      await writable.write(scenario === "emptied" ? "" : "external edit");
      await writable.close();
    }
    throw new Error("disk full");
  };
}"""


@pytest.mark.parametrize(("scenario", "expected"), [
    ("untouched", None), ("deleted", None), ("edited", "external edit"), ("emptied", ""),
])
def test_failed_save_rolls_back_new_files_unless_an_editor_changed_them(chrome, served, scenario, expected):
    site, url = served
    files = {"config.yaml": CONFIG}
    page = builder(chrome, url, files)
    page.fill("#file-modules", "modules/modules.csv")
    page.fill("#file-test_cases", "test_cases/test_cases.csv")
    add_step(page, "launch_app", app_identifier=f"{site}/shop.html")
    page.evaluate(FAIL_WITH_NEW_FILES, scenario)

    save(page, "New Module", "New Case")

    status = page.locator("#status")
    sync_api.expect(status).to_contain_text("disk full")
    written = page.evaluate(READ_FILES)
    new_files = {name: content for name, content in written.items() if name not in files}
    if expected is None:
        sync_api.expect(status).not_to_contain_text("not rolled back")
        assert new_files == {}
    else:
        assert len(new_files) == 1
        name, content = next(iter(new_files.items()))
        sync_api.expect(status).to_contain_text(f"not rolled back: {name}")
        assert content == expected
    assert not page.errors
