import abc
from typing import Dict, List, Optional
import shutil
import json
from pydantic import BaseModel, Field
from rich.live import Live
from rich.tree import Tree
from rich.text import Text
from rich.panel import Panel
from rich.progress import Progress, TaskID
from rich.console import Group
from rich import get_console
from optics_framework.common.keyword_outcome import lookup_text
from optics_framework.common.logging_config import mask_secret_values, mask_secrets, quiet_console_logs, restore_console_logs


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
    def print_tree_log(self, test_case_result: TestCaseResult) -> None:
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
        # This getter returns the internal test state dictionary.
        # It’s implemented minimally to satisfy the interface.
        return self._test_state

    @test_state.setter
    def test_state(self, value: Dict[str, TestCaseResult]) -> None:
        # This setter assigns the provided value to the internal state.
        # It’s a no-op beyond storage, as this class doesn’t process or use the state.
        self._test_state = value

    def print_tree_log(self, test_case_result: TestCaseResult) -> None:
        # This method is intentionally empty because:
        #   - NullResultPrinter is a no-op implementation.
        #   - It’s meant to silently ignore printing requests, providing a safe default.
        #   - No logging or output is generated, as per the null object pattern.
        pass

    def print_event_log(self, event_data: dict) -> None:
        # This method does nothing because:
        #   - It’s part of the no-op behavior.
        #   - No event logging or output is generated.
        pass

    def start_live(self) -> None:
        # This method does nothing because:
        #   - It’s part of the no-op behavior.
        #   - No live updates or processes are started in this null implementation.
        #   - It exists to fulfill the interface contract without side effects.
        pass

    def stop_live(self) -> None:
        # This method is empty because:
        #   - There’s no live process to stop (start_live does nothing).
        #   - It ensures compatibility with IResultPrinter without altering state.
        #   - It’s a deliberate no-op for this null printer.
        pass

    def start_run(self, total_test_cases: int) -> None:
        # This method remains empty because:
        #   - No initialization or tracking of test runs is needed here.
        #   - It silently accepts the total_test_cases parameter without action.
        #   - The null pattern avoids any output or state change.
        pass


class TerminalWidthProvider:
    def get_terminal_width(self, default: int = 80) -> int:
        return shutil.get_terminal_size((default, 20)).columns


class TreeResultPrinter(IResultPrinter):
    _instance: Optional["TreeResultPrinter"] = None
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
        if hasattr(self, "_initialized") and self._initialized:
            return
        self.terminal_width_provider = terminal_width_provider
        self._live: Live | None = None
        self._test_state: Dict[str, TestCaseResult] = {}
        self.progress = Progress()
        self.task_id: TaskID | None = None
        self.initialized = True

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

    def start_run(self, total_test_cases: int) -> None:
        self.task_id = self.progress.add_task(
            "Running tests", total=max(1, total_test_cases))

    def create_label(self, display_name: str, elapsed: str, status: str, level: int, suffix: str = "") -> Text:
        """One row of the tree; a name too long for the row is cut, and its suffix stays when the row has room for it."""
        terminal_width = self.terminal_width_provider.get_terminal_width()
        ELAPSED_WIDTH, STATUS_WIDTH = 10, 10
        SEPARATOR = " | "
        FIXED_FIELDS_WIDTH = len(SEPARATOR) * 2 + ELAPSED_WIDTH + STATUS_WIDTH
        indentation_width = level * 4
        name_width = terminal_width - indentation_width - FIXED_FIELDS_WIDTH - 2

        label = display_name + suffix
        room = name_width - 3 - len(suffix)
        if len(label) <= name_width:
            name_part = label.ljust(name_width)
        elif room > 0:
            name_part = display_name[:room] + "..." + suffix
        else:
            name_part = label[:max(name_width - 3, 0)] + "..."
        elapsed_part = "..." + \
            elapsed[-7:] if len(elapsed) > ELAPSED_WIDTH else elapsed.rjust(ELAPSED_WIDTH)
        status_part = status.center(STATUS_WIDTH)

        return Text.assemble(
            Text(name_part, style="bold"),
            SEPARATOR,
            Text(elapsed_part, style="cyan"),
            SEPARATOR,
            Text(status_part, style=self.STATUS_COLORS.get(status, "white"))
        )

    def _failures(self) -> List[tuple[str, str, str]]:
        """``(where, reason, hint)`` per failed step (and any step carrying a recorded reason), masked."""
        failures: List[tuple[str, str, str]] = []
        for tc_result in self.test_state.values():
            for module in tc_result.modules:
                if module.status == "FAIL" and module.reason:
                    failures.append((f"{tc_result.name} › {module.label}", module.reason, module.hint))
                for keyword in module.keywords:
                    if keyword.status == "FAIL" or keyword.reason:
                        where = f"{tc_result.name} › {module.label} › {keyword.resolved_name}"
                        failures.append((where, keyword.reason, keyword.hint))
        return [tuple(mask_secrets(part) for part in failure) for failure in failures]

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

    def _render_tree(self) -> Group:
        tree = Tree("Test Suite", style="bold white")
        for tc_result in self.test_state.values():
            test_case_node = tree.add(self.create_label(
                tc_result.name, tc_result.elapsed, tc_result.status, 0))
            for module in tc_result.modules:
                module_node = test_case_node.add(self.create_label(
                    module.name, module.elapsed, module.status, 1, module.on_device))
                for keyword in module.keywords:
                    lookups = f"  [{lookup_text(keyword.lookup_s)}]" if keyword.lookup_s else ""
                    module_node.add(self.create_label(
                        keyword.resolved_name + lookups, keyword.elapsed, keyword.status, 2))

        completed = sum(1 for tc in self.test_state.values()
                        if tc.status in ["PASS", "FAIL", "SKIPPED"])
        if self.task_id is not None:
            self.progress.update(self.task_id, completed=completed)

        statuses = [tc.status for tc in self.test_state.values()]
        total, passed, failed, skipped = len(statuses), statuses.count("PASS"), statuses.count("FAIL"), statuses.count("SKIPPED")
        summary_text = f"Total Test Cases: {total} | Passed: {passed} | Failed: {failed}"
        if skipped:
            summary_text += f" | Skipped: {skipped}"
        summary_panel = Panel(
            summary_text, style="green" if failed == 0 else "red")
        renderables = [self.progress, tree, summary_panel]
        failure_panel = self._failure_panel()
        if failure_panel is not None:
            renderables.append(failure_panel)
        return Group(*renderables)

    def print_tree_log(self, test_case_result: TestCaseResult) -> None:
        self.test_state[test_case_result.name] = test_case_result
        if self._live:
            self._live.update(self._render_tree())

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
            self._live = Live(self._render_tree(
            ), refresh_per_second=10, console=console)
            self._live.start()

    def stop_live(self) -> None:
        if self._live:
            self._live.stop()
            self._live = None
            quiet_console_logs()
