from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from optics_framework.helper.generate import (
    _mask_url_secrets,
    generate_test_file,
)


CSV_TEST_CASES = """\
test_case,test_step
Login Test,Login Module
Login Test,Verify Module
"""

CSV_MODULES = """\
module_name,module_step,param_1,param_2
Login Module,Launch App,,
Login Module,Enter Text,${username_field},testuser
Login Module,Sleep,3000,
Verify Module,Validate Element,${login_button},
"""

CSV_ELEMENTS = """\
Element_Name,Element_ID
username_field,//input[@id='user']
login_button,loginBtn
"""

YAML_TEST_CASES = """\
Test Cases:
  - Login Test:
      - Login Module
      - Verify Module
"""

YAML_MODULES = """\
Modules:
  - Login Module:
      - Launch App
      - Enter Text ${username_field} testuser
      - Sleep 3000
  - Verify Module:
      - Validate Element ${login_button}
"""

YAML_ELEMENTS = """\
Elements:
  username_field: "//input[@id='user']"
  login_button: loginBtn
"""

CONFIG_YAML = """\
driver_sources:
  - appium:
      enabled: true
      url: http://localhost:4723
elements_sources:
  - appium_find_element:
      enabled: true
"""


def _write(folder: Path, name: str, content: str) -> Path:
    path = folder / name
    path.write_text(content, encoding="utf-8")
    return path


@pytest.fixture
def csv_project(tmp_path: Path) -> Path:
    _write(tmp_path, "test_cases.csv", CSV_TEST_CASES)
    _write(tmp_path, "modules.csv", CSV_MODULES)
    _write(tmp_path, "elements.csv", CSV_ELEMENTS)
    _write(tmp_path, "config.yaml", CONFIG_YAML)
    return tmp_path


def _generated_output(folder: Path, framework: str) -> str:
    ext = "py" if framework == "pytest" else "robot"
    out = folder / "generated" / "Tests" / f"test_{folder.name}.{ext}"
    assert out.exists(), f"expected generated file at {out}"
    return out.read_text(encoding="utf-8")


class TestGenerateTestFile:


    @pytest.mark.parametrize(("framework", "step"), [
        ("pytest", "optics.swipe('50', '50', swipe_length=ELEMENTS['length'])"),
        ("robot", "Swipe    50    50    swipe_length=${ELEMENTS}[length]"),
    ])
    def test_a_named_param_reads_its_element(self, csv_project, framework, step):
        _write(csv_project, "modules.csv", CSV_MODULES + "Login Module,Swipe,50,50,,${length}\n")
        _write(csv_project, "elements.csv", CSV_ELEMENTS + "length,30\n")
        generate_test_file(str(csv_project), framework=framework)
        assert step in _generated_output(csv_project, framework)


    @pytest.mark.parametrize("framework,extension", [("pytest", "py"), ("robot", "robot")])
    def test_generated_suite_uses_values_defined_during_execution(self, csv_project, monkeypatch, framework, extension):
        if framework == "robot":
            pytest.importorskip("robot")
        pytest.importorskip("playwright.async_api")
        monkeypatch.setenv("OPTICS_GENERATE_SAMPLE", "ready")
        _write(csv_project, "config.yaml",
               "driver_sources: [{playwright: {enabled: true}}]\nelements_sources: []\n")
        _write(csv_project, "elements.csv", "Element_Name,Element_ID\nseed,1\nquote,'\n")
        _write(csv_project, "test_cases.csv", "test_case,test_step\nRuntime,Str\nRuntime,Check\n")
        _write(csv_project, "modules.csv", "module_name,module_step,param_1,param_2,param_3,param_4\n"
               "Str,Evaluate,${total},${seed} + 2,\n"
               "Check,Evaluate,${word},r${quote}hello${quote},\n"
               "Check,Assert Equality,${word},hello,\n"
               "Check,Assert Equality,${total},3,\n"
               "Check,Assert Equality,total=${total},total=3,\n"
               "Check,Evaluate,param1=${seven},param2=${total} + 4,\n"
               "Check,Assert Equality,output=${seven},expression=7,\n"
               "Check,Date Evaluate,${tomorrow},2025-04-25,+1 day,%Y-%m-%d\n"
               "Check,Assert Equality,${tomorrow},2025-04-26,\n"
               "Check,Read Data,${state},ENV:OPTICS_GENERATE_SAMPLE,\n"
               "Check,Assert Equality,${state},ready,\n")

        result = self._run_generated(csv_project, framework, extension)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "1 passed" in result.stdout

    @pytest.mark.parametrize("framework,extension", [("pytest", "py"), ("robot", "robot")])
    def test_inline_project_lookup_without_runtime_outputs(self, csv_project, framework, extension):
        if framework == "robot":
            pytest.importorskip("robot")
        pytest.importorskip("playwright.async_api")
        _write(csv_project, "config.yaml",
               "driver_sources: [{playwright: {enabled: true}}]\nelements_sources: []\n")
        _write(csv_project, "elements.csv", "Element_Name,Element_ID\nseed,1\n")
        _write(csv_project, "test_cases.csv", "test_case,test_step\nRuntime,Str\n")
        _write(csv_project, "modules.csv", "module_name,module_step,param_1,param_2\n"
               "Str,Assert Equality,$${unused}: ${seed},$${unused}: 1\n")
        result = self._run_generated(csv_project, framework, extension)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "1 passed" in result.stdout

    @staticmethod
    def _run_generated(csv_project, framework, extension):
        generate_test_file(str(csv_project), framework=framework)
        generated = csv_project / "generated" / "Tests" / f"test_{csv_project.name}.{extension}"
        args = ["-q", "-o", "addopts="] if framework == "pytest" else ["--outputdir", str(csv_project / "robot-results")]
        return subprocess.run(
            [sys.executable, "-m", framework, *args, str(generated)],
            capture_output=True, text=True, timeout=60,
        )

    @pytest.mark.parametrize("framework", ["pytest", "robot"])
    @pytest.mark.parametrize("step", [
        "Evaluate,${result},${missing} + 1", "Evaluate,${result},missing + 1",
        "Evaluate,${result},missing + '${username_field}'",
        "Assert Equality,output=${missing},expression=1", "Assert Equality,hello ${missing},hello",
    ])
    def test_generation_rejects_undefined_input(self, csv_project, framework, step):
        _write(csv_project, "modules.csv", "module_name,module_step,param_1,param_2\n"
               f"Sign In,{step}\n")
        folder = str(csv_project)
        with pytest.raises(ValueError, match="Element 'missing' not found in elements"):
            generate_test_file(folder, framework=framework)

    def test_generation_rejects_a_name_with_no_definition(self, csv_project):
        _write(csv_project, "modules.csv", CSV_MODULES.replace("${username_field}", "${undefined_name}"))
        folder = str(csv_project)
        with pytest.raises(ValueError, match="Element 'undefined_name' not found in elements"):
            generate_test_file(folder, framework="pytest")

    @pytest.mark.parametrize(("framework", "tests", "modules"), [
        (framework, "T,Reader", "Spare,Evaluate,${late},1")
        for framework in ("pytest", "robot")
    ] + [
        (framework, "T,Reader", f"Reader,{setter}")
        for framework in ("pytest", "robot")
        for setter in ("Evaluate,${late},1", "Get Text,${login_button},store_as=late")
    ] + [
        ("pytest", "T,Reader", "Noop,Sleep,1\nReader,Run Loop,Noop,${count}\nSpare,Evaluate,${late},1"),
        ("robot", "Store,Setter\nRead,Reader", "Setter,Evaluate,${late},1"),
        ("robot", "Store,Setter\nStore,Reader\nRead,Reader", "Setter,Evaluate,${late},1"),
    ], ids=["no test runs it-pytest", "no test runs it-robot", "set after the read-pytest", "stored after the read-pytest",
            "set after the read-robot", "stored after the read-robot", "run loop's count is no module",
            "an earlier robot test sets it", "one robot test of two sets it"])
    def test_generation_rejects_a_name_no_step_has_set_when_the_read_runs(self, csv_project, framework, tests, modules):
        _write(csv_project, "elements.csv", CSV_ELEMENTS + "count,2\n")
        _write(csv_project, "test_cases.csv", f"test_case,test_step\n{tests}\n")
        _write(csv_project, "modules.csv", "module_name,module_step,param_1,param_2\n"
               f"Reader,Enter Text,${{username_field}},${{late}}\n{modules}\n")
        folder = str(csv_project)
        with pytest.raises(ValueError, match="Element 'late' not found in elements"):
            generate_test_file(folder, framework=framework)

    @pytest.mark.parametrize(("framework", "tests", "modules", "popup"), [
        (framework, tests, modules, popup)
        for framework in ("pytest", "robot")
        for tests, modules, popup in [
            ("T,Reader", "Reader,Run Loop,Setter,1", False),
            ("T,Reader", "Reader,Condition,1 == 1,Setter", False),
            ("T,Reader", "Reader,Evaluate,${target},'Setter'\nReader,Run Loop,${target},1", False),
            ("T,Reader", "Outer,Setter,", True),
            # The session starts with elements' late=0, so it holds a value whichever test runs.
            ("Store,Setter\nStore,Reader\nRead,Reader", "", False),
        ]
    ] + [("pytest", "Store,Setter\nRead,Reader", "", False)],
        ids=[f"{row}-{framework}" for framework in ("pytest", "robot")
             for row in ("run loop", "condition", "run loop of a module a variable names", "popup rule", "seeded")]
        + ["an earlier test in one pytest session"])
    def test_a_name_set_before_the_read_on_its_paths_is_read_at_run_time(self, csv_project, framework, tests, modules, popup):
        _write(csv_project, "elements.csv", CSV_ELEMENTS + "late,0\n")
        if popup:
            _write(csv_project, "config.yaml", CONFIG_YAML + "popup_rules:\n  - name: Rate us\n"
                   "    detect: {text_contains: [Rate us]}\n    action: {type: module, target: Outer}\n")
        _write(csv_project, "test_cases.csv", f"test_case,test_step\n{tests}\n")
        _write(csv_project, "modules.csv", "module_name,module_step,param_1,param_2\n"
               f"{modules}\nReader,Enter Text,${{username_field}},${{late}}\nSetter,Evaluate,${{late}},1\n")
        generate_test_file(str(csv_project), framework=framework)
        read = "optics.get_element_value('late')" if framework == "pytest" else "Get Element Value    late"
        assert read in _generated_output(csv_project, framework)

    def test_robot_stores_through_optics_run_and_store_with_every_equals_sign_escaped(self, csv_project):
        # A project module named Run And Store must not take the call, and Robot splits a free-named cell on its first
        # unescaped "=".
        _write(csv_project, "modules.csv", "module_name,module_step,param_1,param_2\n"
               "Login Module,Get Text,css=input[name=email],store_as=label\n"
               "Verify Module,Validate Element,${login_button},\n"
               "Run And Store,Sleep,1,\n")
        generate_test_file(str(csv_project), framework="robot")
        suite = (csv_project / "generated" / "Tests" / f"test_{csv_project.name}.robot").read_text()
        assert ("optics_framework.optics.Optics.Run And Store    Get Text    css\\=input[name\\=email]    store_as=label"
                in suite)

    @pytest.mark.parametrize("framework", ["pytest", "robot"])
    def test_redacts_literal_secrets_and_preserves_env_refs(self, tmp_path, caplog, framework):
        _write(tmp_path, "test_cases.yaml", YAML_TEST_CASES)
        _write(tmp_path, "modules.yaml", YAML_MODULES)
        _write(tmp_path, "elements.yaml", YAML_ELEMENTS)
        _write(
            tmp_path,
            "config.yaml",
            """\
driver_sources:
  - appium:
      enabled: true
      url: "https://user:rawpass123@hub.example.com/wd/hub?api_key=rawquery456"
      capabilities:
        platformName: Android
        "mozark:options":
          secret: raw-hub-secret
          token: "${HUB_TOKEN}"
        headers:
          Authorization: "Bearer raw-bearer-token"
          X-Hub-Key: "${HUB_KEY}"
        api_key_env: HUB_API_KEY
elements_sources:
  - appium_find_element:
      enabled: true
""",
        )
        with caplog.at_level("WARNING"):
            generate_test_file(str(tmp_path), framework=framework)
        code = _generated_output(tmp_path, framework)

        for secret in ("rawpass123", "rawquery456", "raw-hub-secret", "raw-bearer-token"):
            assert secret not in code
        assert "****" in code
        assert "${HUB_TOKEN}" in code
        assert "${HUB_KEY}" in code
        assert "HUB_API_KEY" in code
        assert "resolve_config_file" in code
        assert "Redacted secret value(s)" in caplog.text

    def test_generated_pytest_expands_env_vars_at_runtime(self, tmp_path, monkeypatch):
        _write(tmp_path, "test_cases.yaml", YAML_TEST_CASES)
        _write(tmp_path, "modules.yaml", YAML_MODULES)
        _write(tmp_path, "elements.yaml", YAML_ELEMENTS)
        _write(
            tmp_path,
            "config.yaml",
            """\
driver_sources:
  - appium:
      enabled: true
      url: "${HUB_URL:-http://127.0.0.1:4723}"
      capabilities:
        "mozark:options":
          secret: "${HUB_SECRET}"
elements_sources:
  - appium_find_element:
      enabled: true
""",
        )
        monkeypatch.delenv("HUB_URL", raising=False)
        monkeypatch.setenv("HUB_SECRET", "runtime-only-secret")
        generate_test_file(str(tmp_path), framework="pytest")
        code = _generated_output(tmp_path, "pytest")
        assert "runtime-only-secret" not in code

        # Evaluate only the config setup prefix up to @pytest.fixture so no driver connects.
        prefix = code.split("@pytest.fixture", 1)[0]
        namespace = {"__file__": str(tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.py")}
        exec(compile(prefix, "<generated>", "exec"), namespace)  # nosec B102
        appium = namespace["CONFIG"]["driver_sources"][0]["appium"]
        assert appium["url"] == "http://127.0.0.1:4723"
        assert appium["capabilities"]["mozark:options"]["secret"] == "runtime-only-secret"

    def test_generated_pytest_preserves_dollars_in_session_env_variables(self, tmp_path, monkeypatch):
        _write(tmp_path, "test_cases.yaml", YAML_TEST_CASES)
        _write(tmp_path, "modules.yaml", YAML_MODULES)
        _write(tmp_path, "elements.yaml", YAML_ELEMENTS)
        _write(
            tmp_path,
            "config.yaml",
            """\
driver_sources:
  - appium:
      enabled: true
      url: "${HUB_URL:-http://127.0.0.1:4723}"
elements_sources:
  - appium_find_element:
      enabled: true
""",
        )
        monkeypatch.delenv("HUB_URL", raising=False)
        monkeypatch.setenv("TEST_SESSION_ENV_VARIABLES", '{"session_token": "p@ss$UNSET_DOLLAR"}')
        generate_test_file(str(tmp_path), framework="pytest")
        code = _generated_output(tmp_path, "pytest")
        prefix = code.split("@pytest.fixture", 1)[0]
        namespace = {"__file__": str(tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.py")}
        exec(compile(prefix, "<generated>", "exec"), namespace)  # nosec B102
        assert namespace["CONFIG"]["session_token"] == "p@ss$UNSET_DOLLAR"

    def test_keep_secrets_retains_literals_when_opted_out(self, tmp_path, caplog):
        _write(tmp_path, "test_cases.yaml", YAML_TEST_CASES)
        _write(tmp_path, "modules.yaml", YAML_MODULES)
        _write(tmp_path, "elements.yaml", YAML_ELEMENTS)
        _write(
            tmp_path,
            "config.yaml",
            """\
driver_sources:
  - appium:
      enabled: true
      url: "https://user:keptpass@hub.example.com/wd/hub"
      capabilities:
        secret: kept-secret
elements_sources:
  - appium_find_element:
      enabled: true
""",
        )
        with caplog.at_level("WARNING"):
            generate_test_file(str(tmp_path), framework="pytest", keep_secrets=True)
        code = _generated_output(tmp_path, "pytest")
        assert "keptpass" in code
        assert "kept-secret" in code
        assert "Redacted secret" not in caplog.text

    @pytest.mark.parametrize("framework", ["pytest", "robot"])
    @pytest.mark.parametrize(
        ("snippet", "forbidden", "expected_pytest", "expected_robot"),
        [
            (
                'url: "https://user:${HUB_PASS:-raw-url-pass}@${HUB_HOST:-hub.example.com}/wd/hub?api_key=${QUERY_KEY:-raw-query-key}"',
                ("raw-url-pass", "raw-query-key"),
                ("${HUB_PASS:-****}", "${QUERY_KEY:-****}", "${HUB_HOST:-hub.example.com}"),
                ("${HUB_PASS:-****}", "${QUERY_KEY:-****}", "${HUB_HOST:-hub.example.com}"),
            ),
            (
                'capabilities:\n        $from: \'{"mozark:options": {"secret": "raw-from-secret"}}\'',
                ("raw-from-secret",),
                ('"secret": "****"',),
                (r'\\"secret\\": \\"****\\"',),
            ),
            (
                'capabilities:\n        "mozark:options":\n          secret: "${HUB_SECRET:-raw-hub-secret}"\n          secret_mixed: "raw-prefix-${TOKEN_SUFFIX}"\n          token: "${HUB_TOKEN}"',
                ("raw-hub-secret", "raw-prefix-"),
                ("${HUB_SECRET:-****}", "****${TOKEN_SUFFIX}", "${HUB_TOKEN}"),
                ("${HUB_SECRET:-****}", r"****\${TOKEN_SUFFIX}", "${HUB_TOKEN}"),
            ),
            (
                'capabilities:\n        headers:\n          Authorization: "Bearer ${AUTH_TOKEN}"\n          X-Alt-Auth: "Bearer raw-header-frag-${AUTH_SUFFIX}"',
                ("raw-header-frag-",),
                ("Bearer ${AUTH_TOKEN}", "Bearer ****${AUTH_SUFFIX}"),
                (r"Bearer \${AUTH_TOKEN}", r"Bearer ****\${AUTH_SUFFIX}"),
            ),
            (
                'url: "${HUB_WRAPPER_URL:-https://hub.example.com/?token=raw-wrapped-token}"',
                ("raw-wrapped-token",),
                (r"${HUB_WRAPPER_URL:-https://hub.example.com/?token=****}",),
                (r"\${HUB_WRAPPER_URL:-https://hub.example.com/?token=****}",),
            ),
            (
                'url: "https://${HUB_USER:-user}@hub.example.com/?token=${SEMI_TOKEN:-alpha;omega}&api_key=${12345}&contact=user:notpass@example.com"',
                ("alpha", "omega", "${12345}"),
                ("${HUB_USER:-user}@hub.example.com", "${SEMI_TOKEN:-****}", "api_key=****", "contact=user:notpass@example.com"),
                ("${HUB_USER:-user}@hub.example.com", "${SEMI_TOKEN:-****}", "api_key=****", "contact=user:notpass@example.com"),
            ),
        ],
    )
    def test_redacts_secret_env_defaults_and_from_json_cases(
        self, tmp_path, caplog, framework, snippet, forbidden, expected_pytest, expected_robot
    ):
        _write(tmp_path, "test_cases.yaml", YAML_TEST_CASES)
        _write(tmp_path, "modules.yaml", YAML_MODULES)
        _write(tmp_path, "elements.yaml", YAML_ELEMENTS)
        _write(
            tmp_path,
            "config.yaml",
            f"""\
driver_sources:
  - appium:
      enabled: true
      {snippet}
elements_sources:
  - appium_find_element:
      enabled: true
""",
        )
        with caplog.at_level("WARNING"):
            generate_test_file(str(tmp_path), framework=framework)
        code = _generated_output(tmp_path, framework)
        for secret in forbidden:
            assert secret not in code
        for marker in (expected_robot if framework == "robot" else expected_pytest):
            assert marker in code
        assert "Redacted secret" in caplog.text

    def test_refuses_env_fallback_in_from_key(self, tmp_path):
        _write(tmp_path, "test_cases.yaml", YAML_TEST_CASES)
        _write(tmp_path, "modules.yaml", YAML_MODULES)
        _write(tmp_path, "elements.yaml", YAML_ELEMENTS)
        _write(
            tmp_path,
            "config.yaml",
            """\
driver_sources:
  - appium:
      enabled: true
      capabilities:
        $from: '${CAPS_ENV:-{"secret":"raw"}}'
elements_sources:
  - appium_find_element:
      enabled: true
""",
        )
        project = str(tmp_path)
        with pytest.raises(ValueError, match="Unsupported env fallback"):
            generate_test_file(project, framework="pytest")


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        (
            "https://user:rawpass@hub.example.com/wd/hub?api_key=rawkey&token=${HUB_TOKEN}&page=1",
            "https://user:****@hub.example.com/wd/hub?api_key=****&token=${HUB_TOKEN}&page=1",
        ),
        ("https://:rawpass@hub.example.com/wd/hub", "https://:****@hub.example.com/wd/hub"),
        (
            "https://user:${PASS:-old}@hub.example.com/wd/hub?token=${TOK:-oldtok}",
            "https://user:${PASS:-****}@hub.example.com/wd/hub?token=${TOK:-****}",
        ),
        (
            "${HUB_URL:-https://hub.example.com/?token=raw-token}",
            "${HUB_URL:-https://hub.example.com/?token=****}",
        ),
        (
            "${HUB_URL:-https://hub.example.com/?token=${HUB_TOKEN}}",
            "${HUB_URL:-https://hub.example.com/?token=${HUB_TOKEN}}",
        ),
        (
            "${BASE:-https://hub.example.com/?token=raw-token}/path",
            "${BASE:-https://hub.example.com/?token=****}/path",
        ),
        (
            "https://user:alpha@omega@hub.example.com?page=1;token=raw-token&email=a@b",
            "https://user:****@hub.example.com?page=1;token=****&email=a@b",
        ),
        (
            "https://hub.example.com/?token=raw-token&%74oken=raw-token&page=1",
            "https://hub.example.com/?token=****&%74oken=****&page=1",
        ),
        (
            "https://hub.example.com?contact=user:secret@example.com#frag:p@example.com",
            "https://hub.example.com?contact=user:secret@example.com#frag:p@example.com",
        ),
        ("https://${HUB_USER:-user}@hub.example.com/wd/hub", "https://${HUB_USER:-user}@hub.example.com/wd/hub"),
        (
            "https://${HUB_USER:-user}:rawpass@hub.example.com/wd/hub",
            "https://${HUB_USER:-user}:****@hub.example.com/wd/hub",
        ),
        (
            "https://hub.example.com/?token=${QUERY_TOKEN:-alpha;omega}",
            "https://hub.example.com/?token=${QUERY_TOKEN:-****}",
        ),
        (
            "https://hub.example.com/?token=${12345}&api_key=${unfinished;page=1",
            "https://hub.example.com/?token=****&api_key=****;page=1",
        ),
    ],
)
def test_mask_url_secrets_spec_table(raw_url, expected):
    assert _mask_url_secrets(raw_url) == expected
