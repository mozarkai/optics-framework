import abc
from typing import Dict, List, Optional
import shutil
import json
from threading import Lock
from pydantic import BaseModel, Field
from rich.live import Live
from rich.tree import Tree
from rich.text import Text
from rich.panel import Panel
from rich.progress import Progress, TaskID
from rich.console import Group
from rich import get_console
from optics_framework.common.keyword_outcome import lookup_text
from optics_framework.common.logging_config import mask_secret_values, mask_secrets, quiet_console_logs, restore_console_logs, session_secrets


class TestCaseResult(BaseModel):
    """Result of a test case execution."""
    id: str
    name: str
    elapsed: str
    status: str
    modules: list = Field(default_factory=list)


class KeywordResult(BaseModel):
    id: str
    name: str
    resolved_name: str
    elapsed: str
    status: str
    reason: str
    hint: str = ""
    # What a dry run found on a step that passed, which fails a run only when the run reaches it.
    warning: str = ""
    # What store_as kept, masked, so reports show the value per step.
    stored: dict[str, str] = Field(default_factory=dict)
    # Seconds each locate strategy spent looking, shown beside the step in the tree.
    lookup_s: dict[str, float] = Field(default_factory=dict)


class ModuleResult(BaseModel):
    id: str = ""
    name: str
    device: str = ""
    elapsed: str
    status: str
    reason: str = ""
    hint: str = ""
    keywords: List[KeywordResult] = Field(default_factory=list)

    @property
    def on_device(self) -> str:
        return f" on {self.device}" if self.device else ""

    @property
    def label(self) -> str:
        """The module with the device that its step names."""
        return self.name + self.on_device


type ResultRow = TestCaseResult | ModuleResult | KeywordResult


class IResultPrinter(abc.ABC):
    @property
    @abc.abstractmethod
    def test_state(self) -> Dict[str, TestCaseResult]:
        pass

    @test_state.setter
    @abc.abstractmethod
    def test_state(self, value: Dict[str, TestCaseResult]) -> None:
        pass

    @abc.abstractmethod
    def print_tree_log(self, test_case_result: TestCaseResult, changed: ResultRow | None = None) -> None:
        pass

    @abc.abstractmethod
    def print_event_log(self, event_data: dict) -> None:
        pass

    @abc.abstractmethod
    def start_live(self) -> None:
        pass

    @abc.abstractmethod
    def stop_live(self) -> None:
        pass

    @abc.abstractmethod
    def start_run(self, total_test_cases: int) -> None:
        pass


class NullResultPrinter(IResultPrinter):
    """No-op result printer that implements IResultPrinter with empty methods."""

    def __init__(self):
        self._test_state: Dict[str, TestCaseResult] = {}

    @property
    def test_state(self) -> Dict[str, TestCaseResult]:
        return self._test_state

    @test_state.setter
    def test_state(self, value: Dict[str, TestCaseResult]) -> None:
        self._test_state = value

    def print_tree_log(self, test_case_result: TestCaseResult, changed: ResultRow | None = None) -> None:
        """Print nothing."""

    def print_event_log(self, event_data: dict) -> None:
        """Print nothing."""

    def start_live(self) -> None:
        """There is no live display to start."""

    def stop_live(self) -> None:
        """There is no live display to stop."""

    def start_run(self, total_test_cases: int) -> None:
        """Keep no run progress."""


class TerminalWidthProvider:
    def get_terminal_width(self, default: int = 80) -> int:
        return shutil.get_terminal_size((default, 20)).columns


class TreeResultPrinter(IResultPrinter):
    _instance: Optional["TreeResultPrinter"] = None
    SEPARATOR = " | "
    ELAPSED_WIDTH = STATUS_WIDTH = 10
    STATUS_COLORS: Dict[str, str] = {
        "NOT RUN": "grey50",
        "RUNNING": "yellow",
        "PASS": "green",
        "FAIL": "red",
        "RETRYING": "orange",
        "SKIPPED": "cyan",
        "ERROR": "red",
        "PAUSED": "blue"
    }

    def __init__(self, terminal_width_provider: TerminalWidthProvider) -> None:
        self.terminal_width_provider = terminal_width_provider
        self._live: Live | None = None
        self._test_state: Dict[str, TestCaseResult] = {}
        # Rich refreshes on its own thread, including during synchronous keywords.
        self._display_lock = Lock()
        self._display_cases: dict[str, TestCaseResult] = {}
        self._display_rows: dict[str, dict[int, ResultRow]] = {}
        self._display_secrets: frozenset[str] = frozenset()
        self._frame: Group | None = None
        self._frame_width = 0
        self.progress = Progress()
        self.task_id: TaskID | None = None

    @classmethod
    def get_instance(cls, terminal_width_provider: Optional[TerminalWidthProvider] = None):
        if cls._instance is None:
            if terminal_width_provider is None:
                raise ValueError("First call to get_instance() must include terminal_width_provider.")
            cls._instance = cls(terminal_width_provider)
        return cls._instance

    @property
    def test_state(self) -> Dict[str, TestCaseResult]:
        return self._test_state

    @test_state.setter
    def test_state(self, value: Dict[str, TestCaseResult]) -> None:
        self._test_state = value
        if self._live:
            self._reset_display()

    def start_run(self, total_test_cases: int) -> None:
        self.task_id = self.progress.add_task(
            "Running tests", total=max(1, total_test_cases))

    @staticmethod
    def _name_width(width: int, level: int) -> int:
        """What a row has left for its name after the indentation, elapsed and status columns."""
        fixed_fields_width = len(TreeResultPrinter.SEPARATOR) * 2 + TreeResultPrinter.ELAPSED_WIDTH + TreeResultPrinter.STATUS_WIDTH
        return width - level * 4 - fixed_fields_width - 2

    def create_label(
        self, display_name: str, elapsed: str, status: str, level: int, suffix: str = "", *, width: int | None = None
    ) -> Text:
        """One row of the tree; a name too long for the row is cut, and its suffix stays when the row has room for it."""
        if width is None:
            width = self.terminal_width_provider.get_terminal_width()
        name_width = self._name_width(width, level)

        label = display_name + suffix
        room = name_width - 3 - len(suffix)
        if len(label) <= name_width:
            name_part = label.ljust(name_width)
        elif room > 0:
            name_part = display_name[:room] + "..." + suffix
        else:
            name_part = label[:max(name_width - 3, 0)] + "..."
        elapsed_part = "..." + \
            elapsed[-7:] if len(elapsed) > self.ELAPSED_WIDTH else elapsed.rjust(self.ELAPSED_WIDTH)
        status_part = status.center(self.STATUS_WIDTH)

        return Text.assemble(
            Text(name_part, style="bold"),
            self.SEPARATOR,
            Text(elapsed_part, style="cyan"),
            self.SEPARATOR,
            Text(status_part, style=self.STATUS_COLORS.get(status, "white"))
        )

    def _failures(self) -> List[tuple[str, str, str]]:
        """``(where, reason, hint)`` per failed step (and any step carrying a recorded reason), masked."""
        failures: List[tuple[str, str, str]] = []
        for tc_result in self._display_cases.values():
            for module in tc_result.modules:
                if module.status == "FAIL" and module.reason:
                    failures.append((f"{tc_result.name} › {module.label}", module.reason, module.hint))
                for keyword in module.keywords:
                    if keyword.status == "FAIL" or keyword.reason:
                        where = f"{tc_result.name} › {module.label} › {keyword.resolved_name}"
                        failures.append((where, keyword.reason, keyword.hint))
        return [tuple(mask_secrets(part, self._display_secrets) for part in failure) for failure in failures]

    def _failure_panel(self) -> Optional[Panel]:
        failures = self._failures()
        if not failures:
            return None
        text = Text()
        for i, (where, reason, hint) in enumerate(failures):
            if i:
                text.append("\n\n")
            text.append(where, style="bold")
            if reason:
                text.append(f"\n{reason}", style="red")
            if hint:
                text.append(f"\n{hint}", style="yellow")
        return Panel(text, title="Failures", border_style="red")

    def _warning_panel(self) -> Optional[Panel]:
        warnings = [
            (f"{case.name} › {module.label} › {keyword.resolved_name}", keyword.warning)
            for case in self._display_cases.values() for module in case.modules for keyword in module.keywords if keyword.warning
        ]
        if not warnings:
            return None
        text = Text()
        for i, (where, warning) in enumerate(warnings):
            if i:
                text.append("\n\n")
            text.append(mask_secrets(where, self._display_secrets), style="bold")
            text.append(f"\n{mask_secrets(warning, self._display_secrets)}", style="yellow")
        return Panel(text, title="Warnings", border_style="yellow")

    def _render_tree(self, width: int) -> Group:
        tree = Tree("Test Suite", style="bold white")
        for tc_result in self._display_cases.values():
            test_case_node = tree.add(self.create_label(
                tc_result.name, tc_result.elapsed, tc_result.status, 0, width=width))
            for module in tc_result.modules:
                module_node = test_case_node.add(self.create_label(
                    module.name, module.elapsed, module.status, 1, module.on_device, width=width))
                for keyword in module.keywords:
                    self._add_keyword_row(module_node, keyword, width)

        completed = sum(1 for tc in self._display_cases.values()
                        if tc.status in ["PASS", "FAIL", "SKIPPED"])
        if self.task_id is not None:
            self.progress.update(self.task_id, completed=completed)

        statuses = [tc.status for tc in self._display_cases.values()]
        total, passed, failed, skipped = len(statuses), statuses.count("PASS"), statuses.count("FAIL"), statuses.count("SKIPPED")
        summary_text = f"Total Test Cases: {total} | Passed: {passed} | Failed: {failed}"
        if skipped:
            summary_text += f" | Skipped: {skipped}"
        summary_panel = Panel(
            summary_text, style="green" if failed == 0 else "red")
        renderables = [self.progress, tree, summary_panel]
        renderables.extend(panel for panel in (self._warning_panel(), self._failure_panel()) if panel is not None)
        return Group(*renderables)

    def _add_keyword_row(self, module_node: Tree, keyword: KeywordResult, width: int) -> None:
        """A step's row, with its lookup times beside the name, or under it when that leaves the name too little."""
        lookups = f"[{lookup_text(keyword.lookup_s)}]" if keyword.lookup_s else ""
        suffix = f"  {lookups}" if lookups else ""
        name_width = self._name_width(width, 2)
        below = bool(suffix) and len(keyword.resolved_name + suffix) > name_width and name_width - len(suffix) < 20
        step_node = module_node.add(self.create_label(
            keyword.resolved_name, keyword.elapsed, keyword.status, 2, "" if below else suffix, width=width))
        if below:
            step_node.add(Text(lookups, style="bold"))

    def _copy_case(self, source: TestCaseResult) -> None:
        """Copy the case structure once and index its display rows by runner object identity."""
        rows: dict[int, ResultRow] = {}
        modules = []
        for module in source.modules:
            keywords = []
            for keyword in module.keywords:
                copy = keyword.model_copy(update={"stored": {}})
                rows[id(keyword)] = copy
                keywords.append(copy)
            module_copy = module.model_copy(update={"keywords": keywords})
            rows[id(module)] = module_copy
            modules.append(module_copy)
        case_copy = source.model_copy(update={"modules": modules})
        rows[id(source)] = case_copy
        self._display_cases[source.name] = case_copy
        self._display_rows[source.name] = rows

    def _reset_display(self) -> None:
        with self._display_lock:
            self._display_cases.clear()
            self._display_rows.clear()
            for case in self.test_state.values():
                self._copy_case(case)
            self._display_secrets = session_secrets()
            self._frame = None

    def _refresh_frame(self) -> Group:
        width = self.terminal_width_provider.get_terminal_width()
        with self._display_lock:
            if self._frame is None or width != self._frame_width:
                self._frame = self._render_tree(width)
                self._frame_width = width
            return self._frame

    def print_tree_log(self, test_case_result: TestCaseResult, changed: ResultRow | None = None) -> None:
        self.test_state[test_case_result.name] = test_case_result
        if not self._live:
            return
        with self._display_lock:
            rows = self._display_rows.get(test_case_result.name, {})
            row = rows.get(id(changed))
            if changed is None or row is None or id(test_case_result) not in rows:
                self._copy_case(test_case_result)
            else:
                self._update_display_row(row, changed)
            self._display_secrets = session_secrets()
            self._frame = None

    @staticmethod
    def _update_display_row(row: ResultRow, changed: ResultRow) -> None:
        for name, value in changed.model_dump(exclude={"modules", "keywords", "stored"}).items():
            setattr(row, name, value)
        if isinstance(row, ModuleResult) and isinstance(changed, ModuleResult) and changed.device and changed.status == "RUNNING":
            # Device-specific labels are resolved together before the module starts.
            for display_keyword, keyword in zip(row.keywords, changed.keywords):
                display_keyword.resolved_name = keyword.resolved_name

    def print_event_log(self, event_data: dict) -> None:
        event_data = mask_secret_values(event_data)
        if not self._live:
            print(event_data)
            return
        formatted = json.dumps(event_data, indent=2)
        event_panel = Panel(Text(formatted, style="yellow"), title="Event Captured", border_style="bright_blue")
        self._live.console.print(event_panel)

    def start_live(self) -> None:
        if not self._live:
            restore_console_logs()
            console = get_console()
            console.force_terminal = True
            self._reset_display()
            self._live = Live(get_renderable=self._refresh_frame, refresh_per_second=10, console=console)
            self._live.start()

    def stop_live(self) -> None:
        if self._live:
            # Capture the final masking scope before Rich paints on stop.
            with self._display_lock:
                self._display_secrets = session_secrets()
                self._frame = None
            try:
                self._live.stop()
            finally:
                self._live = None
                with self._display_lock:
                    self._display_cases.clear()
                    self._display_rows.clear()
                    self._display_secrets = frozenset()
                    self._frame = None
                quiet_console_logs()
