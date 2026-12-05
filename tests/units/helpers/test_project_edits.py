"""optics serve's project edit: steps, elements and test case steps added to a project's own CSV and YAML text.

The files a reply returns are written to a folder and run through the runner's own reader, as ``optics execute``
reads them, so each row checks what a saved suite would do, not what the edit function says about itself.
"""
import difflib

import pytest
from fastapi.testclient import TestClient

from optics_framework.api.keywords import keyword_shapes
from optics_framework.common import expose_api
from optics_framework.common.runner.step_params import split_params_by_signature
from optics_framework.helper.execute import find_files, load_elements, load_modules, load_test_cases

pytestmark = pytest.mark.black_box

client = TestClient(expose_api.app)


def edits(files, changes):
    return client.post("/v1/project/edits", json={"files": files, "changes": changes})


def saved(tmp_path, files, reply):
    """The project folder after the reply's files are written over the old ones, as the runner reads it."""
    for name, text in {**files, **reply.json()["files"]}.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    test_case_files, module_files, element_files, *_ = find_files(str(tmp_path))
    return (
        load_test_cases(sorted(test_case_files)),
        load_modules(sorted(module_files)).modules,
        load_elements(sorted(element_files)).elements,
    )


def only_added(old: str, new: str) -> list[str]:
    """The lines ``new`` adds to ``old``; fails if any line of ``old`` changed, moved or went."""
    matcher = difflib.SequenceMatcher(a=old.splitlines(keepends=True), b=new.splitlines(keepends=True), autojunk=False)
    assert {tag for tag, *_ in matcher.get_opcodes()} <= {"equal", "insert"}, list(difflib.unified_diff(
        old.splitlines(keepends=True), new.splitlines(keepends=True)))
    return [line for tag, _, _, j1, j2 in matcher.get_opcodes() if tag == "insert" for line in new.splitlines(keepends=True)[j1:j2]]


def assert_refused(reply, *names):
    assert reply.status_code == 400, reply.text
    detail = reply.json()["detail"]
    assert detail["code"] == "E0501"
    for name in names:
        assert name in detail["message"], detail["message"]


CSV_PROJECT = {
    # BOM, CRLF and every data cell quoted; Login's rows are not next to each other.
    "modules/modules.csv": (
        '\ufeffmodule_name,module_step,param_1,param_2\r\n'
        '"Login","Launch App","",""\r\n'
        '"Search","Press Element","${search}",""\r\n'
        '"Login","Press Element","${user}",""\r\n'
    ),
    # No BOM, LF, cells quoted only where needed, and no line break after the last row.
    "test_data/elements.csv": "Element_Name,Element_ID\nuser,//input[@id='user']\nsearch,css=#q",
    "test_cases/test_cases.csv": "test_case,test_step\nSmoke,Login\nCheckout,Search\n",
}


def test_csv_files_keep_their_bom_line_endings_and_quoting(tmp_path):
    reply = edits(CSV_PROJECT, [
        {"add": "element", "name": "login_button", "locators": ["css=#login", "xpath=//button[text()='Log in']"]},
        {"add": "steps", "module": "Login", "steps": [
            {"keyword": "Enter Text", "params": {"element": "${user}", "text": "standard user"}},
            {"keyword": "Press Element", "params": {"element": "${login_button}"}},
        ]},
        {"add": "test_step", "test_case": "Smoke", "module": "Search"},
    ])
    assert reply.status_code == 200, reply.text
    files = reply.json()["files"]

    assert files == {
        "modules/modules.csv": (
            '\ufeffmodule_name,module_step,param_1,param_2\r\n'
            '"Login","Launch App","",""\r\n'
            '"Search","Press Element","${search}",""\r\n'
            '"Login","Press Element","${user}",""\r\n'
            '"Login","Enter Text","${user}","standard user"\r\n'
            '"Login","Press Element","${login_button}",""\r\n'
        ),
        "test_data/elements.csv": (
            "Element_Name,Element_ID\nuser,//input[@id='user']\nsearch,css=#q\n"
            "login_button,css=#login,xpath=//button[text()='Log in']"
        ),
        "test_cases/test_cases.csv": "test_case,test_step\nSmoke,Login\nSmoke,Search\nCheckout,Search\n",
    }
    test_cases, modules, elements = saved(tmp_path, CSV_PROJECT, reply)
    assert test_cases == {"Smoke": ["Login", "Search"], "Checkout": ["Search"]}
    assert modules["Login"] == [
        ("Launch App", []), ("Press Element", ["${user}"]), ("Enter Text", ["${user}", "standard user"]),
        ("Press Element", ["${login_button}"]),
    ]
    assert elements["login_button"] == ["css=#login", "xpath=//button[text()='Log in']"]


YAML_SUITE = """\
# suite for the shop
Test Cases:
  Smoke:
    - Login   # first
Modules:
  Login:
    - Launch App
    - Press Element ${user}
  # search lives below
  Search:
  - Press Element ${search}
Elements:
  user: "//input[@id='user']"
"""


def test_a_yaml_file_with_every_section_keeps_the_sections_it_was_not_asked_to_change(tmp_path):
    """#865: saving one YAML file that holds test cases, modules and elements dropped the sections it shared."""
    files = {"suite.yaml": YAML_SUITE}
    reply = edits(files, [
        {"add": "steps", "module": "Search", "steps": [{"keyword": "Enter Text", "params": {"element": "${search}", "text": "blue mug"}}]},
        {"add": "steps", "module": "Checkout", "steps": [{"keyword": "Press Element", "params": {"element": "${cart}"}}]},
        {"add": "element", "name": "cart", "locators": ["css=#cart"]},
        {"add": "test_step", "test_case": "Smoke", "module": "Checkout"},
    ])
    assert reply.status_code == 200, reply.text
    assert reply.json()["files"]["suite.yaml"] == """\
# suite for the shop
Test Cases:
  Smoke:
    - Login   # first
    - Checkout
Modules:
  Login:
    - Launch App
    - Press Element ${user}
  # search lives below
  Search:
  - Press Element ${search}
  - Enter Text ${search} "blue mug"
  Checkout:
    - Press Element ${cart}
Elements:
  user: "//input[@id='user']"
  cart: css=#cart
"""
    test_cases, modules, elements = saved(tmp_path, files, reply)
    assert test_cases == {"Smoke": ["Login", "Checkout"]}
    assert set(modules) == {"Login", "Search", "Checkout"}
    assert elements == {"user": ["//input[@id='user']"], "cart": ["css=#cart"]}


SPLIT_PROJECT = {
    "elements_a.csv": "Element_Name,Element_ID\nsubmit,css=#submit\n",
    "more/elements_b.yaml": "Elements:\n  submit:\n    - xpath=//button[@type='submit']\n",
    "modules.csv": "module_name,module_step,param_1\nPay,Press Element,${submit}\n",
    "old/modules.yaml": "Modules:\n  Pay:\n    - Press Element ${submit}\n",
}


def test_a_project_split_over_files_reads_as_the_runner_merges_it_and_refuses_what_it_cannot_own(tmp_path):
    """#865: loading kept only the last file's locators of an element, and edits went to a file another one overrode."""
    reply = edits(SPLIT_PROJECT, [])
    assert reply.status_code == 200, reply.text
    project = reply.json()["project"]
    assert project["elements"]["submit"] == ["css=#submit", "xpath=//button[@type='submit']"]
    assert project["defined_in"]["elements"]["submit"] == ["elements_a.csv", "more/elements_b.yaml"]
    assert reply.json()["files"] == {}

    assert_refused(edits(SPLIT_PROJECT, [{"add": "steps", "module": "Pay", "steps": [{"keyword": "Press Element", "params": {"element": "${submit}"}}]}]),
            "modules.csv", "old/modules.yaml")
    assert_refused(edits(SPLIT_PROJECT, [{"add": "element", "name": "submit", "locators": ["css=#pay"]}]), "submit")
    assert_refused(edits(SPLIT_PROJECT, [{"add": "steps", "module": "Refund", "steps": [{"keyword": "Press Element", "params": {"element": "${submit}"}}]}]),
            "modules.csv", "old/modules.yaml")

    placed = edits(SPLIT_PROJECT, [{"add": "steps", "module": "Refund", "file": "old/modules.yaml",
                                    "steps": [{"keyword": "Press Element", "params": {"element": "${submit}"}}]}])
    assert placed.status_code == 200, placed.text
    assert only_added(SPLIT_PROJECT["old/modules.yaml"], placed.json()["files"]["old/modules.yaml"]) == [
        "  Refund:\n", "    - Press Element ${submit}\n"]
    _, modules, elements = saved(tmp_path, SPLIT_PROJECT, placed)
    assert modules["Refund"] == [("Press Element", ["${submit}"])]
    assert elements["submit"] == ["css=#submit", "xpath=//button[@type='submit']"]


TYPED = [
    '"hello"',
    'x="y"',
    "a=b c",
    "${user} said hi",
    "naïve 日本語 ✓",
    "line one\nline two",
    "back\\slash \\n",
    "it's",
    "it's a \"test\"",
    "key: value #note",
    "#tag",
]
MODULE_FILES = {
    "csv": {"modules.csv": "module_name,module_step,param_1,param_2\nType,Launch App\n"},
    "yaml": {"modules.yaml": "Modules:\n  Type:\n    - Launch App\n"},
}


@pytest.mark.parametrize("kind", MODULE_FILES)
@pytest.mark.parametrize("text", TYPED)
def test_typed_text_replays_exactly_as_it_was_typed(tmp_path, kind, text):
    """#865: the YAML writer left quotes the reader strips, so a replay typed other text."""
    files = MODULE_FILES[kind]
    reply = edits(files, [{"add": "steps", "module": "Type", "steps": [
        {"keyword": "Enter Text", "params": {"element": "${user}", "text": text}}]}])
    assert reply.status_code == 200, reply.text
    name = next(iter(files))
    assert len(only_added(files[name], reply.json()["files"][name])) == 1
    _, modules, _ = saved(tmp_path, files, reply)
    keyword, params = modules["Type"][-1]
    positional, named = split_params_by_signature(keyword_shapes()["enter_text"], params)
    assert keyword == "Enter Text"
    assert {**dict(zip(["element", "text"], positional)), **named} == {"element": "${user}", "text": text}


def test_a_param_left_out_keeps_its_default(tmp_path):
    """#865: a skipped field was sent as an empty positional param and replaced the keyword's default."""
    files = MODULE_FILES["csv"]
    reply = edits(files, [{"add": "steps", "module": "Type", "steps": [
        {"keyword": "Press Element", "params": {"element": "${user}", "offset_x": "5"}}]}])
    assert reply.status_code == 200, reply.text
    _, modules, _ = saved(tmp_path, files, reply)
    assert modules["Type"][-1] == ("Press Element", ["${user}", "offset_x=5"])
    positional, named = split_params_by_signature(keyword_shapes()["press_element"], modules["Type"][-1][1])
    assert (positional, named) == (["${user}"], {"offset_x": "5"})


@pytest.mark.parametrize("change, names", [
    ({"add": "steps", "module": "Type", "steps": [{"keyword": "Enter Text", "params": {"element": "${pw}", "text": "@:hunter2"}}]},
     ["@:"]),
    ({"add": "element", "name": "token", "locators": ["@:abc123"]}, ["@:"]),
    ({"add": "steps", "module": "Type", "steps": [{"keyword": "Fly Away", "params": {}}]}, ["Fly Away"]),
    ({"add": "steps", "module": "Type", "steps": [{"keyword": "Press Element", "params": {"elemnt": "${x}"}}]}, ["Press Element has no param elemnt"]),
    ({"add": "steps", "module": "Type", "steps": [{"keyword": "Enter Text", "params": {"element": "${x}", "text": "  padded"}}]},
     ["padded"]),
    ({"add": "steps", "module": "Fresh", "file": "../outside.csv", "steps": [{"keyword": "Launch App"}]}, ["../outside.csv"]),
    ({"add": "steps", "module": "Fresh", "file": "/etc/modules.csv", "steps": [{"keyword": "Launch App"}]}, ["/etc/modules.csv"]),
    ({"add": "steps", "module": "Fresh", "file": "C:modules.csv", "steps": [{"keyword": "Launch App"}]}, ["C:modules.csv"]),
    ({"add": "steps", "module": "Fresh", "file": "modules.txt", "steps": [{"keyword": "Launch App"}]}, ["modules.txt"]),
    ({"add": "steps", "module": "Type", "file": "other.csv", "steps": [{"keyword": "Launch App"}]}, ["modules.csv", "other.csv"]),
    ({"add": "element", "name": "user", "locators": ["css=#u"], "file": "modules.csv"}, ["modules.csv"]),
    # The reader strips a name, so one written with spaces around it would read back as another name.
    ({"add": "steps", "module": "Fresh ", "file": "modules.csv", "steps": [{"keyword": "Launch App"}]}, ["module 'Fresh '"]),
    ({"add": "test_step", "test_case": "Smoke ", "module": "Type", "file": "cases.csv"}, ["test case 'Smoke '"]),
])
def test_a_change_that_cannot_be_saved_as_asked_changes_nothing(change, names):
    """A secret, a keyword or param that does not exist, a value the runner would read back otherwise, and a file
    outside the project are refused with the reason, and no file comes back."""
    reply = edits(MODULE_FILES["csv"], [change])
    assert_refused(reply, *names)


@pytest.mark.parametrize("files, change, names", [
    ({"m.yaml": "Modules:\n  Type: Launch App\n"},
     {"add": "steps", "module": "Type", "steps": [{"keyword": "Launch App"}]}, ["m.yaml", "Type"]),
    ({"m.yaml": "Modules:\n  Type: [Launch App]\n"},
     {"add": "steps", "module": "Type", "steps": [{"keyword": "Launch App"}]}, ["m.yaml", "Type"]),
    ({"m.yaml": "Modules:\n  Type:\n    - Launch App\n  bad: [\n"},
     {"add": "steps", "module": "Type", "steps": [{"keyword": "Launch App"}]}, ["m.yaml"]),
    # The header's last column is not a param column, so a second param has nowhere the reader would find it.
    ({"m.csv": "module_name,module_step,param_1,note\nType,Launch App,,\n"},
     {"add": "steps", "module": "Type", "steps": [{"keyword": "Enter Text", "params": {"element": "${u}", "text": "x"}}]},
     ["Type"]),
])
def test_a_file_that_cannot_take_the_change_in_place_is_left_alone(files, change, names):
    assert_refused(edits(files, [change]), *names)


@pytest.mark.parametrize("files, change, names", [
    ({"../modules.csv": "module_name,module_step,param_1\nType,Launch App\n"},
     {"add": "steps", "module": "Type", "steps": [{"keyword": "Launch App"}]}, ["../modules.csv"]),
    ({**MODULE_FILES["csv"], "elements.csv": "Element_Name,Element_ID\nuser,css=#u\n"},
     {"add": "element", "name": "user", "locators": ["css=#user"]}, ["user", "elements.csv"]),
    # The header's last column is not a locator column, so a second locator has nowhere the reader would find it.
    ({"elements.csv": "Element_Name,Element_ID,comment\nuser,css=#u,\n"},
     {"add": "element", "name": "pay", "locators": ["css=#pay", "text=Pay"]}, ["element 'pay'"]),
    ({**MODULE_FILES["csv"], "elements.csv": "Element_Name,Element_ID\nsecret_shop_password,x\n"},
     {"add": "steps", "module": "Type", "steps": [{"keyword": "Enter Text", "params": {"element": "${pw}"}, "secrets": {"text": "SHOP_PASSWORD"}}]},
     ["secret_shop_password"]),
    # YAML keeps the spaces a quoted value holds, but the runner strips a param before the keyword gets it.
    (MODULE_FILES["yaml"],
     {"add": "steps", "module": "Type", "steps": [{"keyword": "Enter Text", "params": {"element": "${u}", "text": "  padded"}}]},
     ["Enter Text in 'Type' would get"]),
])
def test_what_the_project_already_holds_or_would_read_back_otherwise_is_refused(files, change, names):
    assert_refused(edits(files, [change]), *names)


def test_a_project_with_no_file_of_a_kind_gets_a_new_one_where_asked(tmp_path):
    files = {"modules.csv": "module_name,module_step,param_1\r\nType,Launch App,\r\n"}
    assert_refused(edits(files, [{"add": "element", "name": "user", "locators": ["css=#user"]}]), "elements")
    reply = edits(files, [
        {"add": "element", "name": "user", "locators": ["css=#user"], "file": "test_data/elements.csv"},
        {"add": "test_step", "test_case": "Smoke", "module": "Type", "file": "test_cases/smoke.yaml"},
    ])
    assert reply.status_code == 200, reply.text
    assert reply.json()["files"] == {
        "test_data/elements.csv": "Element_Name,Element_ID\r\nuser,css=#user\r\n",
        "test_cases/smoke.yaml": "Test Cases:\r\n  Smoke:\r\n    - Type\r\n",
    }
    test_cases, _, elements = saved(tmp_path, files, reply)
    assert (test_cases, elements) == ({"Smoke": ["Type"]}, {"user": ["css=#user"]})


def test_a_secret_is_saved_as_a_read_of_its_environment_variable(tmp_path):
    """#865: a secret step saved the typed password. The page sends only the variable's name; the file reads it."""
    files = MODULE_FILES["yaml"]
    reply = edits(files, [{"add": "steps", "module": "Type", "steps": [
        {"keyword": "Enter Text", "params": {"element": "${password_field}"}, "secrets": {"text": "SHOP_PASSWORD"}}]}])
    assert reply.status_code == 200, reply.text
    assert only_added(files["modules.yaml"], reply.json()["files"]["modules.yaml"]) == [
        "    - Read Data ENV:SHOP_PASSWORD store_as=secret_shop_password\n",
        "    - Enter Text ${password_field} ${secret_shop_password}\n",
    ]
    _, modules, _ = saved(tmp_path, files, reply)
    read, typed = modules["Type"][-2:]
    assert split_params_by_signature(keyword_shapes()["read_data"], read[1]) == (["ENV:SHOP_PASSWORD"], {"store_as": "secret_shop_password"})
    assert typed == ("Enter Text", ["${password_field}", "${secret_shop_password}"])

    for secrets in ({"text": "SHOP PASSWORD"}, {"text": "$(id)"}):
        assert_refused(edits(files, [{"add": "steps", "module": "Type", "steps": [
            {"keyword": "Enter Text", "params": {"element": "${password_field}"}, "secrets": secrets}]}]), secrets["text"])


def test_multi_element_batch_into_new_csv_and_same_batch_secret_collision(tmp_path):
    files = {"modules.csv": "module_name,module_step,param_1\r\nType,Launch App,\r\n"}
    reply = edits(files, [
        {"add": "element", "name": "user", "locators": ["css=#user"], "file": "test_data/elements.csv"},
        {"add": "element", "name": "login", "locators": ["css=#login"], "file": "test_data/elements.csv"},
    ])
    assert reply.status_code == 200, reply.text
    _, _, elements = saved(tmp_path, files, reply)
    assert elements == {"user": ["css=#user"], "login": ["css=#login"]}

    # Defining secret_shop_password and saving a secret referencing SHOP_PASSWORD in one batch is refused.
    assert_refused(edits(files, [
        {"add": "element", "name": "secret_shop_password", "locators": ["css=#x"], "file": "test_data/elements.csv"},
        {"add": "steps", "module": "Type", "steps": [
            {"keyword": "Enter Text", "params": {"element": "${x}"}, "secrets": {"text": "SHOP_PASSWORD"}}]},
    ]), "secret_shop_password")


@pytest.mark.parametrize("step, expected", [
    ({"keyword": "Press Element", "params": {}}, "Press Element requires element"),
    ({"keyword": "Enter Text", "params": {"element": "${x}"}}, "Enter Text requires text"),
])
def test_missing_required_keyword_param_is_refused(step, expected):
    assert_refused(edits(MODULE_FILES["csv"], [{"add": "steps", "module": "Type", "steps": [step]}]), expected)


def test_multi_device_test_steps_on_csv_and_yaml(tmp_path):
    csv_files = {
        **MODULE_FILES["csv"],
        "cases.csv": "test_case,test_step,device\nSmoke,Type,PH1\n",
    }
    csv_reply = edits(csv_files, [{"add": "test_step", "test_case": "Smoke", "module": "Type", "device": "PH2"}])
    assert csv_reply.status_code == 200, csv_reply.text
    assert csv_reply.json()["files"]["cases.csv"].endswith("Smoke,Type,PH2\n")
    test_cases, _, _ = saved(tmp_path, csv_files, csv_reply)
    assert [(str(s), s.device) for s in test_cases["Smoke"]] == [("Type", "PH1"), ("Type", "PH2")]

    # A CSV test cases file without a device column refuses a device-tagged step.
    assert_refused(edits(CSV_PROJECT, [{"add": "test_step", "test_case": "Smoke", "module": "Login", "device": "PH1"}]), "device")

    yaml_files = {
        **MODULE_FILES["yaml"],
        "cases.yaml": "Test Cases:\n  Smoke:\n    - Type: PH1\n",
    }
    yaml_reply = edits(yaml_files, [{"add": "test_step", "test_case": "Smoke", "module": "Type", "device": "PH2"}])
    assert yaml_reply.status_code == 200, yaml_reply.text
    assert only_added(yaml_files["cases.yaml"], yaml_reply.json()["files"]["cases.yaml"]) == ["    - Type: PH2\n"]


@pytest.mark.parametrize("files, bad", [
    ({"./a.csv": "Element_Name,Element_ID\nu,css=#u\n"}, "./a.csv"),
    ({"a//b.csv": "Element_Name,Element_ID\nu,css=#u\n"}, "a//b.csv"),
    ({"a.csv/": "Element_Name,Element_ID\nu,css=#u\n"}, "a.csv/"),
    ({"a.csv": "Element_Name,Element_ID\nu,css=#u\n", "a.csv/b.csv": "Element_Name,Element_ID\nv,css=#v\n"}, "collides"),
    ({"a.csv": "Element_Name,Element_ID\nu,css=#u\n", "A.csv": "Element_Name,Element_ID\nv,css=#v\n"}, "case-insensitive"),
])
def test_non_canonical_paths_and_collisions_are_refused(files, bad):
    assert_refused(edits(files, []), bad)


def test_yaml_block_scalar_multi_locator_flow_style_config_sources_and_uppercase_csv(tmp_path):
    block_yaml = {
        "m.yaml": "Modules:\n  Login:\n    - |\n      Launch App\n  Search:\n    - Press Element ${x}\n",
    }
    reply = edits(block_yaml, [{"add": "steps", "module": "Login", "steps": [{"keyword": "Close And Terminate App"}]}])
    assert reply.status_code == 200, reply.text
    _, mods, _ = saved(tmp_path / "b", block_yaml, reply)
    assert [k for k, _ in mods["Login"]] == ["Launch App", "Close And Terminate App"]
    assert mods["Search"] == [("Press Element", ["${x}"])]

    # Multi-locator YAML element + flow-style refusal
    e_yaml = {"e.yaml": "Elements:\n  user: css=#u\n"}
    multi_e = edits(e_yaml, [{"add": "element", "name": "pay", "locators": ["css=#pay", "text=Pay"]}])
    assert multi_e.status_code == 200, multi_e.text
    _, _, els = saved(tmp_path / "e", e_yaml, multi_e)
    assert els["pay"] == ["css=#pay", "text=Pay"]
    assert_refused(edits({"e.yaml": "Elements: {user: css=#u}\n"}, [{"add": "element", "name": "pay", "locators": ["css=#p"]}]), "written on one line")

    # Singular element_sources + uppercase .CSV
    upper = edits({
        "config.yaml": "driver_sources:\n  - playwright: {enabled: true}\nelement_sources:\n  - playwright_page_source: {enabled: true}\n",
        "ELEMENTS.CSV": "Element_Name,Element_ID\nuser,css=#u\n",
    }, [{"add": "element", "name": "pay", "locators": ["css=#p"]}])
    assert upper.status_code == 200, upper.text
    assert upper.json()["sources"]["elements_sources"] == [{"playwright_page_source": {"enabled": True}}]
    assert "pay,css=#p" in upper.json()["files"]["ELEMENTS.CSV"]


def test_builder_static_routes_serve_explicit_mime_and_reject_unknown():
    js_reply = client.get("/builder/builder.js")
    assert js_reply.status_code == 200
    assert js_reply.headers["content-type"].startswith("text/javascript")
    assert client.get("/builder/unknown.js").status_code == 404
