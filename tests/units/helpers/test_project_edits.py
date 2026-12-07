"""optics serve's project edit: steps, elements and test case steps added to a project's own CSV and YAML text.

The files a reply returns are written to a folder and run through the runner's own reader, as ``optics execute``
reads them, so each row checks what a saved suite would do, not what the edit function says about itself.
"""
import difflib
import json
import pathlib
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from optics_framework.api.keywords import keyword_shapes
from optics_framework.common import expose_api
from optics_framework.common.runner.step_params import split_params_by_signature
from optics_framework.helper.execute import find_files, load_elements, load_modules, load_test_cases
from optics_framework.helper.project_edit import config_devices, config_sources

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
    "a=b c",
    "${user} said hi",
    "naïve 日本語 ✓",
    "line one\nline two",
    "back\\slash \\n",
    "it's a \"test\"",
    "key: value #note",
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


@pytest.mark.parametrize("files, change, names", [
    (MODULE_FILES["csv"], {"add": "steps", "module": "Type", "steps": [{"keyword": "Enter Text", "params": {"element": "${pw}", "text": "@:hunter2"}}]}, ["@:"]),
    (MODULE_FILES["csv"], {"add": "element", "name": "token", "locators": ["@:abc123"]}, ["@:"]),
    (MODULE_FILES["csv"], {"add": "steps", "module": "Type", "steps": [{"keyword": "Fly Away", "params": {}}]}, ["Fly Away"]),
    (MODULE_FILES["csv"], {"add": "steps", "module": "Type", "steps": [{"keyword": "Press Element", "params": {"elemnt": "${x}"}}]}, ["Press Element has no param elemnt"]),
    (MODULE_FILES["csv"], {"add": "steps", "module": "Fresh", "file": "../outside.csv", "steps": [{"keyword": "Launch App"}]}, ["../outside.csv"]),
    (MODULE_FILES["csv"], {"add": "steps", "module": "Fresh", "file": "/etc/modules.csv", "steps": [{"keyword": "Launch App"}]}, ["/etc/modules.csv"]),
    (MODULE_FILES["csv"], {"add": "steps", "module": "Fresh", "file": "generated/modules.csv", "steps": [{"keyword": "Launch App"}]},
     ["optics execute does not read generated/modules.csv"]),
    ({"m.yaml": "Modules:\n  Type: [Launch App]\n"}, {"add": "steps", "module": "Type", "steps": [{"keyword": "Launch App"}]}, ["m.yaml", "Type"]),
    ({**MODULE_FILES["csv"], "elements.csv": "Element_Name,Element_ID\nuser,css=#u\n"},
     {"add": "element", "name": "user", "locators": ["css=#user"]}, ["user", "elements.csv"]),
    ({**MODULE_FILES["csv"], "elements.csv": "Element_Name,Element_ID\nsecret_shop_password,x\n"},
     {"add": "steps", "module": "Type", "steps": [{"keyword": "Enter Text", "params": {"element": "${pw}"}, "secrets": {"text": "SHOP_PASSWORD"}}]},
     ["secret_shop_password"]),
])
def test_a_change_that_cannot_be_saved_as_asked_changes_nothing(files, change, names):
    """Secrets, unknown keywords/params, path traversal, un-editable flow YAML, and collisions are refused."""
    assert_refused(edits(files, [change]), *names)


def test_a_file_in_a_folder_the_runner_skips_is_not_part_of_the_project():
    files = {**MODULE_FILES["csv"], "execution_output/modules.csv": "module_name,module_step\nOld,Launch App\n",
             "execution_output/config.yaml": "driver_sources:\n  - playwright: {enabled: true}\nelements_sources: []\n"}
    reply = edits(files, [])
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert (list(body["project"]["modules"]), list(body["project"]["files"]), body["sources"]) == (["Type"], ["modules.csv"], {})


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
        "    - Read Data ${secret_shop_password} ENV:SHOP_PASSWORD raw\n",
        "    - Enter Text ${password_field} ${secret_shop_password}\n",
    ]
    _, modules, _ = saved(tmp_path, files, reply)
    read, typed = modules["Type"][-2:]
    assert read == ("Read Data", ["${secret_shop_password}", "ENV:SHOP_PASSWORD", "raw"])
    assert typed == ("Enter Text", ["${password_field}", "${secret_shop_password}"])

    for secrets in ({"text": "SHOP PASSWORD"}, {"text": "$(id)"}):
        assert_refused(edits(files, [{"add": "steps", "module": "Type", "steps": [
            {"keyword": "Enter Text", "params": {"element": "${password_field}"}, "secrets": secrets}]}]), secrets["text"])


def test_multi_device_test_steps_on_csv_and_yaml(tmp_path):
    devices = "devices:\n" + "".join(f"  {d}:\n    driver_sources:\n      - playwright: {{enabled: true}}\n" for d in ("PH1", "PH2"))
    csv_files = {**MODULE_FILES["csv"], "cases.csv": "test_case,test_step,device\nSmoke,Type,PH1\n", "config.yaml": devices}
    csv_reply = edits(csv_files, [{"add": "test_step", "test_case": "Smoke", "module": "Type", "device": "PH2"}])
    assert csv_reply.status_code == 200, csv_reply.text
    assert (csv_reply.json()["files"]["cases.csv"].endswith("Smoke,Type,PH2\n"), csv_reply.json()["devices"]) == (True, ["PH1", "PH2"])
    # A step the runner would refuse is never written: no device beside steps that name theirs, or a device the block lacks.
    for device, why in (("", "name their devices"), ("PH3", "no device PH3")):
        assert_refused(edits(csv_files, [{"add": "test_step", "test_case": "Smoke", "module": "Type", "device": device}]), why)
    # A suite whose steps name no device runs with --on, which refuses a step that names one.
    pool = {**MODULE_FILES["csv"], "cases.csv": "test_case,test_step\nSmoke,Type\n", "config.yaml": devices}
    pool_reply = edits(pool, [{"add": "test_step", "test_case": "Smoke", "module": "Type"}])
    assert pool_reply.status_code == 200, pool_reply.text
    assert pool_reply.json()["files"]["cases.csv"].endswith("Smoke,Type\n")
    assert_refused(edits(pool, [{"add": "test_step", "test_case": "Smoke", "module": "Type", "device": "PH1"}]), "--on")
    # With no steps yet, the first step of a request sets the suite's kind for the steps after it.
    empty = {**MODULE_FILES["csv"], "cases.csv": "test_case,test_step,device\n", "config.yaml": devices}
    mixed = [{"add": "test_step", "test_case": "Smoke", "module": "Type", "device": "PH1"},
             {"add": "test_step", "test_case": "Smoke", "module": "Type"}]
    assert_refused(edits(empty, mixed), "name their devices")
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


def test_builder_page_loads_with_api_token_while_api_routes_require_it(monkeypatch):
    from fastapi.testclient import TestClient
    from optics_framework.common import expose_api

    monkeypatch.setenv("OPTICS_API_TOKEN", "top-secret-token")
    with TestClient(expose_api.app) as client:
        assert client.get("/builder").status_code == 200
        assert client.get("/builder/builder.js").status_code == 200
        assert client.get("/v1/keywords").status_code == 401
        assert client.post("/v1/project/edits", json={"files": {}, "changes": []}).status_code == 401
        headers = {"Authorization": "Bearer top-secret-token"}
        assert client.get("/v1/keywords", headers=headers).status_code == 200
        assert client.post("/v1/project/edits", json={"files": {}, "changes": []}, headers=headers).status_code == 200


def test_project_edit_warns_with_both_paths_when_multiple_configs_exist(internal_log):
    two_source_configs = {
        **MODULE_FILES["csv"],
        "a_config.yaml": "driver_sources:\n  - appium: {enabled: true, url: http://first:4723}\nelements_sources: []\n",
        "b_config.yaml": "driver_sources:\n  - playwright: {enabled: true}\nelements_sources: []\n",
        "venv/config.yaml": "driver_sources:\n  - selenium: {enabled: true}\nelements_sources: []\n",
    }
    sources = config_sources(two_source_configs)
    assert sources["driver_sources"] == [{"playwright": {"enabled": True}}]
    source_warnings = [t for lvl, t in internal_log if lvl == "WARNING" and "More than one config file" in t]
    assert len(source_warnings) == 1
    assert "a_config.yaml" in source_warnings[0]
    assert "b_config.yaml" in source_warnings[0]
    assert "venv" not in source_warnings[0]

    internal_log.clear()
    two_device_configs = {
        **MODULE_FILES["csv"],
        "a_config.yaml": "devices:\n  PH1:\n    driver_sources:\n      - playwright: {enabled: true}\n",
        "b_config.yaml": "devices:\n  PH2:\n    driver_sources:\n      - playwright: {enabled: true}\n",
    }
    assert config_devices(two_device_configs) == ["PH2"]
    device_warnings = [t for lvl, t in internal_log if lvl == "WARNING" and "More than one config file" in t]
    assert len(device_warnings) == 1
    assert "a_config.yaml" in device_warnings[0]
    assert "b_config.yaml" in device_warnings[0]

    internal_log.clear()
    reply = edits(two_source_configs, [])
    assert reply.status_code == 200, reply.text
    assert reply.json()["sources"]["driver_sources"] == [{"playwright": {"enabled": True}}]
    endpoint_warnings = [t for lvl, t in internal_log if lvl == "WARNING" and "More than one config file" in t]
    assert len(endpoint_warnings) == 1
    assert "a_config.yaml" in endpoint_warnings[0]
    assert "b_config.yaml" in endpoint_warnings[0]


def test_builder_read_tree_skips_skip_scan_dirs_and_hidden_entries():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute builder.js readTree directly")

    builder_js = (
        pathlib.Path(__file__).resolve().parents[3]
        / "optics_framework"
        / "helper"
        / "builder_page"
        / "builder.js"
    )
    script = """
import fs from "node:fs";
import vm from "node:vm";

const source = fs.readFileSync(process.argv[1], "utf8");
const noop = () => {};
const fakeElement = () => ({
  disabled: false, hidden: true, textContent: "", value: "",
  classList: { toggle: noop }, addEventListener: noop, replaceChildren: noop,
});
const sandbox = {
  TextDecoder, Map, Set, Object, Error, Promise,
  document: { getElementById: fakeElement, createElement: fakeElement },
  window: { showDirectoryPicker: async () => null, addEventListener: noop },
  fetch: async () => ({ ok: true, text: async () => "[]" }),
};
vm.createContext(sandbox);
const { readTree } = await vm.runInContext(
  `(async () => {\\n${source}\\nreturn { readTree };\\n})()`,
  sandbox,
);
const file = (text) => ({
  kind: "file",
  async getFile() { return { async arrayBuffer() { return Buffer.from(text, "utf8"); } }; },
});
const dir = (children) => ({
  kind: "directory",
  async *entries() { for (const pair of Object.entries(children)) yield pair; },
});
const root = dir({
  "config.yaml": file("driver_sources: []\\n"),
  modules: dir({ "modules.csv": file("module_name,module_step\\n") }),
  venv: dir({ lib: dir({ "config.yaml": file("ignored\\n") }) }),
  env: dir({ "config.yaml": file("ignored\\n") }),
  generated: dir({ "suite.yaml": file("ignored\\n") }),
  execution_output: dir({ "config.yaml": file("ignored\\n") }),
  __pycache__: dir({ "cached.yaml": file("ignored\\n") }),
  ".venv": dir({ "config.yaml": file("ignored\\n") }),
  nested: dir({
    venv: dir({ "config.yaml": file("ignored\\n") }),
    "elements.csv": file("Element_Name,Element_ID\\n"),
  }),
});
const files = new Map();
const skipped = [];
await readTree(root, "", files, skipped);
console.log(JSON.stringify({ files: [...files.keys()], skipped }));
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script, str(builder_js)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert json.loads(proc.stdout) == {
        "files": ["config.yaml", "modules/modules.csv", "nested/elements.csv"],
        "skipped": [],
    }


def test_project_edit_ignores_incomplete_driver_sources_yaml(internal_log):
    files = {
        **MODULE_FILES["csv"],
        "config.yaml": "driver_sources:\n  - playwright: {enabled: true}\nelements_sources: []\n",
        "z_data.yaml": "driver_sources: []\n",
    }
    assert config_sources(files)["driver_sources"] == [{"playwright": {"enabled": True}}]
    warnings = [t for lvl, t in internal_log if lvl == "WARNING" and "More than one config file" in t]
    assert warnings == []
