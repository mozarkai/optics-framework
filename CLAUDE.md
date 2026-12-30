# CLAUDE.md

Guidance for coding agents (Claude Code, Codex, ...) in this repository. `AGENTS.md` is a symlink to this file, so edit only this one. Keep it short: it loads into every session, so detail belongs in the code, the docs site or a skill, not here.

## What this is

Optics Framework: a Python 3.12+ UI-automation framework (packaged with Poetry) that drives native desktop, Android/iOS, web, TV, BLE and mainframe targets through pluggable drivers, element sources, OCR/image detectors and LLM backends. It ships a CSV/YAML test runner, a Python/Robot SDK, a FastAPI server (`optics serve`), an MCP server (`optics mcp`) and an interactive TUI (`optics live`).

## Commands

```bash
poetry install --with dev,test            # full setup
poetry run pytest                          # tests + coverage (configured in pytest.toml)
poetry run pytest -m white_box             # unit subset
poetry run pytest path/to/test_file.py::test_name  # one test
poetry run ruff check --fix .              # lint + autofix
poetry run pre-commit run --files <paths>  # hook chain on touched files
poetry build                               # wheel + sdist
optics setup                               # install driver/browser extras (e.g. Playwright + Chromium)
optics execute <folder>                    # smoke a project against the installed CLI
optics list                                # print discoverable API keywords (reflection)
optics list Assert Presence                # one keyword's params in CSV column order
optics generate <folder>                   # emit pytest/robot code from CSV/YAML
optics serve                               # FastAPI server exposing keyword endpoints
optics live [folder]                       # interactive REPL/TUI: run keywords (or NL) against a live target
optics mcp [--transport http]              # MCP server exposing keywords as tools/resources (needs [mcp] extra)
```

## Working agreement

- **Never co-author commits.** No `Co-Authored-By: Claude ...` or other AI attribution in commits or PR bodies.
- **Assume Codex reviews every PR.** No dead code, debug leftovers or "fix later" hacks; explain non-obvious choices in the commit body and keep diffs focused.
- **Split large pushes** into logical commits (e.g. scaffolding → core → tests), each green on its own.
- **After pushing or raising a PR, do a gap analysis** of the implementation and the chat history; show the gaps, risks and follow-ups to the user, open GitHub issues for the ones they approve, and reference them in the PR description.
- **No unnecessary code comments.** Comment only a non-obvious *why*; never restate what the code does.

## Tests

`scripts/check_tests.py` (a pre-commit hook) refuses tests that assert nothing, sleep for a fixed time outside a polling loop, read source code or assert a tautology (`hasattr`, `callable`, a constant, a value against itself). The `ruff-tests` hook adds a broad `pytest.raises`, an assert inside `except` and commented-out code.

A test earns its place only when all three are true:
1. It guards behavior that a user, a caller or a protocol can see, and a credible regression makes it fail.
2. No other test guards that behavior. Each contract has one owner, at the strongest boundary that is cheap to drive: `run_project`, the `Optics` facade, `optics serve`, an MCP session, a driver against a real browser, a CLI command.
3. It calls the code as its user does. Do not test a `_private` helper that a public path already covers.

Write one journey or one parametrized table instead of:
- a test whose expected value repeats the code's logic, or one that checks that a method, attribute, constant or file exists;
- a test that asserts removed code stays gone;
- a test that mocks the unit under test, then asserts what the mock returns;
- one test per input. Add a row to the table (`pytest.mark.parametrize`) of the test that owns the behavior.

Prefer journeys. One test that runs a project through `run_project`, or one MCP session, and checks several outcomes replaces many tests of helpers (`tests/units/common/test_runtime_variables_e2e.py`, `tests/integration/test_playwright_journey.py`).

When a change breaks a test, either the test found a regression (fix the code) or the test was coupled to the implementation (rewrite it against behavior, or delete it). Never edit a test only to make it agree with new code.

## Hard rules

1. **Run pre-commit before committing** (`poetry run pre-commit run --files <changed>` or the git hook; never `--no-verify`). It chains ruff, bandit, whitespace/YAML/JSON checks, commitizen, gitleaks, `scripts/check_layers.py` and `scripts/sonar_lint.py` (the SonarCloud rules this project keeps hitting, on changed lines only; `--all` for every line, `SONAR_LINT_BASE` for another base). Suppress a finding with `# NOSONAR`, which SonarCloud also honours.
2. **Trace the blast radius before changing a function** (`grep -rn "<name>" optics_framework/ tests/`):
   - Renaming a public method on `ActionKeyword` / `AppManagement` / `Verifier` / `FlowControl` breaks every CSV/YAML that names it, its `Optics` wrapper and the code `optics generate` emits.
   - Renaming a keyword param breaks every suite, `optics serve` or MCP caller and SDK or Robot call that writes it by name: keep the old name with `@renamed_params(old="new")` on the API method and on its `Optics` wrapper.
   - A keyword's Robot display name (the `@keyword(...)` string) is independent of the method name.
   - The `E02*` / `X0201` check in `fallback.advances` (`optics_framework/common/fallback.py`) is load-bearing; the prefix is only for a miss that the next value of a `${name}` can fix: an element that is not found, or a sound that is not as expected (`E0207`).
   - The `EntityType` values (`optics_framework/common/events.py`) drive the event stream printer and the JUnit handler.
3. **Conventional Commits** - the commitizen hook (`.cz.toml`) accepts only `feat:` / `fix:` / `refactor:` / `docs:` / `chore:` / `test:` / `perf:` / `style:` / `build:` / `ci:`.
4. **Python 3.12+ only** (`python = ">=3.12,<4.0"`); use modern typing.
5. **Do not edit generated trees** (`__pycache__/`, `dist/`, `.tox/`, `htmlcov/`, `execution_output/`).

## Architecture in brief

The package is layered, and `scripts/check_layers.py` refuses an import from a lower layer to a higher one (a function-local import included). Layers, lowest first:

Run context → kernel → `utils` → project model → event contract → report → drivers → locator pipeline → agent kernel → session assembly → recovery → keyword API → project reader → execution engine → front ends.

- Run context is `optics_framework/common/test_context.py`; the event contract is `optics_framework/common/events.py`. A lower layer that needs a higher one at run time is handed a callable (for example `PopupIO` or `KeywordExecutor`).
- Main paths: `optics_framework/helper/cli.py` (commands) → `optics_framework/helper/execute.py` (`run_project`) → `optics_framework/common/execution.py` (`ExecutionEngine`). Keywords are the API classes in `optics_framework/api/`, registered by `optics_framework/api/keywords.py`. The SDK facade is `optics_framework/optics.py`, the HTTP API `optics_framework/common/expose_api.py`, MCP `optics_framework/helper/mcp_server.py`, live mode `optics_framework/helper/live.py`.
- Engines are chosen by module filename = config key through `optics_framework/common/factories.py`: drivers in `optics_framework/engines/drivers/`, element sources in `optics_framework/engines/elementsources/`, OCR/image detectors in `optics_framework/engines/vision_models/`, LLMs in `optics_framework/engines/llm_models/`.
- One keyword run can fall through four layers; the `Code` tells which ladder raised:

| Level | What it retries | Where |
| --- | --- | --- |
| 1 - param | the Cartesian product of each `${name}`'s fallback list, at most `MAX_ATTEMPTS` | `optics_framework/common/fallback.py` |
| 2 - strategy | XPath → text → OCR → image location | `optics_framework/common/strategies.py` |
| 3 - driver/source | the enabled drivers/sources in config order | `optics_framework/common/instance_fallback.py` |
| 4 - AI self-heal | an opt-in LLM loop (`ai_self_heal` plus a working LLM) | `optics_framework/api/action_keyword.py` |

Only `E02xx`/`X0201` advance level 1; a dead session is `E0106`, never an element miss.

## Where else to put things

- **A new driver:** `optics_framework/engines/drivers/<name>.py`, subclassing `DriverInterface` (`optics_framework/common/driver_interface.py`); the filename is the config key. Set `NAME` when element sources match it, and override `is_dead_session_error` if the backend can lose its session. Optional capabilities are non-abstract methods that call `self._unsupported(...)`; override them where supported. Appium platform families live in `optics_framework/engines/drivers/appium_platforms.py`.
- **A new element source:** `optics_framework/engines/elementsources/<name>.py` implementing `ElementSourceInterface` (`optics_framework/common/elementsource_interface.py`). Set `REQUIRED_DRIVER_TYPE` (or `ACCEPTS_ANY_DRIVER`) so the factory injects a driver; implement `locate`, `capture` and `get_page_source` as your strategies need, plus a non-waiting `check_elements` for assertions. Parse web HTML through `optics_framework/common/page_masking.py` (password fields), gate loose text matching behind `Config.strict_element_match`, and set `polls_for_element = True` if `locate` polls.
- **A new OCR / image detector:** `optics_framework/engines/vision_models/ocr_models/` or `.../image_models/`, implementing `TextInterface` (only `detect_text`; never match text in the engine) or `ImageInterface`. A remote engine sets `runs_locally = False`.
- **A new audio source:** `optics_framework/engines/audiosources/<name>.py`, implementing `AudioSourceInterface` (`optics_framework/common/audio_interface.py`): `listen` gives each block to the sink with its channel and arrival time, `play` raises `CannotPlay` when it cannot reach the device, so the next source is tried. The recorder, the timeline and the window of a step are in `optics_framework/common/audio_recorder.py`; the keywords are in `optics_framework/api/audio_keyword.py`. A source that reads the server's own hardware is refused for a remote caller in `_refuse_server_side_reads`.
- **A new speech engine:** `optics_framework/engines/speech_to_text/` or `.../text_to_speech/`, implementing `SpeechToTextInterface` (only `transcribe`) or `TextToSpeechInterface` (only `synthesize`) from `optics_framework/common/speech_interface.py`; never match words in the engine (`optics_framework/common/speech_match.py`). Add the pyproject extra, register it in `optics_framework/helper/setup.py`, and list the settings a remote caller can send in `_SPEECH_SETTINGS` (`optics_framework/common/expose_api.py`).
- **A new LLM backend:** `optics_framework/engines/llm_models/<name>.py`, subclassing `LLMInterface` (`optics_framework/common/llm_interface.py`); the filename is the config key. Add the pyproject extra, register it in `LLM_ENGINES` (`optics_framework/helper/setup.py`) and add a disabled default in `Config.__init__`. Read keys through `api_key(...)`, never directly.
- **A new choice a model makes** (a closed set of options, such as which recorded steps to keep): add the feature's name to `FEATURES` in `optics_framework/common/decision_model.py` and ask the session's `Decider` (`OpticsBuilder.get_decider`) with a `Situation` and its `Option`s, never a model. It masks secrets and bounds each decision; `None` means do what the feature does without a decision model.
- **A new strategy:** subclass `LocatorStrategy` (`optics_framework/common/strategies.py`) and register it in `StrategyFactory._registry`; implement `locate`, a non-waiting `check_elements`, and static `supports`.
- **Visual locator:** `visual:<description>` and `visual:image:<filename>` use `VisualDetectionStrategy` and `optics_framework/common/visual_detection.py`. The vision provider is resolved lazily only for this locator type. A visual miss must not fall through to generic AI self-heal or guessed coordinates; provider/configuration errors must remain distinguishable from a genuine not-found result.
- **A new config field:** extend `Config` (`optics_framework/common/config_handler.py`). If API-driven sessions need it, add it to `SessionConfig` and forward it in `create_session` (`optics_framework/common/expose_api.py`) - it is a closed allowlist, so a missing field is silently dropped. Refuse caller values that could read the server's files or environment in `_refuse_server_side_reads`.
- **A new error code:** extend `Code` and add an `ErrorSpec` to `ERROR_REGISTRY` (`optics_framework/common/error.py`); use the `E02xx` prefix only for a miss that should drive fallback level 1 (an element that is not found, a sound that is not as expected).
- **A new CLI subcommand:** subclass `Command` in `optics_framework/helper/cli.py` and append it to `commands`; print through `safe_console()` (`optics_framework/helper/console.py`).
- **A new event subscriber:** subclass `EventSubscriber` (`optics_framework/common/events.py`), subscribe through `EventManager.subscribe`, and implement `close()` if you hold files.
- **A new sample:** a directory under `optics_framework/samples/` with `config.yaml` and CSV data, plus an entry in `samples/metadata.json` and `_TEMPLATE_DOMAINS` (`optics_framework/helper/quickstart.py`).
- **Anything that installs packages at run time:** go through `optics_framework/helper/environment.py`; never hardcode pip. That module must stay stdlib-only.

## Checklist when adding a keyword

A keyword must reach every entry point a user can call it from; adding a method to an API class is not enough.

- Add the method to `ActionKeyword`, `AppManagement`, `Verifier` or `FlowControl` in `optics_framework/api/`. If it locates an element, go through `ActionKeyword._locate_and_act` to get strategies, AOI, retries and self-heal; to make it available to self-heal, add it to `_heal_dispatch` and describe it in `HEAL_GUIDE` (`optics_framework/api/action_keyword.py`).
- If dry run can check a param, or the step defines names, declare it with `checked_in_dry_run` / `defines_variables`.
- Add an `Optics` wrapper in `optics_framework/optics.py` with `@keyword("Pretty Name")` and every param and default; new params go at the end. `tests/units/test_sdk_keyword_parity.py` fails until it matches.
- The runner, HTTP API, `optics list` and the MCP full toolset reflect the API classes automatically. MCP's core toolset reaches keywords through `run_keyword`; a dedicated core verb needs a case in `agent_core.prepare` and a tool in `build_server`.
- Run `optics list` to confirm reflection picks it up.

## Pitfalls

- **One parser per input kind.** `${name}` references are scanned only by `optics_framework/common/utils.py` (`var_refs` / `substitute_vars`); data expressions run only through `optics_framework/common/expression.py` (never `eval`, capped); project YAML is parsed only by `config_handler.load_project_yaml` / `parse_yaml` (refuses alias bombs and a key written twice in one mapping; a merged `<<` key may still be overridden); JSON a test author writes (`popup_rules.json`, Read Data files and `ENV:` values, `Run Loop` values, the SDK's config string, a config's `$from`, Execute Script's `{"script": ..., "args": ...}` form, `TEST_SESSION_ENV_VARIABLES`) is parsed by `utils.parse_json` (refuses a key written twice in one object). Don't add a regex, `eval` or `yaml.safe_load` beside them.
- **Several `${name}` resolution sites** (`TestRunner.resolve_param`, `_build_param_candidates`, `FlowControl._resolve_param`, `Verifier._resolve_param`, `utils.substitute_inline`, and the SDK's `fallback_params` through `_with_held_values`). Read `optics_framework/common/runner/step_params.py` before adding another.
- **Four fallback layers.** "Element not found after retries" usually means level 2 exhausted before level 1 retried - check `execution_tracer` logs. With `ai_self_heal` on, a level-4 recovery can mask a terminal `E0201`/`X0201`.
- **`KeywordRegistry.register` is greedy.** Every public callable becomes a keyword and may collide across API classes (warning only). Prefix helpers with `_`.
- **`act` must handle both locate shapes** (`(x, y)` tuple or element handle). Any exception in `act` counts as that strategy failing, so a bug in `act` looks like element-not-found.
- **`Optics` ≠ the runner's keyword set.** The SDK uses explicit wrappers; the runner, HTTP API and `optics list` reflect the API classes. `tests/units/test_sdk_keyword_parity.py` keeps them in sync.
- **Async re-entrancy.** `ExecutionEngine.execute` must run inside `asyncio.run(...)` via `BaseRunner.run`; `PytestRunner` runs `pytest.main` on a worker thread and submits each case to that loop with `asyncio.run_coroutine_threadsafe` so all events flow through `EventManager` on one loop.
- **`Session` mutates the passed-in `Config`** (`json_path`, `execution_output_path`); don't share a `Config` across sessions.
- **Truncated JUnit XML on long runs** → raise `OPTICS_EVENT_DRAIN_TIMEOUT_S` (default `2.0`) before debugging logic.
- **A secret `Invoke API` learns is masked wherever its text appears.** Masking is heuristic; never log raw secrets.
- **Robot Framework is optional.** Don't hard-import `robot.api`; mirror the try/except in `optics_framework/optics.py`.
- **Stubbed source methods hide strategies.** `LocatorStrategy._is_method_implemented` excludes a source whose method only raises `NotImplementedError`.
- **Two test trees.** `tests/units/` and `tests/integration/` run under one `pytest` (`testpaths = ["tests"]`). Markers: `white_box`, `black_box`, `hybrid`, `generate`.

## Key models

- **Execution graph** - `TestCaseNode` → `ModuleNode` → `KeywordNode` (`optics_framework/common/models.py`), each with a `state` mirroring `EventStatus`. Traverse with `current = head; while current: ...; current = current.next`.
- **`ElementData.elements`** - name → ordered fallback list; `get_element(name)` returns the list, `get_first(name)` the first value.
- **`Event`** (`optics_framework/common/events.py`) - `entity_type` is an `EntityType` (`execution`, `test_case`, `module`, `keyword`, `session`, `popup`); add new types there.
- **Error codes** (`optics_framework/common/error.py`) - `E0105` unsupported on this platform; `E0106` session gone (reported ERROR); `E0109` the device's sound did not reach the host; `E0201`/`X0201` element not found (drives fallback); `E0207` the sound is not what the step expects (drives fallback); `E0305` camera cannot see the screen; `E0405` action ran but the screen does not show it; `E0410` API response mismatch; `E0501` config/files missing; `E0702` case/session missing; `E0706` run stopped; `E0801` uncategorised. Pass `cause=` (or `plain(e)`), never `str(e)` of a cause, when raising.
