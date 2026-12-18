from optics_framework.engines.drivers.appium_UI_helper import UIHelper


def _helper(page_source: str) -> UIHelper:
    helper = UIHelper.__new__(UIHelper)
    helper.driver = None
    helper.tree = None
    helper.root = None
    helper.prev_hash = None
    helper.get_page_source = lambda: (page_source, "ts")
    return helper


def _compact(page_source: str) -> list[dict]:
    return _helper(page_source).get_interactive_elements(None, compact=True)


MAC_NOTE_LIST = (
    '<application name="Notes">'
    '<window name="Notes" x="0" y="0" width="800" height="800" enabled="true" visible="true">'
    '<table_cell name="" label="Perform press or select Return to open note." id="ICMNoteListCell" '
    'x="100" y="100" width="300" height="60" enabled="true" visible="true" clickable="true">'
    '<static_text name="Groceries" value="Groceries" x="110" y="105" width="200" height="20" enabled="true" visible="true"/>'
    '<static_text name="10:12 AM" value="10:12 AM" x="110" y="130" width="60" height="20" enabled="true" visible="true"/>'
    "</table_cell></window></application>"
)


def test_a_desktop_row_without_a_name_shows_its_texts_before_its_description():
    texts = {entry["text"] for entry in _compact(MAC_NOTE_LIST)}
    assert "Groceries 10:12 AM" in texts


MAC_PLAYER = (
    '<application name="Spotify">'
    '<window name="Spotify" x="0" y="0" width="800" height="800" enabled="true" visible="true">'
    '<web_area name="Kesariya" x="0" y="0" width="800" height="800" enabled="true" visible="true">'
    '<group name="" label="Player controls" x="0" y="700" width="800" height="100" enabled="true" visible="true">'
    '<button name="" label="Pause" x="380" y="720" width="40" height="40" enabled="true" visible="true" clickable="true"/>'
    "</group>"
    '<group name="" label="Good afternoon" x="0" y="300" width="800" height="300" enabled="true" visible="true">'
    '<group name="" label="Perform press to play" x="0" y="300" width="400" height="60" enabled="true" visible="true" '
    'clickable="true">'
    '<button name="" label="Pause" x="300" y="310" width="40" height="40" enabled="true" visible="true" clickable="true"/>'
    "</group></group>"
    '<button name="" label="Pause" x="100" y="100" width="40" height="40" enabled="true" visible="true" clickable="true"/>'
    "</web_area></window></application>"
)


def test_a_desktop_row_names_the_nearest_named_group_around_it():
    areas = sorted(entry["extra"].get("area", "") for entry in _compact(MAC_PLAYER) if entry["text"] == "Pause")
    assert areas == ["", "Good afternoon", "Player controls"]


def test_android_edittext_with_only_hint_uses_hint_as_compact_label():
    screen = (
        '<hierarchy rotation="0">'
        '<android.widget.EditText class="android.widget.EditText" text="" content-desc="" '
        'hint="Email address" clickable="true" editable="true" enabled="true" bounds="[10,220][900,300]"/>'
        "</hierarchy>"
    )
    entries = _compact(screen)
    assert any(entry["text"] == "Email address" and "input" in entry["act"] for entry in entries)
