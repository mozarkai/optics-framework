"""optics execute --on: one suite on several devices at once, each a real Chrome, read through the one report it writes."""
import contextlib
import csv
import json
import os
import pathlib
import queue
import re
import shutil
import signal
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET  # nosec B405
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytestmark = pytest.mark.black_box

STORE_PAGE = pathlib.Path(__file__).parent / "web_fixture" / "index.html"
STORE = STORE_PAGE.as_uri()
SOURCES = ("elements_sources:\n  - playwright_find_element: {enabled: true}\n"
           "  - playwright_page_source: {enabled: true}\n  - playwright_screenshot: {enabled: true}\n")
CHROME = "    driver_sources:\n      - playwright: {enabled: true, capabilities: {channel: chrome, headless: true}}\n"


def _devices(*names, values=None):
    values = values or {}
    return SOURCES + "devices:\n" + "".join(
        f"  {name}:\n{CHROME}" + (f"    values: {{email: {values[name]}}}\n" if name in values else "") for name in names)


SHOP_MODULES = (
    "module_name,module_step,param_1,param_2\n"
    f"Open Store,Launch App,{STORE}\n"
    "Sign In,Enter Text,Email,${email}\nSign In,Enter Text,#password,secret\nSign In,Press Element,Sign in\n"
    "Sign In,Assert Presence,Welcome,5\n"
    "Is Rider,Assert Presence,rider@example.com,1\n"
    "Leave,Close And Terminate App\n"
    "Pause,Sleep,0\n"
)


def _project(folder, config, cases, modules=SHOP_MODULES):
    (folder / "config.yaml").write_text(config)
    (folder / "modules.csv").write_text(modules)
    with open(folder / "test_cases.csv", "w", newline="", encoding="utf-8") as written:
        csv.writer(written).writerows([("test_case", "test_step"), *cases])
    return folder


def _suites(folder):
    """Each test suite of the run's report by its device, with its test cases as (name, status, moved from)."""
    root = ET.parse(folder / "execution_output" / "junit_output.xml").getroot()  # nosec B314
    return {suite.get("device", ""): [(case.get("name"), case.get("status"), case.get("moved_from"))
                                      for case in suite.iter("testcase")] for suite in root.iter("testsuite")}


@pytest.fixture(scope="session")
def chrome():
    """Skip a test that drives Google Chrome where it is not installed; in CI a missing Chrome is an error."""
    playwright_api = pytest.importorskip("playwright.sync_api")
    try:
        with playwright_api.sync_playwright() as playwright:
            playwright.chromium.launch(channel="chrome", headless=True).close()
    except Exception as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Google Chrome is not installed: {e}")


SHOP = [("Suite Setup", "Open Store"), ("Sign In", "Sign In"), ("Rider Check", "Is Rider"), ("Suite Teardown", "Leave")]
RIDERS = {"PH1": "rider@example.com", "PH2": "driver@example.com"}


def test_each_device_runs_the_suite_with_its_own_values_and_the_report_holds_a_suite_for_each(tmp_path, cli, chrome):
    folder = _project(tmp_path, _devices("PH1", "PH2", values=RIDERS), SHOP)
    result = cli("execute", str(folder), "--on", "ph*", "--output", "plain")
    names = [case for case, _ in SHOP]
    shown = " ".join(result.stdout.split())
    assert (result.returncode, _suites(folder)) == (1, {
        "PH1": [(name, "PASS", None) for name in names],
        "PH2": [(name, "FAIL" if name == "Rider Check" else "PASS", None) for name in names],
    })
    differs = '"Rider Check": PASS on PH1; FAIL on PH2: \'rider@example.com\' is not on the screen. [E0201]'
    lines = re.findall(r'(PASS|FAIL) +test case "Rider Check" on (PH\d)', result.stdout)
    assert (sorted(lines), differs in shown) == ([("FAIL", "PH2"), ("PASS", "PH1")], True)
    own = sorted(path.parent.name for path in (folder / "execution_output").glob("*/junit_output.xml"))
    captured = sorted(path.name.split("-")[-1] for path in (folder / "execution_output" / "PH2").glob("*-failure_*"))
    assert (own, captured) == (["PH1", "PH2"], ["failure_Rider Check_PH2.html", "failure_Rider Check_PH2.jpg"])
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        page = browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        alone = tmp_path / "published" / "report.html"
        alone.parent.mkdir()
        shutil.copy(folder / "execution_output" / "report.html", alone)
        page.goto(alone.as_uri())
        failed = page.locator("tr:has(th:text-is('Rider Check')) button")
        failed.click()
        shot = page.locator(f"#{failed.get_attribute('aria-controls')} img")
        page.wait_for_function("image => image.complete && image.naturalWidth > 0", arg=shot.element_handle())
        differs_html = page.locator(".differs").inner_text()
        lanes = page.locator(".lane .device").all_inner_texts()
        buttons = failed.count()
        browser.close()
    assert (buttons, "Passed on PH1" in differs_html, "'rider@example.com' is not on the screen." in differs_html, lanes, errors) == (
        1, True, True, ["PH1", "PH2"], [])


def _wrapped(tests):
    """What a device that took ``tests`` runs: its suite setup, each test in its own setup and teardown, its suite teardown."""
    if not tests:
        return []
    return ["Suite Setup", *(step for test in tests for step in (f"Setup ({test})", test, f"Teardown ({test})")), "Suite Teardown"]


def _own_report(folder, device):
    root = ET.parse(folder / "execution_output" / device / "junit_output.xml").getroot()  # nosec B314
    return [case.get("name") for case in root.iter("testcase")]


def test_split_runs_each_test_case_once_with_its_own_setup_and_teardown_and_a_suite_setup_on_each_device(tmp_path, cli, chrome):
    tests = [f"Case {n}" for n in range(1, 7)]
    cases = [("Suite Setup", "Open Store"), ("Setup", "Pause"), *((name, "Pause") for name in tests),
             ("Teardown", "Pause"), ("Suite Teardown", "Leave")]
    folder = _project(tmp_path, _devices("PH1", "PH2"), cases)
    result = cli("execute", str(folder), "--on", "PH1", "PH2", "--split", "--output", "plain")
    ran = {device: [name for name, _, _ in suite] for device, suite in _suites(folder).items()}
    took = {device: [name for name in names if name in tests] for device, names in ran.items()}
    assert (result.returncode, sorted(took["PH1"] + took["PH2"])) == (0, tests)
    assert ran == {device: _wrapped(took[device]) for device in ("PH1", "PH2")}
    assert {device: _own_report(folder, device) for device in ("PH1", "PH2")} == ran


BROKEN = "  PH3:\n    driver_sources:\n      - playwrite: {enabled: true}\n"
OPEN = [SHOP[0], ("Store Is Open", "Pause"), SHOP[-1]]
NAMED = 'ERROR    device "PH3": did not start: Device PH3 did not start'


def test_a_device_that_cannot_start_errs_its_test_cases_when_each_device_runs_the_suite(tmp_path, cli, chrome):
    folder = _project(tmp_path, _devices("PH1", "PH2") + BROKEN, OPEN)
    result = cli("execute", str(folder), "--on", "PH*", "--output", "plain")
    passed, errors = ([(name, status, None) for name, _ in OPEN] for status in ("PASS", "ERROR"))
    assert (result.returncode, NAMED in result.stdout, _suites(folder)) == (1, True, {"PH1": passed, "PH2": passed, "PH3": errors})


def test_a_device_that_cannot_start_leaves_its_share_to_the_others_when_they_split_the_suite(tmp_path, cli, chrome):
    folder = _project(tmp_path, _devices("PH1", "PH2") + BROKEN, OPEN)
    result = cli("execute", str(folder), "--on", "PH*", "--split", "--output", "plain")
    suites = _suites(folder)
    ran = sorted(name for device in ("PH1", "PH2") for name, status, _ in suites[device] if name == "Store Is Open" and status == "PASS")
    assert (result.returncode, NAMED in result.stdout, suites["PH3"], ran) == (0, True, [], ["Store Is Open"])


def _chrome_binary():
    windows = [os.path.join(os.environ[root], "Google", "Chrome", "Application", "chrome.exe")
               for root in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA") if root in os.environ]
    places = ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", shutil.which("google-chrome"),
              shutil.which("google-chrome-stable"), shutil.which("chrome"), *windows)
    found = next((place for place in places if place and os.path.exists(place)), None)
    if found is None:
        pytest.skip("Google Chrome is not on this machine")
    return found


def _written(file):
    """The text of ``file`` once it is written; nothing while it is not there, or while Windows refuses a read of a file
    that Chrome holds open to write it."""
    try:
        return file.read_text().strip()
    except OSError:
        return ""


@pytest.fixture
def farm(chrome):
    """A real Chrome for PH1 and one for PH2, each reachable over CDP; the test can kill either one."""
    started = {}
    for device in ("PH1", "PH2"):
        profile = tempfile.mkdtemp(prefix="optics_farm_")
        process = subprocess.Popen(  # nosec B603
            [_chrome_binary(), "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile}",
             "--no-first-run", "--no-default-browser-check", "--use-mock-keychain", "--password-store=basic", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port_file = pathlib.Path(profile) / "DevToolsActivePort"
        deadline = time.monotonic() + 30
        while not (port := _written(port_file)) and time.monotonic() < deadline:
            time.sleep(0.1)
        started[device] = (process, profile, port.split()[0])
    yield started
    for process, profile, _ in started.values():
        process.kill()
        process.wait()
        shutil.rmtree(profile, ignore_errors=True)


def _farm_config(farm):
    return SOURCES + "devices:\n" + "".join(
        f"  {device}:\n    driver_sources:\n      - playwright: {{enabled: true, url: 'http://127.0.0.1:{port}', "
        "capabilities: {context: existing}}\n" for device, (_, _, port) in farm.items())


FARM_MODULES = SHOP_MODULES + "Wait,Sleep,3\n"
FARM_CASES = [("Long", "Open Store"), ("Long", "Wait"), ("Long", "Open Store"), ("Quick A", "Open Store"), ("Quick B", "Open Store")]


_RUNS: list["_Run"] = []


@pytest.fixture(autouse=True)
def _no_run_outlives_its_test():
    yield
    while _RUNS:
        run = _RUNS.pop()
        if not run.ended:
            _kill_all(run)


class _Run(subprocess.Popen):
    """``optics execute`` in a process group of its own, which a test can stop as a terminal stops its foreground group.

    A thread reads what the run prints from its start, so the run never blocks on a full pipe."""

    def __init__(self, folder, *arguments):
        group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if sys.platform == "win32" else {"start_new_session": True}
        self.errors = folder / "stderr.txt"
        with open(self.errors, "w", encoding="utf-8") as errors:
            super().__init__(  # nosec B603
                [sys.executable, "-m", "optics_framework.helper.cli", "execute", str(folder), *arguments],
                stdout=subprocess.PIPE, stderr=errors, text=True, env={**os.environ, "PYTHONFAULTHANDLER": "1"}, **group)
        self.printed: queue.Queue = queue.Queue()
        self.seen: list[str] = []
        self.ended = False
        _RUNS.append(self)
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.stdout:
            self.printed.put(line)
        self.printed.put(None)

    def lines(self, timeout=120):
        """Each line the run prints until it ends; a run that has not ended within ``timeout`` seconds is killed and fails."""
        deadline = time.monotonic() + timeout
        while not self.ended:
            try:
                line = self.printed.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                self._fail(timeout)
            if line is None:
                self.ended = True
                return
            self.seen.append(line)
            yield line

    def end(self, timeout=120):
        """The run's exit code once its output ends.

        A device's process holds the output where a child inherits its parent's, as on POSIX: there the output ends
        only when every device has ended too."""
        for _ in self.lines(timeout):
            pass
        return self.wait()

    def _fail(self, timeout):
        if sys.platform != "win32":
            # Each Python process of the run writes the stack of each of its threads to the run's stderr.
            os.killpg(self.pid, signal.SIGABRT)
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.wait(5)
        _kill_all(self)
        pytest.fail(f"The run did not end within {timeout} s. It printed:\n{''.join(self.seen)}\n"
                    f"On stderr:\n{self.errors.read_text(encoding='utf-8', errors='replace')[-20000:]}")


def _stop_group(run, stop):
    """Stop every process of the run's group, as Ctrl-C in a terminal does; Windows sends a group only Ctrl-Break."""
    if sys.platform == "win32":
        os.kill(run.pid, signal.CTRL_BREAK_EVENT)
    else:
        os.killpg(run.pid, stop)


def _kill(pid):
    """End ``pid`` at once: SIGKILL, or on Windows TerminateProcess, which os.kill calls for a signal like SIGTERM."""
    os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))


def _kill_all(run):
    if sys.platform == "win32":
        # A pid frees when its process ends, and Windows may hand it to another one.
        if run.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(run.pid)], capture_output=True, check=False)  # nosec B603 B607
    else:
        # The group may have ended since the run was found stuck.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(run.pid, signal.SIGKILL)


def _processes():
    """Every running process: its parent's pid and its command line, by its pid."""
    if sys.platform == "win32":
        script = 'Get-CimInstance Win32_Process | ForEach-Object { "$($_.ProcessId) $($_.ParentProcessId) $($_.CommandLine)" }'
        listing = subprocess.run(  # nosec B603 B607
            ["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, check=True).stdout
    else:
        # -ww: procps cuts a piped listing at 80 columns, before "spawn_main" in a worker's command line.
        listing = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,ppid=,command="],  # nosec B603 B607
                                 capture_output=True, text=True, check=True).stdout
    found = {}
    for line in listing.splitlines():
        # A line that is not "<pid> <parent pid> [command]", as a blank one, names no process.
        fields = line.split(None, 2)
        if len(fields) >= 2 and fields[0].isdigit() and fields[1].isdigit():
            found[int(fields[0])] = (int(fields[1]), fields[2] if len(fields) == 3 else "")
    return found


def _pool_and_devices(run):
    """The pid of the run's pool and those of its device processes.

    The pool is the parent of the devices: in a virtual environment on Windows, ``run`` is a launcher that starts the
    pool as its child."""
    processes = _processes()
    tree, below = set(), {run.pid}
    while below:
        tree |= below
        below = {pid for pid, (parent, _) in processes.items() if parent in below} - tree
    devices = sorted(pid for pid in tree if pid in processes and "spawn_main" in processes[pid][1])
    pools = {processes[pid][0] for pid in devices}
    assert len(pools) == 1, (f"the device processes {devices} have the parents {pools}; the run's tree is {sorted(tree)} "
                             f"in a listing of {len(processes)} processes")
    return pools.pop(), devices


def _until_running(run, case_pattern, devices=2):
    """Read the run's lines until ``devices`` devices print RUNNING for a test case whose name matches ``case_pattern``;
    the devices that did."""
    running: set[str] = set()
    for line in run.lines():
        running.update(re.findall(rf'RUNNING +test case "{case_pattern}" on (PH\d)', line))
        if len(running) == devices:
            break
    return running


def _kill_on_long(run, farm, kills):
    """Kill the Chrome of each device that starts "Long", ``kills`` times at most; the devices killed, in order."""
    killed = []
    for line in run.lines():
        started = re.search(r'RUNNING +test case "Long" on (PH\d)', line)
        if started and len(killed) < kills and started.group(1) not in killed:
            farm[started.group(1)][0].kill()
            killed.append(started.group(1))
    return killed


@pytest.mark.parametrize(("arguments", "kills", "code"), [
    (["--split"], 1, 0),
    (["--split"], 2, 1),
], ids=["the case moves and passes", "a case that loses a second device keeps its error"])
def test_a_device_lost_in_a_test_case_hands_it_to_another_device_once(tmp_path, farm, arguments, kills, code):
    folder = _project(tmp_path, _farm_config(farm), FARM_CASES, FARM_MODULES)
    run = _Run(folder, "--on", "PH1", "PH2", *arguments, "--output", "plain")
    killed = _kill_on_long(run, farm, kills)
    suites = _suites(folder)
    first, second = killed[0], next(device for device in farm if device != killed[0])
    long = next(case for case in suites[second] if case[0] == "Long")
    expected = ("Long", "PASS" if kills == 1 else "ERROR", first)
    assert (run.wait(120), len(killed), long, [case for case in suites[first] if case[0] == "Long"]) == (code, kills, expected, [])


@pytest.mark.parametrize("in_step", [True, False],
                         ids=["in a step that drives the browser", "between steps, so the next one connects again"])
def test_a_device_lost_while_each_device_runs_the_suite_errs_its_remaining_test_cases(tmp_path, farm, gate, in_step):
    modules = FARM_MODULES + f"Held,Launch App,http://127.0.0.1:{gate.server_port}/held\n"
    folder = _project(tmp_path, _farm_config(farm), [("Long", "Held"), *FARM_CASES[1:]], modules)
    run = _Run(folder, "--on", "PH1", "PH2", "--output", "plain")
    if in_step:
        assert all(gate.came.acquire(timeout=60) for _ in range(2)), "the devices never opened the page"
        farm["PH1"][0].kill()
    gate.open.set()
    for line in run.lines():
        if re.search('RUNNING +keyword "Sleep" on PH1', line) and farm["PH1"][0].poll() is None:
            farm["PH1"][0].kill()
    suites = _suites(folder)
    lost = any('device "PH1": lost:' in line for line in run.seen)
    assert (run.wait(120), lost, suites["PH1"], suites["PH2"]) == (
        1, True, [(name, "ERROR", None) for name in ("Long", "Quick A", "Quick B")],
        [(name, "PASS", None) for name in ("Long", "Quick A", "Quick B")])


def test_a_browser_lost_between_steps_errs_each_remaining_test_case_of_a_run_without_a_pool(tmp_path, farm):
    port = farm["PH1"][2]
    config = SOURCES + f"driver_sources:\n  - playwright: {{enabled: true, url: 'http://127.0.0.1:{port}', capabilities: {{context: existing}}}}\n"
    folder = _project(tmp_path, config, FARM_CASES, FARM_MODULES)
    run = _Run(folder, "--output", "plain")
    for line in run.lines():
        if re.search('RUNNING +keyword "Sleep"', line) and farm["PH1"][0].poll() is None:
            farm["PH1"][0].kill()
    assert (run.wait(120), [case for suite in _suites(folder).values() for case in suite]) == (
        1, [(name, "ERROR", None) for name in ("Long", "Quick A", "Quick B")])


if sys.platform == "win32":
    # A console event goes to a process group, and the only one a group can be sent is Ctrl-Break: SIGBREAK, 128 + 21.
    STOPS = [pytest.param([], signal.SIGBREAK, True, 149, id="Ctrl-Break to the run's group"),
             pytest.param(["--split"], signal.SIGBREAK, True, 149, id="Ctrl-Break to the run's group while it splits")]
else:
    STOPS = [pytest.param([], signal.SIGINT, True, 130, id="Ctrl-C to the terminal's group"),
             pytest.param(["--split"], signal.SIGTERM, False, 143, id="SIGTERM to the pool while it splits")]


@pytest.mark.parametrize(("arguments", "stop", "group", "code"), STOPS)
def test_a_stopped_pool_run_ends_every_device_and_reports_what_each_was_running(tmp_path, chrome, arguments, stop, group, code):
    modules = SHOP_MODULES + "Hold,Sleep,30\n"
    folder = _project(tmp_path, _devices("PH1", "PH2"), [SHOP[0], ("Hold", "Hold"), ("Also Hold", "Hold"), SHOP[-1]], modules)
    run = _Run(folder, "--on", "PH1", "PH2", *arguments, "--output", "plain")
    _until_running(run, "(?:Also )?Hold")
    if group:
        _stop_group(run, stop)
    else:
        run.send_signal(stop)
    # Well inside the 30 s each device holds: a stop that a device misses fails here, with the run's output.
    ended = run.end(timeout=25)
    held = sorted((device, status) for device, suite in _suites(folder).items()
                  for name, status, _ in suite if "Hold" in name and status != "NOT_RUN")
    assert (ended, held) == (code, [("PH1", "ERROR"), ("PH2", "ERROR")])


def _own_results(folder, device):
    """Each test case of ``device``'s own report as (name, status, code); none when it wrote no report."""
    report = folder / "execution_output" / device / "junit_output.xml"
    if not report.exists():
        return []
    cases = ET.parse(report).getroot().iter("testcase")  # nosec B314
    return [(case.get("name"), case.get("status"), next((found.get("code") for found in case if found.tag in ("error", "failure")), None))
            for case in cases]


@pytest.mark.skipif(sys.platform == "win32", reason="a Windows device holds no handle of the run's output, so nothing "
                    "tells the test when a device whose pool was killed has ended")
def test_a_pool_killed_outright_stops_each_device_with_its_own_report(tmp_path, chrome):
    """A pool that ends with no stop (SIGKILL, a crash) tells its devices by closing their stop pipes.

    With ``--split`` and one test case, one device is in the test case and the other waits for one, exercising both paths."""
    modules = SHOP_MODULES + "Hold,Sleep,30\n"
    folder = _project(tmp_path, _devices("PH1", "PH2"), [SHOP[0], ("Hold", "Hold"), SHOP[-1]], modules)
    run = _Run(folder, "--on", "PH1", "PH2", "--split", "--output", "plain")
    holding = _until_running(run, "Hold", devices=1)
    _kill(run.pid)
    ended = run.end(timeout=25)
    reports = {device: _own_results(folder, device) for device in ("PH1", "PH2")}
    stopped = [("Suite Setup", "PASS", None), ("Hold", "ERROR", "E0706")]
    assert (ended, reports) == (-signal.SIGKILL, {device: stopped if device in holding else [] for device in ("PH1", "PH2")})


class _Silent(BaseHTTPRequestHandler):
    """A browser's DevTools endpoint that takes the request and never answers it, as a hung device does."""

    def do_GET(self):
        self.server.asked.release()
        self.connection.settimeout(60)
        # The client sends nothing more, so the read ends only once it gives up: a close, or a reset when its process ends.
        with contextlib.suppress(OSError):
            self.connection.recv(1)
        self.server.closed.release()

    def log_message(self, *args):
        pass


@pytest.fixture
def silent_devices():
    """The config of PH1 and PH2, each a browser whose connect hangs, and the server: its ``asked`` counts the connects
    begun, and its ``closed`` the connects that gave up."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Silent)
    server.asked, server.closed = threading.Semaphore(0), threading.Semaphore(0)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    config = SOURCES + "devices:\n" + "".join(
        f"  {device}:\n    driver_sources:\n      - playwright: {{enabled: true, url: 'http://127.0.0.1:{server.server_port}', "
        "capabilities: {context: existing}}\n" for device in ("PH1", "PH2"))
    yield config, server
    server.shutdown()
    server.server_close()


def _given_up(server, connects, within):
    """How many of ``connects`` connects to ``server`` close within ``within`` seconds."""
    deadline = time.monotonic() + within
    return sum(server.closed.acquire(timeout=max(0.0, deadline - time.monotonic())) for _ in range(connects))


def _stops_until_given_up(server, stop):
    """Stop the run, then stop it again if its devices still connect 2 s later; the connects that each stop ended."""
    stop()
    first = _given_up(server, 2, within=2)
    if first < 2:
        stop()
    return first, _given_up(server, 2 - first, within=10)


def test_stops_that_come_again_end_devices_that_hold_the_first_one_for_their_connect(tmp_path, silent_devices):
    """A device holds the first stop while its session starts, so the server is not left a session nothing ends; the
    next stop ends it at once. Two devices whose connect hangs are stopped from the terminal.

    On Windows, Ctrl-Break reaches every process of the console group, the browser driver a device connects through
    too: when the driver ends, the connect fails at the first stop and nothing is left to hold. There the run must
    still end at once, with its exit code."""
    config, server = silent_devices
    folder = _project(tmp_path, config, [("Store Is Open", "Pause")])
    run = _Run(folder, "--on", "PH1", "PH2", "--output", "plain")
    assert all(server.asked.acquire(timeout=60) for _ in range(2)), "the devices never began to connect"
    # Ctrl-C exits 130 as KeyboardInterrupt does; Ctrl-Break, Windows' only stop for a group, exits 128 + SIGBREAK.
    stop, code = (signal.SIGBREAK, 149) if sys.platform == "win32" else (signal.SIGINT, 130)
    stopped = time.monotonic()
    first, second = _stops_until_given_up(server, lambda: _stop_group(run, stop))
    ended = run.end(timeout=10)
    given_up = (first + second,) if sys.platform == "win32" else (first, second)
    assert (given_up, ended, time.monotonic() - stopped < 10) == ((2,) if sys.platform == "win32" else (0, 2), code, True)


@pytest.mark.skipif(sys.platform == "win32", reason="a Windows console stops its whole group, never the pool alone")
def test_a_second_stop_sent_to_the_pool_alone_ends_devices_that_still_connect(tmp_path, silent_devices):
    """A supervisor that signals only the pool's pid: each connecting device holds the first stop, the second ends it."""
    config, server = silent_devices
    folder = _project(tmp_path, config, [("Store Is Open", "Pause")])
    run = _Run(folder, "--on", "PH1", "PH2", "--output", "plain")
    assert all(server.asked.acquire(timeout=60) for _ in range(2)), "the devices never began to connect"
    given_up = _stops_until_given_up(server, lambda: run.send_signal(signal.SIGINT))
    assert (given_up, run.end(timeout=10)) == ((0, 2), 130)


class _Gate(BaseHTTPRequestHandler):
    """The store at /held, answered once the test opens the gate; ``came`` counts the requests for it."""

    def do_GET(self):
        if self.path != "/held":
            self.send_error(404)
            return
        self.server.came.release()
        self.server.open.wait(60)
        # A device killed while it waited is gone, and its browser with it.
        with contextlib.suppress(OSError):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(STORE_PAGE.read_bytes())

    def log_message(self, *args):
        pass


@pytest.fixture
def gate():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Gate)
    server.came, server.open = threading.Semaphore(0), threading.Event()
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield server
    server.open.set()
    server.shutdown()
    server.server_close()


def test_a_device_whose_process_dies_in_a_test_case_hands_it_to_another_device(tmp_path, chrome, gate):
    """Each device opens a page that the test holds until one device is killed, so the kill lands inside a test case."""
    modules = SHOP_MODULES + f"Held,Launch App,http://127.0.0.1:{gate.server_port}/held\n"
    folder = _project(tmp_path, _devices("PH1", "PH2"), [(f"Slow {n}", "Held") for n in range(1, 4)], modules)
    run = _Run(folder, "--on", "PH1", "PH2", "--split", "--output", "plain")
    assert all(gate.came.acquire(timeout=60) for _ in range(2)), "the devices never opened the page"
    _kill(_pool_and_devices(run)[1][0])
    gate.open.set()
    ended = run.end()
    cases = [case for suite in _suites(folder).values() for case in suite]
    assert (ended, sorted(name for name, status, _ in cases if status == "PASS"),
            sum(1 for _, _, moved in cases if moved), any("its process ended" in line for line in run.seen)) == (
        0, ["Slow 1", "Slow 2", "Slow 3"], 1, True)


SEAT_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Seats</title></head><body>
<h1>Seat A1</h1><button onclick="book()">Book A1</button><p id="status">Free</p>
<script>
async function book() {
  const answer = await fetch("/book", {method: "POST", body: new URLSearchParams(location.search).get("who")});
  document.getElementById("status").textContent = await answer.text();
}
</script></body></html>"""


class _Seats(BaseHTTPRequestHandler):
    """One seat."""

    def do_GET(self):
        self._answer(SEAT_PAGE, "text/html")

    def do_POST(self):
        who = self.rfile.read(int(self.headers["Content-Length"])).decode()
        server = self.server
        with server.guard:
            free = server.booked is None
            if free:
                server.booked = who
        self._answer("Booked" if free else "Taken", "text/plain")

    def _answer(self, body, kind):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


def _meeting_project(folder, url, steps_before, values, check="${result},Booked: exactly 1,60", wait="book seat A1,60"):
    """Two devices that book one seat; each runs ``steps_before`` with its own ``values`` before they meet."""
    config = SOURCES + "devices:\n" + "".join(
        f"  {device}:\n{CHROME}    values: {{{', '.join(f'{k}: {v!r}' for k, v in own.items())}}}\n" for device, own in values.items())
    modules = (
        "module_name,module_step,param_1,param_2,param_3\n"
        f"Open Seat,Launch App,{url}?who=x\n" + "".join(f"Before,{step}\n" for step in steps_before) +
        f"Book,Wait For Devices,{wait}\nBook,Press Element,Book A1\nBook,Sleep,2\n"
        "Book,Get Text,#status,store_as=result\n"
        f"Book,Check Across Devices,{check}\n"
    )
    cases = [("Book Seat", "Open Seat"), *([("Book Seat", "Before")] if steps_before else []), ("Book Seat", "Book")]
    return _project(folder, config, cases, modules)


def _failures(folder):
    root = ET.parse(folder / "execution_output" / "junit_output.xml").getroot()  # nosec B314
    return {suite.get("device"): [failure.get("message") for failure in suite.iter("failure")] for suite in root.iter("testsuite")}


@pytest.fixture
def locked_seats():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Seats)
    server.booked, server.guard = None, threading.Lock()
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()


def test_a_device_that_fails_before_a_meeting_does_not_keep_the_others_waiting(tmp_path, cli, chrome, locked_seats):
    folder = _meeting_project(tmp_path, locked_seats, ["Assert Presence,${sign},1"],
                              {"PH1": {"sign": "Seat A1"}, "PH2": {"sign": "No such text"}})
    started = time.monotonic()
    cli("execute", str(folder), "--on", "PH1", "PH2", "--output", "plain")
    took = time.monotonic() - started
    assert (_failures(folder), took < 45) == ({"PH1": [], "PH2": ["sign is not on the screen. Looked for 'No such text'."]}, True)


def test_a_device_that_reaches_a_meeting_too_late_fails_the_one_that_waited_and_goes_on_alone(tmp_path, cli, chrome, locked_seats):
    folder = _meeting_project(tmp_path, locked_seats, ["Sleep,${pause}"], {"PH1": {"pause": "0"}, "PH2": {"pause": "8"}},
                              wait="book seat A1,3")
    cli("execute", str(folder), "--on", "PH1", "PH2", "--output", "plain")
    assert _failures(folder) == {"PH1": ["The other devices did not reach 'book seat A1' within 3 s."], "PH2": []}


SHARED_TICKET = "'T1: exactly 1' does not hold: T1 on PH1, PH2."


@pytest.mark.parametrize(("step", "tickets", "code", "status", "failures"), [
    pytest.param("${ticket},${ticket}: exactly 1,60", {"PH1": "T1", "PH2": "T2"}, 0, "PASS", [], id="distinct-positional"),
    pytest.param("${ticket},timeout=60,rule=${ticket}: exactly 1", {"PH1": "T1", "PH2": "T2"}, 0, "PASS", [], id="distinct-named"),
    pytest.param("timeout=60,${ticket},${ticket}: exactly 1", {"PH1": "T1", "PH2": "T2"}, 0, "PASS", [], id="distinct-named first"),
    pytest.param("${ticket},${ticket}: exactly 1,60", {"PH1": "T1", "PH2": "T1"}, 1, "FAIL", [SHARED_TICKET], id="shared-positional"),
    # $${ticket} is the literal ${ticket} in the rule, as it is in the value.
    pytest.param("$${ticket}-${ticket},$${ticket}-${ticket}: exactly 1,60", {"PH1": "T1", "PH2": "T1"}, 1, "FAIL",
                 ["'${ticket}-T1: exactly 1' does not hold: ${ticket}-T1 on PH1, PH2."], id="shared-escaped name"),
])
def test_a_rule_that_names_each_devices_own_value_meets_once_and_checks_it_on_each(tmp_path, cli, chrome, step, tickets, code, status, failures):
    config = SOURCES + "devices:\n" + "".join(f"  {device}:\n{CHROME}    values: {{ticket: {ticket}}}\n" for device, ticket in tickets.items())
    modules = f"module_name,module_step,param_1,param_2,param_3\nTake,Check Across Devices,{step}\n"
    folder = _project(tmp_path, config, [("Own Ticket", "Take")], modules)
    started = time.monotonic()
    result = cli("execute", str(folder), "--on", "PH1", "PH2", "--output", "plain")
    took = time.monotonic() - started
    assert (result.returncode, _suites(folder), _failures(folder), took < 45) == (
        code, {device: [("Own Ticket", status, None)] for device in tickets}, {device: failures for device in tickets}, True)


NOT_READY = "Suite setup failed: ready is not on the screen. Looked for 'Not here'"


class _Doorman(BaseHTTPRequestHandler):
    """The store at /store, and at /held once both devices have opened it: a device that opens /held keeps its test
    case until the other device has taken one too, so it cannot run the whole suite before the other asks. Past the
    server's deadline /held answers at once, so a device that never comes fails the test instead of holding it."""

    def do_GET(self):
        server = self.server
        if self.path not in ("/store", "/held"):
            self.send_error(404)
            return
        with server.changed:
            if self.path == "/store":
                server.stores += 1
                server.changed.notify_all()
            else:
                server.changed.wait_for(lambda: server.stores >= 2, timeout=max(0.0, server.deadline - time.monotonic()))
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(server.page)

    def log_message(self, *args):
        pass


@pytest.fixture
def doorman():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Doorman)
    server.stores, server.changed, server.deadline = 0, threading.Condition(), time.monotonic() + 60
    server.page = STORE_PAGE.read_bytes()
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(("ph1_ready", "ran", "left"), [
    ("Optics Store", ["Case 1", "Case 2", "Case 3", "Case 4"], set()),
    ("Not here", [], {("E0201", f"No device was left to run it: PH1: {NOT_READY}; PH2: {NOT_READY}.")}),
])
def test_a_device_whose_suite_setup_fails_hands_its_test_case_back_when_they_split_the_suite(tmp_path, cli, chrome, doorman, ph1_ready, ran, left):
    modules = SHOP_MODULES + f"Ready,Assert Presence,${{ready}},2\nStore,Launch App,{doorman}/store\nHeld,Launch App,{doorman}/held\n"
    config = SOURCES + "devices:\n" + "".join(
        f"  {device}:\n{CHROME}    values: {{ready: '{ready}'}}\n" for device, ready in (("PH1", ph1_ready), ("PH2", "Not here")))
    cases = [("Suite Setup", "Store"), ("Suite Setup", "Ready"), *((f"Case {n}", "Held") for n in range(1, 5)),
             ("Suite Teardown", "Leave")]
    folder = _project(tmp_path, config, cases, modules)
    result = cli("execute", str(folder), "--on", "PH1", "PH2", "--split", "--output", "plain")
    suites = _suites(folder)
    passed = sorted(name for name, status, _ in suites["PH1"] if name.startswith("Case") and status == "PASS")
    ph2 = [(name, status) for name, status, _ in suites["PH2"]]
    root = ET.parse(folder / "execution_output" / "junit_output.xml").getroot()  # nosec B314
    nobody = {(error.get("code"), error.get("message")) for suite in root.iter("testsuite") if not suite.get("device")
              for error in suite.iter("error")}
    # A failed suite setup skips every case but the suite teardown, on a device of a pool as on any run; the cases
    # that no device could take carry the failed suite setups, not a lost device.
    assert (result.returncode, passed, ph2, nobody) == (1, ran, [("Suite Setup", "FAIL"), ("Suite Teardown", "PASS")], left)


def test_each_device_keeps_its_own_event_log_and_log_file_where_config_yaml_names_one(tmp_path, cli, chrome):
    logs = "json_log: true\njson_path: ./logs/events.json\nfile_log: true\nlog_path: ./logs/run.log\n"
    folder = _project(tmp_path, logs + _devices("PH1", "PH2"), [("Store Is Open", "Pause")])
    (folder / "logs").mkdir()
    result = cli("execute", str(folder), "--on", "PH1", "PH2", "--output", "none")
    devices = {
        device: {(event.get("extra") or {}).get("device") for event in json.loads((folder / "logs" / device / "events.json").read_text())}
        for device in ("PH1", "PH2")
    }
    files = sorted(path.relative_to(folder / "logs").as_posix() for path in (folder / "logs").glob("*/*"))
    assert (result.returncode, devices, files) == (
        0,
        {"PH1": {"PH1", None}, "PH2": {"PH2", None}},
        ["PH1/events.json", "PH1/run.log", "PH2/events.json", "PH2/run.log"],
    )


@pytest.mark.parametrize("named", [False, True], ids=["module step", "module named by a param"])
def test_repeat_refuses_cross_device_meeting_keywords_with_on(tmp_path, cli, chrome, locked_seats, named):
    folder = _meeting_project(tmp_path, locked_seats, [], {"PH1": {}, "PH2": {}})
    if named:
        with open(folder / "modules.csv", "a", encoding="utf-8") as modules:
            modules.write("Go,Execute Module,module_name=Book\n")
        _project(folder, (folder / "config.yaml").read_text(), [("Book Seat", "Open Seat"), ("Book Seat", "Go")],
                 (folder / "modules.csv").read_text())
    result = cli("execute", str(folder), "--on", "PH1", "PH2", "--repeat", "2", "--output", "plain")
    assert result.returncode == 1
    assert "--repeat splits attempts across devices" in (result.stdout + result.stderr)


@pytest.fixture
def hub():
    """A WebDriver hub that records each request it gets and answers none of them."""
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def _record(self):
            requests.append(f"{self.command} {self.path}")
            self.send_response(500)
            self.end_headers()

        do_GET = do_POST = do_DELETE = _record

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", requests
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(("provider", "driver", "code"), [
    ("browserstack", "selenium", "E0104"),
    ("nosuchcloud", "appium", "E0503"),
    ("browserstack", "appium", None),
])
def test_dry_run_on_fails_an_entry_whose_lease_execute_refuses_and_leases_nothing(tmp_path, cli, hub, provider, driver, code):
    """optics execute --on builds each entry's lease provider before it opens anything, and so does dry_run --on: an
    entry its provider cannot serve fails the check, and none of them calls the hub."""
    url, requests = hub
    capabilities = "{browserName: chrome}" if driver == "selenium" else "{platformName: Android, appPackage: in.app}"
    folder = _project(tmp_path, f"devices:\n  cloud:\n    lease: {{provider: {provider}}}\n    driver_sources:\n"
                      f"      - {driver}: {{enabled: true, url: '{url}', capabilities: {capabilities}}}\n",
                      [("Pause", "Pause")], modules="module_name,module_step,param_1\nPause,Sleep,0\n")
    result = cli("dry_run", str(folder), "--on", "cloud", "--output", "plain")
    if code:
        assert result.returncode == 1
        assert f"Cannot start: {code}" in result.stderr
        assert "cloud: " in result.stderr
    else:
        assert result.returncode == 0, result.stderr
    assert requests == []
