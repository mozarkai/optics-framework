from optics_framework.common.strategies import merge_screen_elements


def _entry(text, x1, y1, x2, y2, **extra):
    return {"text": text, "bounds": {"x1": x1, "y1": y1, "x2": x2, "y2": y2}, **extra}


def test_web_entries_replace_the_native_nodes_that_mirror_them():
    heading = _entry("Optics Shop", 24, 86, 378, 124)
    native = [
        _entry("Sign in", 24, 700, 378, 752),  # same box as the web button
        _entry("Optics Shop", 24, 86, 213, 124),  # XCUITest sizes the text to its words
        _entry("Optics", 24, 86, 120, 124),  # different text inside the heading stays
        _entry("", 0, 0, 402, 874, act=["scroll"]),  # the native container to scroll stays
    ]
    web = [heading, _entry("Sign in", 24, 700, 378, 752)]

    merged = merge_screen_elements(native, web)

    assert [entry["text"] for entry in merged] == ["Optics", "", "Optics Shop", "Sign in"]

def test_offscreen_web_entries_do_not_remove_visible_native_entries():
    native_button = _entry("Sign in", 24, 700, 378, 752)
    offscreen_web_button = _entry(
        "Sign in", 24, 700, 378, 752, offscreen=True
    )

    merged = merge_screen_elements([native_button], [offscreen_web_button])

    assert merged == [native_button, offscreen_web_button]


def test_entries_without_bounds_are_preserved_during_merge():
    native_entry = {"text": "Loading"}
    web_button = _entry("Sign in", 24, 700, 378, 752)
    matching_native_button = _entry("Sign in", 24, 700, 378, 752)

    merged = merge_screen_elements(
        [native_entry, matching_native_button],
        [web_button],
    )

    assert merged == [native_entry, web_button]
