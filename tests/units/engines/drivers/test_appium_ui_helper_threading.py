import threading

from optics_framework.engines.drivers.appium_UI_helper import UIHelper

_SCREEN_A = (
    '<hierarchy rotation="0">'
    '<android.widget.TextView text="Login" bounds="[10,10][100,50]"/>'
    "</hierarchy>"
)
_SCREEN_B = (
    '<hierarchy rotation="0">'
    '<android.widget.TextView text="Settings" bounds="[20,20][200,80]"/>'
    "</hierarchy>"
)


class _PerThreadDriver:
    def __init__(self, screens: dict[int, str]):
        self._screens = screens

    def page_source(self) -> str:
        return self._screens[threading.get_ident()]


def test_uihelper_lookups_keep_their_own_threads_tree_when_another_thread_reads():
    screens: dict[int, str] = {}
    helper = UIHelper(_PerThreadDriver(screens))
    barrier = threading.Barrier(2)
    results: dict[str, tuple[bool, bool, str | None, bool]] = {}
    errors: list[BaseException] = []

    def worker(name: str, screen: str, label: str, other_label: str) -> None:
        try:
            screens[threading.get_ident()] = screen
            helper.get_page_source()
            barrier.wait(timeout=5)
            own_exact = helper.find_exact(f'//android.widget.TextView[@text="{label}"]')
            other_exact = helper.find_exact(f'//android.widget.TextView[@text="{other_label}"]')
            own_tree_nodes = helper.tree.xpath(f'//android.widget.TextView[@text="{label}"]')
            other_tree_nodes = helper.tree.xpath(f'//android.widget.TextView[@text="{other_label}"]')
            results[name] = (
                bool(own_exact),
                bool(other_exact),
                own_tree_nodes[0].get("text") if own_tree_nodes else None,
                not other_tree_nodes,
            )
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("first", _SCREEN_A, "Login", "Settings"))
    t2 = threading.Thread(target=worker, args=("second", _SCREEN_B, "Settings", "Login"))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert not errors
    assert results["first"] == (True, False, "Login", True)
    assert results["second"] == (True, False, "Settings", True)


def test_uihelper_new_thread_falls_back_to_latest_parsed_tree():
    screens: dict[int, str] = {}
    helper = UIHelper(_PerThreadDriver(screens))
    screens[threading.get_ident()] = _SCREEN_A
    helper.get_page_source()

    seen: list[tuple[bool, bool]] = []

    def reader() -> None:
        seen.append((
            bool(helper.find_exact('//android.widget.TextView[@text="Login"]')),
            bool(helper.tree.xpath('//android.widget.TextView[@text="Login"]')),
        ))

    t = threading.Thread(target=reader)
    t.start()
    t.join(timeout=5)
    assert seen == [(True, True)]


def test_get_distinct_page_source_tracks_prev_hash_per_thread():
    screens: dict[int, str] = {}
    helper = UIHelper(_PerThreadDriver(screens))
    main_tid = threading.get_ident()

    screens[main_tid] = _SCREEN_A
    first_source, _ = helper.get_distinct_page_source()
    assert first_source == _SCREEN_A
    assert helper.get_distinct_page_source()[0] is None

    other_seen: list[str | None] = []
    other_errors: list[BaseException] = []

    def other_thread() -> None:
        try:
            screens[threading.get_ident()] = _SCREEN_B
            source, _ = helper.get_distinct_page_source()
            other_seen.append(source)
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            other_errors.append(exc)

    t = threading.Thread(target=other_thread)
    t.start()
    t.join(timeout=5)

    assert not other_errors
    assert other_seen == [_SCREEN_B]

    screens[main_tid] = _SCREEN_B
    updated_source, _ = helper.get_distinct_page_source()
    assert updated_source == _SCREEN_B
    assert helper.find_exact('//android.widget.TextView[@text="Settings"]')
    assert not helper.find_exact('//android.widget.TextView[@text="Login"]')


def test_concurrent_reads_publish_matching_latest_tree_and_root(monkeypatch):
    screens: dict[int, str] = {}
    helper = UIHelper(_PerThreadDriver(screens))
    orig_parsed = helper._parsed
    a_got_tree = threading.Event()
    b_done = threading.Event()
    first_tid: list[int] = []
    errors: list[BaseException] = []

    class _PausedTreeProxy:
        def __init__(self, real_tree):
            self._real_tree = real_tree

        def getroot(self):
            a_got_tree.set()
            b_done.wait(timeout=5)
            return self._real_tree.getroot()

        def __getattr__(self, name):
            return getattr(self._real_tree, name)

    def staggered_parsed(page_source: str):
        tree, masked = orig_parsed(page_source)
        if first_tid and threading.get_ident() == first_tid[0]:
            return _PausedTreeProxy(tree), masked
        return tree, masked

    monkeypatch.setattr(helper, "_parsed", staggered_parsed)

    def read_a() -> None:
        try:
            tid = threading.get_ident()
            first_tid.append(tid)
            screens[tid] = _SCREEN_A
            helper.get_page_source()
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    def read_b() -> None:
        try:
            a_got_tree.wait(timeout=5)
            screens[threading.get_ident()] = _SCREEN_B
            helper.get_distinct_page_source()
            b_done.set()
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    t1 = threading.Thread(target=read_a)
    t2 = threading.Thread(target=read_b)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not errors

    fallback_pair: list[tuple[bool, bool]] = []

    def fresh_reader() -> None:
        fallback_pair.append((
            helper.tree.getroot() is helper.root,
            bool(helper.find_exact('//android.widget.TextView[@text="Login"]'))
            == bool(helper.tree.xpath('//android.widget.TextView[@text="Login"]')),
        ))

    t3 = threading.Thread(target=fresh_reader)
    t3.start()
    t3.join(timeout=5)
    assert fallback_pair == [(True, True)]
