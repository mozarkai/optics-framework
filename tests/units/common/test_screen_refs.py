import pytest

from optics_framework.common.agent_core import Action, Fail, Recorder, prepare
from optics_framework.common.screen_snapshot import RefTable
from tests.units.fakes import Phone, phone_keywords


def _native(label: str, cls: str, act: list[str], rid: str = "", y: int = 0) -> dict:
    extra = {"class": cls, "resource-id": rid} if rid else {"class": cls}
    entry = {"text": label, "bounds": [0, y, 100, y + 20], "act": act, "extra": extra}
    return entry | {"loc": f'//{cls}[@id="{rid}"]'} if rid and ":" not in rid else entry


def _read(*texts: str, shift: int = 0) -> list[dict]:
    return [
        {"text": text, "bounds": {"x1": shift, "y1": 40 * i + shift, "x2": 100 + shift, "y2": 40 * i + 30 + shift},
         "act": ["tap"], "extra": {"class": "Text"}, "ocr": True, "ocr_index": texts[:i].count(text)}
        for i, text in enumerate(texts)
    ]


def _calculator(display: str) -> list[dict]:
    return [_native(display, "static_text", []), _native("7", "button", ["tap"], rid="Seven", y=20),
            _native("", "button", ["tap"], rid="Equals", y=40)]


def _note(text: str, rid: str = "") -> list[dict]:
    return [_native("File menu", "menu_item", ["tap"]), _native(text, "text_area", ["tap", "input"], rid=rid, y=20)]


def _web(label: str, cls: str, y: int, loc: str = "", act: tuple[str, ...] = ()) -> dict:
    return {"label": label, "cls": cls, "bounds": [0, y, 100, y + 20], "act": list(act)} | ({"loc": loc} if loc else {})


def _form(*messages: str) -> list[dict]:
    shown = [_web(message, "p", 20 * (i + 1)) for i, message in enumerate(messages)]
    y = 20 * (len(messages) + 1)
    return [_web("Sign up", "h1", 0), *shown, _web("Email", "input", y, "css=#email", ("tap", "input")),
            _web("Send", "button", y + 20, "css=#send", ("tap",))]


def _profile(heading: str, button: str) -> list[dict]:
    return [_web(heading, "h1", 0), _web(button, "button", 20, "css=#follow", ("tap",))]


def _shop(*sections: str) -> list[dict]:
    return [row for i, section in enumerate(sections)
            for row in (_web(section, "h2", 40 * i), _web("Buy", "button", 40 * i + 20, "css=#buy", ("tap",)))]


def _editor(title: str) -> list[dict]:
    return [_native(title, "window", ["tap"]), _native("File menu", "menu_item", ["tap"], y=20),
            _native("Edit menu", "menu_item", ["tap"], y=40)]


@pytest.mark.parametrize(("before", "after"), [
    (_calculator("0"), _calculator("17×23")),
    (_note(""), _note("Hello optics")),
    (_note("", rid="First Text View"), _note("Hello optics", rid="First Text View")),
    (_editor("Untitled 1 - Mousepad"), _editor("*Untitled 1 - Mousepad")),
    (_form(), _form("Email is required")),
    (_profile("Profile", "Follow"), _profile("Profile · 1 new", "Following")),
], ids=["own_id_under_a_changing_display", "field_gets_text", "field_with_id_gets_text", "window_title_changes",
        "web_message_shows_above_a_field", "web_toggle_relabels"])
def test_controls_keep_their_refs_when_text_on_the_screen_changes(before, after):
    refs = RefTable()
    first = [row.ref for row in refs.snapshot(before).rows]

    assert [row.ref for row in refs.snapshot(after).rows][1 - len(first):] == first[1:]


def test_a_web_locator_shown_twice_gives_a_removed_copy_s_ref_to_no_other_control():
    refs = RefTable()
    removed = refs.snapshot(_shop("Shoes", "Hats")).rows[1].ref

    assert removed not in [row.ref for row in refs.snapshot(_shop("Hats")).rows]


def test_ocr_rows_keep_refs_and_text_when_a_camera_frame_moves_and_reads_punctuation_differently():
    refs = RefTable()
    first = refs.snapshot(_read("8.57", "Picture in Picture", "AirDrop and more:"))

    moved = refs.snapshot(_read("8:57", "picture in Picture", "AirDrop and more.", shift=3))

    assert [(r.ref, r.label) for r in moved.rows] == [(r.ref, r.label) for r in first.rows]


def test_typing_targets_a_camera_read_label_but_not_a_known_label():
    def enter_text(element, text):
        return None

    refs = RefTable()
    search = refs.snapshot(_read("Search", "Wi-Fi")).rows[0]
    calls = prepare(Action("type", target=search.ref, text="wallpaper"), refs, {"enter_text": enter_text}).calls
    assert [(c.keyword, c.params["text"]) for c in calls] == [("enter_text", "wallpaper")]

    label = refs.snapshot([_native("Search", "static_text", [])]).rows[0]
    action = Action("type", target=label.ref, text="wallpaper")
    with pytest.raises(Fail, match="not a text field"):
        prepare(action, refs, {"enter_text": enter_text})


def test_a_recording_of_camera_taps_names_glyphs_and_flags_text_that_holds_a_number():
    def press_element(element, repeat="1", offset_x="0", offset_y="0", index="0"):
        return None

    keywords = {"press_element": press_element}
    refs = RefTable()
    recorder = Recorder(keywords)
    for n, row in enumerate(refs.snapshot(_read("<", "=", "See all 10539 properties", "3 BHK")).rows):
        recorder.add(n, prepare(Action("tap", target=row.ref), refs, keywords))

    _, elements = recorder.csv()
    assert [line.split(",")[0] for line in elements.splitlines()[1:]] == [
        "back_text", "menu_text", "see_all_properties_text", "bhk_text"]
    assert [note.split()[0] for note in recorder.notes] == ["see_all_properties_text", "bhk_text"]



DRAGS = [
    pytest.param(lambda element, drop: Action("keyword", keyword="drag_element", params={"element": element, "target": drop}),
                 id="both refs by name"),
    pytest.param(lambda element, drop: Action("keyword", keyword="drag_element", target=element, params=[drop]),
                 id="the element as the target and the drop by position"),
]


@pytest.mark.parametrize("asked", DRAGS)
def test_a_drag_from_one_ref_onto_another_acts_on_both_rows_and_records_both_as_elements(tmp_path, asked):
    keywords = {"drag_element": phone_keywords(Phone([]), tmp_path).keyword_map["drag_element"]}
    refs = RefTable()
    groceries, done = refs.snapshot([_native("Groceries", "list_item", ["tap"], rid="groceries"),
                                     _native("Done", "list_item", ["tap"], rid="done", y=40)]).rows
    recorder = Recorder(keywords)
    dragged = prepare(asked(groceries.ref, done.ref), refs, keywords)
    recorder.add(1, dragged)

    assert [call.params["target"][0] for call in dragged.calls] == ['//list_item[@id="done"]']
    assert recorder.csv()[0].splitlines()[1] == "recorded,Drag Element,${groceries_list_item},${done_list_item}"


def test_a_drag_onto_a_row_only_ocr_reads_is_refused_so_it_never_lands_on_another_row_with_that_text(tmp_path):
    keywords = {"drag_element": phone_keywords(Phone([]), tmp_path).keyword_map["drag_element"]}
    refs = RefTable()
    rows = refs.snapshot([_native("Groceries", "list_item", ["tap"], rid="groceries", y=200), *_read("Done", "Done")]).rows
    groceries, second_done = next(r for r in rows if r.label == "Groceries"), [r for r in rows if r.label == "Done"][1]
    action = Action("keyword", keyword="drag_element", params={"element": groceries.ref, "target": second_done.ref})
    with pytest.raises(Fail) as refused:
        prepare(action, refs, keywords)
    assert (refused.value.kind, str(refused.value).split()[0]) == ("no_locator", second_done.ref)


@pytest.mark.parametrize("given", [
    pytest.param(lambda target: {"target": target}, id="by name"), pytest.param(lambda target: [target], id="by position"),
])
def test_run_loop_takes_its_target_as_a_module_name_not_as_an_element(tmp_path, given):
    keywords = {"run_loop": phone_keywords(Phone([]), tmp_path).keyword_map["run_loop"]}
    refs = RefTable()
    row, = refs.snapshot([_native("Groceries", "list_item", ["tap"], rid="groceries")]).rows
    looped = prepare(Action("keyword", keyword="run_loop", params=given(row.ref)), refs, keywords)
    assert [call.params["target"] for call in looped.calls] == [row.ref]
    secret = Action("keyword", keyword="run_loop", params=given("${checkout}"))
    with pytest.raises(Fail, match="cannot take a"):
        prepare(secret, refs, keywords)
