"""Full-screen interactive terminal UI for ``optics live``.

Built on Textual's full-screen :class:`~textual.app.App` (alternate screen
buffer, redrawn in place) — like Claude Code, vim or lazygit, not a scrolling REPL.
A persistent input box and status bar are pinned at the bottom; executed actions
accumulate in a scrollable history pane above that auto-scrolls to the newest entry.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Key
from textual.screen import ModalScreen
from textual.suggester import Suggester
from textual.widgets import Input, Label, OptionList, Static
from textual.widgets.option_list import Option

from optics_framework.helper.live import (
    ActionResult,
    ActionStatus,
    LiveController,
    NLRunStatus,
    NLStep,
    NLStepKind,
    NLSummary,
    SaveConflictError,
)


_STATUS_HINT = "/help · /quit · Tab complete · Ctrl-K keywords · Ctrl-N AI mode"
_BUSY_MESSAGE = "Busy — wait for the current action to finish."

_HELP_TEXT = """\
Optics Live — command reference

  Type a keyword call and press Enter to run it against the target, e.g.
      launch_app
      press_element ${login_btn} index=0
      enter_text ${username} "hello world"

  The target (appium/selenium/playwright/…) comes from the project's config.yaml.
  Recording is always on — every successful action is buffered. Use /save to persist.

Natural-language mode (Ctrl-N)
  Toggle AI mode and type an instruction in plain English, e.g.
      type "movies for kids" in the search bar
      click the home button
  An LLM reads the screen and drives keywords step-by-step until the goal is reached.
  Each executed keyword is recorded (so a successful run is /save-able). Ctrl-X aborts.
  Requires an enabled 'llm_models' entry (gemini, openai or anthropic) in config.yaml.

Slash commands (work in both modes)
  /save <test_case> <module_name>
                 Save recorded actions as <module_name> in modules/modules.csv and a
                 <test_case> row in test_cases/test_cases.csv (appends if they exist;
                 clears the buffer so the next actions form the next module)
  /device [id]   List/switch connected Android + iOS devices (Appium sessions only)
  /elements      Show named elements and their locators (read-only)
  /screenshot    Capture the device screen to a file
  /help          Show this reference
  /quit          End the session (driver teardown) and exit

Keys
  Enter          Run the command / accept the highlighted completion
  Tab / S-Tab    Cycle completions
  ${             Suggest element names
  Up / Down      Scroll an open popup (PgUp/PgDn by page)
  Ctrl-K         Toggle the keyword browser (Up/Down to move, Enter to pick)
  Ctrl-N         Toggle natural-language (AI) mode
  Ctrl-X         Abort a running AI run (stops at the next step)
  Esc            Close any popup or the keyword browser
  Ctrl-C         Quit

Press Esc to close this help.
"""

_STATUS_ICONS: Dict[str, Tuple[str, str]] = {
    "PASS": ("#00cc66", "✓"),
    "FAIL": ("#ff5555", "✗"),
    "WARN": ("#ffaa00", "!"),
    "RUNNING": ("#ffcc00", "⋯"),
    "INFO": ("#55ccff", "•"),
}


@dataclass(frozen=True)
class CompletionCandidate:
    """Single completion suggestion for keyword or ``${element}`` input."""

    insert_text: str
    replace_start: int
    display: str
    meta: str = ""


class LiveCompleter:
    """Completes keyword names (first token) and element names (inside ``${...}``)."""

    def __init__(
        self,
        controller: LiveController,
        is_nl_mode: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.controller = controller
        self.is_nl_mode = is_nl_mode

    def _element_completions(self, prefix: str, replace_start: int) -> List[CompletionCandidate]:
        """Element names matching ``prefix`` (cursor sits inside an unclosed ``${...}``)."""
        out: List[CompletionCandidate] = []
        lowered = prefix.lower()
        for name in self.controller.element_names():
            if name.lower().startswith(lowered):
                locator = self.controller.element_first_locator(name) or ""
                out.append(
                    CompletionCandidate(
                        insert_text=name + "}",
                        replace_start=replace_start,
                        display=name,
                        meta=locator[:60] if locator else "",
                    )
                )
        return out

    def _keyword_completions(self, before: str) -> List[CompletionCandidate]:
        """Keyword names — only while typing the first token, never after a slash command."""
        if before.startswith("/"):
            return []
        parts = before.split()
        typing_first = len(parts) == 0 or (len(parts) == 1 and not before.endswith(" "))
        if not typing_first:
            return []
        word = parts[0] if parts else ""
        replace_start = len(before) - len(word)
        lowered = word.lower()
        out: List[CompletionCandidate] = []
        for keyword in self.controller.keyword_names():
            if keyword.startswith(lowered):
                signature = self.controller.keyword_signature(keyword) or ""
                out.append(
                    CompletionCandidate(
                        insert_text=keyword,
                        replace_start=replace_start,
                        display=keyword,
                        meta=signature,
                    )
                )
        return out

    def get_completions(self, before_cursor: str) -> List[CompletionCandidate]:
        """Return matching completion candidates for ``before_cursor``."""
        if self.is_nl_mode is not None and self.is_nl_mode():
            return []
        marker = before_cursor.rfind("${")
        if marker != -1 and "}" not in before_cursor[marker:]:
            return self._element_completions(before_cursor[marker + 2:], marker + 2)
        return self._keyword_completions(before_cursor)


class _SignatureSuggester(Suggester):
    """Provides inline parameter signature ghost hints after a recognized keyword."""

    def __init__(self, ghost_fn: Callable[[str], str]) -> None:
        super().__init__(use_cache=False, case_sensitive=True)
        self._ghost_fn = ghost_fn

    async def get_suggestion(self, value: str) -> Optional[str]:
        hint = self._ghost_fn(value)
        return (value + hint) if hint else None


class _CommandInput(Input):
    """Single-line prompt input that keeps focus pinned and routes navigation keys."""

    def __init__(self, tui: LiveTUI, **kwargs) -> None:
        super().__init__(**kwargs)
        self._tui = tui

    def action_cursor_right(self) -> None:
        # Never accept the ghost signature hint into input.value via Right arrow.
        if self.cursor_position >= len(self.value):
            return
        super().action_cursor_right()

    def on_key(self, event: Key) -> None:
        if event.key == "right" and self.cursor_position >= len(self.value):
            event.prevent_default()
            event.stop()
            return
        if event.key == "tab":
            event.prevent_default()
            event.stop()
            self._tui._on_tab()
        elif event.key == "shift+tab":
            event.prevent_default()
            event.stop()
            self._tui._on_shift_tab()
        elif event.key == "up":
            event.prevent_default()
            event.stop()
            self._tui._recall_history(backward=True)
        elif event.key == "down":
            event.prevent_default()
            event.stop()
            self._tui._recall_history(backward=False)
        elif event.key == "escape":
            event.prevent_default()
            event.stop()
            self._tui._hide_completions()
        elif event.key == "enter" and self._tui._accept_completion():
            event.prevent_default()
            event.stop()


class _SelectionModal(ModalScreen[Optional[str]]):
    """Navigable list dialog for keyword browsing and device switching."""

    BINDINGS = [
        Binding("escape", "cancel", "Close"),
    ]

    DEFAULT_CSS = """
    _SelectionModal {
        align: center middle;
        background: $background 60%;
    }
    _SelectionModal > Vertical {
        width: 56;
        max-width: 90%;
        height: auto;
        max-height: 22;
        background: $panel;
        border: round #5588cc;
        padding: 0 1;
    }
    _SelectionModal #modal-title {
        width: 100%;
        text-style: bold;
        padding: 0 1;
        border-bottom: solid #444444;
    }
    _SelectionModal OptionList {
        height: auto;
        max-height: 18;
        border: none;
        background: $panel;
    }
    _SelectionModal #modal-empty {
        color: #999999;
        padding: 1;
    }
    """

    def __init__(self, title: str, items: List[Tuple[str, str]]) -> None:
        super().__init__()
        self._title = title
        self._items = items

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._title, id="modal-title", markup=False)
            if self._items:
                yield OptionList(
                    *[Option(label, id=str(i)) for i, (label, _val) in enumerate(self._items)],
                    id="selection-list",
                )
            else:
                yield Static("(none)", id="modal-empty", markup=False)

    def on_mount(self) -> None:
        if self._items:
            self.query_one("#selection-list", OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        idx = event.option_index
        if 0 <= idx < len(self._items):
            self.dismiss(self._items[idx][1])

    def action_cancel(self) -> None:
        self.dismiss(None)


class _TextPopupModal(ModalScreen[None]):
    """Scrollable read-only modal dialog for ``/help`` and ``/elements``."""

    BINDINGS = [
        Binding("escape", "close_popup", "Close"),
        Binding("up", "scroll_up", "Up", show=False),
        Binding("down", "scroll_down", "Down", show=False),
        Binding("pageup", "page_up", "Page Up", show=False),
        Binding("pagedown", "page_down", "Page Down", show=False),
    ]

    DEFAULT_CSS = """
    _TextPopupModal {
        align: center middle;
        background: $background 60%;
    }
    _TextPopupModal > Vertical {
        width: 78;
        max-width: 95%;
        height: auto;
        max-height: 90%;
        background: $panel;
        border: round #5588cc;
        padding: 0 1;
    }
    _TextPopupModal #popup-title {
        width: 100%;
        text-style: bold;
        padding: 0 1;
        border-bottom: solid #444444;
    }
    _TextPopupModal #popup-scroll {
        height: auto;
        max-height: 30;
    }
    _TextPopupModal #popup-body {
        width: 100%;
    }
    _TextPopupModal #popup-footer {
        color: #999999;
        height: 1;
        display: none;
    }
    """

    def __init__(self, title: str, text: str) -> None:
        super().__init__()
        self._title = title
        self._text = text

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._title, id="popup-title", markup=False)
            with VerticalScroll(id="popup-scroll"):
                yield Static(self._text, id="popup-body", markup=False)
            yield Static("", id="popup-footer", markup=False)

    def on_mount(self) -> None:
        scroll = self.query_one("#popup-scroll", VerticalScroll)
        scroll.focus()
        self.call_after_refresh(self._update_scroll_footer)

    def on_resize(self) -> None:
        self.call_after_refresh(self._update_scroll_footer)

    def _update_scroll_footer(self) -> None:
        if not self.is_mounted:
            return
        scroll = self.query_one("#popup-scroll", VerticalScroll)
        footer = self.query_one("#popup-footer", Static)
        max_y = int(scroll.max_scroll_y)
        if max_y <= 0:
            footer.display = False
            return
        current = int(scroll.scroll_y)
        footer.update(f" ↑/↓ PgUp/PgDn scroll · {current}/{max_y} ")
        footer.display = True

    def action_scroll_up(self) -> None:
        scroll = self.query_one("#popup-scroll", VerticalScroll)
        scroll.scroll_up(animate=False)
        self._update_scroll_footer()

    def action_scroll_down(self) -> None:
        scroll = self.query_one("#popup-scroll", VerticalScroll)
        scroll.scroll_down(animate=False)
        self._update_scroll_footer()

    def action_page_up(self) -> None:
        scroll = self.query_one("#popup-scroll", VerticalScroll)
        scroll.scroll_page_up(animate=False)
        self._update_scroll_footer()

    def action_page_down(self) -> None:
        scroll = self.query_one("#popup-scroll", VerticalScroll)
        scroll.scroll_page_down(animate=False)
        self._update_scroll_footer()

    def action_close_popup(self) -> None:
        self.dismiss(None)


def _format_entry(result: ActionResult) -> Text:
    """Format an :class:`ActionResult` as styled Rich text."""
    if result.nl_thinking:
        return Text(f"     thinking: {result.raw}", style="italic #777777")

    color, icon = _STATUS_ICONS.get(result.status, ("#55ccff", "•"))
    icon_lead = "   " if result.nl_child else " "
    detail_lead = "       " if result.nl_child else "     "
    out = Text()
    out.append(f" {icon_lead}{icon} ", style=color)
    out.append(result.raw, style="bold")

    if result.status == ActionStatus.RUNNING:
        out.append("\n")
        out.append(f"{detail_lead}running…", style="#ffcc00")
        return out

    if result.status == ActionStatus.INFO:
        if result.message:
            out.append("\n")
            out.append(f"{detail_lead}{result.message}", style="#999999")
        return out

    detail = f"{detail_lead}{result.elapsed:.2f}s"
    if result.status == ActionStatus.PASS and result.strategy:
        detail += f"  [{result.strategy}]"
    out.append("\n")
    out.append(detail, style="#999999")
    if result.message:
        msg_color = {
            ActionStatus.FAIL: "#ff5555",
            ActionStatus.WARN: "#ffaa00",
        }.get(result.status, "#999999")
        out.append(f"  {result.message}", style=msg_color)
    return out


class LiveTUI(App[None]):
    """Full-screen Textual terminal UI wired to :class:`LiveController`."""

    TITLE = "optics live"

    BINDINGS = [
        Binding("ctrl+c", "request_quit", "Quit", priority=True, show=False),
        Binding("ctrl+d", "request_quit", "Quit", priority=True, show=False),
        Binding("ctrl+k", "keyword_browser", "Keywords", priority=True, show=False),
        Binding("ctrl+n", "toggle_nl", "AI mode", priority=True, show=False),
        Binding("ctrl+x", "abort_nl", "Abort AI", priority=True, show=False),
    ]

    CSS = """
    Screen {
        layers: base overlay;
        layout: vertical;
        background: $background;
    }
    #history {
        layer: base;
        height: 1fr;
        padding: 0 1;
    }
    #empty-history {
        color: #999999;
    }
    .history-entry {
        width: 100%;
    }
    .sep {
        layer: base;
        height: 1;
        color: #444444;
    }
    #input-bar {
        layer: base;
        height: 1;
        width: 100%;
    }
    #input-prefix {
        width: auto;
        height: 1;
        padding: 0;
        text-style: bold;
    }
    #input-prefix.nl-active {
        color: #ffcc00;
    }
    #command-input {
        width: 1fr;
        height: 1;
        border: none;
        padding: 0;
        background: $background;
    }
    #command-input:focus {
        border: none;
    }
    #command-input > .input--suggestion {
        color: #777777;
        text-style: italic;
    }
    #status-bar {
        layer: base;
        height: 1;
        width: 100%;
        padding: 0 1;
    }
    #completions {
        layer: overlay;
        dock: bottom;
        margin-bottom: 3;
        margin-left: 2;
        width: auto;
        min-width: 36;
        max-width: 80;
        height: auto;
        max-height: 12;
        border: round #5588cc;
        background: $panel;
        display: none;
    }
    """

    def __init__(self, controller: LiveController) -> None:
        super().__init__()
        self.controller = controller
        self.entries: List[ActionResult] = []
        self._busy = False
        self._quit_armed = False
        # Set to (test_case, module_name) on /save name conflict; repeating confirms append.
        self._save_armed: Optional[Tuple[str, str]] = None
        self._known_devices: List[str] = []

        self._nl_mode = False
        self._nl_running = False
        self._nl_abort = False

        self._completer = LiveCompleter(controller, is_nl_mode=lambda: self._nl_mode)
        self._completions: List[CompletionCandidate] = []
        self._suppress_next_complete = False

        self._history_cmds: List[str] = []
        self._history_index: Optional[int] = None
        self._history_draft = ""

        # Cached main-screen widget references (safe while ModalScreens are pushed).
        self._history_scroll: Optional[VerticalScroll] = None
        self._empty_placeholder: Optional[Static] = None
        self._prefix_label: Optional[Label] = None
        self._input: Optional[_CommandInput] = None
        self._status_bar: Optional[Static] = None
        self._completions_list: Optional[OptionList] = None
        self._entry_widgets: Dict[int, Static] = {}

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="history") as history:
            history.can_focus = False
            yield Static(
                "  No actions yet. Type a keyword and press Enter, or /help.",
                id="empty-history",
                markup=False,
            )
        yield Static("─" * 240, classes="sep", markup=False)
        with Horizontal(id="input-bar"):
            yield Label("› ", id="input-prefix", markup=False)
            yield _CommandInput(
                self,
                id="command-input",
                suggester=_SignatureSuggester(self._ghost_text),
            )
        yield Static("─" * 240, classes="sep", markup=False)
        yield Static(self._render_status(), id="status-bar")
        completions = OptionList(id="completions")
        completions.can_focus = False
        yield completions

    def on_mount(self) -> None:
        base = self.screen_stack[0]
        self._history_scroll = base.query_one("#history", VerticalScroll)
        self._empty_placeholder = base.query_one("#empty-history", Static)
        self._prefix_label = base.query_one("#input-prefix", Label)
        self._input = base.query_one("#command-input", _CommandInput)
        self._status_bar = base.query_one("#status-bar", Static)
        self._completions_list = base.query_one("#completions", OptionList)
        self._input.focus()
        self._on_startup()

    # -- Status & ghost hints -----------------------------------------------------

    def _ghost_text(self, text: str) -> str:
        if not text or text.startswith("/") or self._nl_mode:
            return ""
        parts = text.split()
        if not parts:
            return ""
        signature = self.controller.keyword_signature(parts[0].lower())
        if signature is None:
            return ""
        hint_tokens = signature.split(" ")[1:]
        remaining = hint_tokens[len(parts) - 1:]
        if not remaining:
            return ""
        lead = "" if text.endswith(" ") else " "
        return lead + " ".join(remaining)

    def _render_status(self) -> Text:
        device = self.controller.active_target()
        out = Text()
        out.append(device, style="bold #cccccc")
        out.append("  ·  ", style="#444444")
        if self._nl_mode:
            out.append("AI …" if self._nl_running else "AI ●", style="#ffcc00")
        else:
            out.append("rec ●", style="bold #ff5555")
        out.append("  ·  ", style="#444444")
        out.append(_STATUS_HINT, style="#888888")
        return out

    def _refresh_status(self) -> None:
        if self._status_bar is not None and self._status_bar.is_mounted:
            self._status_bar.update(self._render_status())

    # -- History rendering --------------------------------------------------------

    def _append(self, result: ActionResult) -> None:
        self.entries.append(result)
        if self._history_scroll is None or not self._history_scroll.is_mounted:
            return
        if self._empty_placeholder is not None and self._empty_placeholder.is_mounted:
            self._empty_placeholder.display = False
        widget = Static(_format_entry(result), classes="history-entry")
        self._entry_widgets[id(result)] = widget
        self._history_scroll.mount(widget)
        self._history_scroll.scroll_end(animate=False)

    def _update_entry(self, result: ActionResult) -> None:
        widget = self._entry_widgets.get(id(result))
        if widget is not None and widget.is_mounted:
            widget.update(_format_entry(result))
        if self._history_scroll is not None and self._history_scroll.is_mounted:
            self._history_scroll.scroll_end(animate=False)

    def _info(self, message: str, raw: str = "") -> None:
        self._append(
            ActionResult(
                raw=raw or message,
                status=ActionStatus.INFO,
                message=message if raw else None,
            )
        )

    # -- Completions & command history --------------------------------------------

    def _show_completions(
        self,
        candidates: List[CompletionCandidate],
        *,
        select_first: bool = False,
    ) -> None:
        self._completions = candidates
        menu = self._completions_list
        if menu is None or not menu.is_mounted:
            return
        if not candidates:
            self._hide_completions()
            return
        menu.clear_options()
        for item in candidates:
            label = Text()
            label.append(item.display, style="bold")
            if item.meta:
                label.append(f"  {item.meta}", style="#999999")
            menu.add_option(Option(label))
        menu.highlighted = 0 if select_first else None
        menu.display = True

    def _hide_completions(self) -> None:
        self._completions = []
        if self._completions_list is not None and self._completions_list.is_mounted:
            self._completions_list.highlighted = None
            self._completions_list.display = False

    def _refresh_completions(self, value: str, *, select_first: bool = False) -> None:
        if self._nl_mode or not value:
            self._hide_completions()
            return
        cursor = self._input.cursor_position if self._input is not None else len(value)
        before = value[:cursor]
        candidates = self._completer.get_completions(before)
        if not candidates:
            self._hide_completions()
            return
        # Avoid re-showing an exact single keyword match that is already typed.
        if (
            len(candidates) == 1
            and before[candidates[0].replace_start:] == candidates[0].insert_text
        ):
            self._hide_completions()
            return
        self._show_completions(candidates, select_first=select_first)

    def _accept_completion(self) -> bool:
        menu = self._completions_list
        inp = self._input
        if menu is None or inp is None or not menu.display:
            return False
        idx = menu.highlighted
        if idx is None or not (0 <= idx < len(self._completions)):
            return False
        choice = self._completions[idx]
        cursor = inp.cursor_position
        before = inp.value[:cursor]
        after = inp.value[cursor:]
        new_before = before[:choice.replace_start] + choice.insert_text
        self._suppress_next_complete = True
        inp.value = new_before + after
        inp.cursor_position = len(new_before)
        self._hide_completions()
        return True

    def _on_tab(self) -> None:
        menu = self._completions_list
        inp = self._input
        if menu is None or inp is None or self._nl_mode:
            return
        if not menu.display:
            before = inp.value[:inp.cursor_position]
            candidates = self._completer.get_completions(before)
            self._show_completions(candidates, select_first=True)
            return
        if not self._completions:
            return
        cur = menu.highlighted
        menu.highlighted = 0 if cur is None else (cur + 1) % len(self._completions)

    def _on_shift_tab(self) -> None:
        menu = self._completions_list
        if menu is None or not menu.display or not self._completions:
            return
        cur = menu.highlighted
        menu.highlighted = (
            len(self._completions) - 1
            if cur is None
            else (cur - 1) % len(self._completions)
        )

    def _recall_history(self, backward: bool) -> None:
        self._hide_completions()
        inp = self._input
        if inp is None or not self._history_cmds:
            return
        if backward:
            if self._history_index is None:
                self._history_draft = inp.value
                self._history_index = len(self._history_cmds) - 1
            elif self._history_index > 0:
                self._history_index -= 1
            next_val = self._history_cmds[self._history_index]
        else:
            if self._history_index is None:
                return
            if self._history_index < len(self._history_cmds) - 1:
                self._history_index += 1
                next_val = self._history_cmds[self._history_index]
            else:
                self._history_index = None
                next_val = self._history_draft
        self._suppress_next_complete = True
        inp.value = next_val
        inp.cursor_position = len(next_val)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "command-input":
            return
        if self._suppress_next_complete:
            self._suppress_next_complete = False
            return
        self._history_index = None
        self._refresh_completions(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "command-input":
            return
        self._submit_current_input()

    def _submit_current_input(self) -> None:
        inp = self._input
        if inp is None:
            return
        text = inp.value
        if text.strip():
            self._history_cmds.append(text)
        self._history_index = None
        self._history_draft = ""
        self._hide_completions()
        self._suppress_next_complete = True
        inp.value = ""
        self._submit(text)

    # -- Overlays / popups --------------------------------------------------------

    def _has_modal(self) -> bool:
        return len(self.screen_stack) > 1

    def open_overlay(
        self,
        title: str,
        items: List[Tuple[str, str]],
        on_select: Callable[[str], None],
    ) -> None:
        if not self.is_mounted:
            return
        self.close_overlays()
        self._hide_completions()

        def _after(value: Optional[str]) -> None:
            if self._input is not None and self._input.is_mounted:
                self._input.focus()
            if value is not None:
                on_select(value)

        self.push_screen(_SelectionModal(title, items), _after)

    def open_popup(self, title: str, text: str) -> None:
        if not self.is_mounted:
            return
        self.close_overlays()
        self._hide_completions()

        def _after(_: None) -> None:
            if self._input is not None and self._input.is_mounted:
                self._input.focus()

        self.push_screen(_TextPopupModal(title, text), _after)

    def close_overlays(self) -> None:
        if not self.is_mounted:
            return
        while len(self.screen_stack) > 1:
            self.pop_screen()

    # -- App actions / bindings ---------------------------------------------------

    def action_request_quit(self) -> None:
        self._request_quit()

    def action_keyword_browser(self) -> None:
        if not self._has_modal():
            self._open_keyword_browser()

    def action_toggle_nl(self) -> None:
        if not self._has_modal():
            self._toggle_nl_mode()

    def action_abort_nl(self) -> None:
        self._abort_nl()

    # -- Command handling ---------------------------------------------------------

    def _submit(self, text: str) -> None:
        text = text.strip()
        if not text:
            return
        if self._busy:
            self._info(_BUSY_MESSAGE)
            return
        if text.startswith("/"):
            self._handle_command(text)
        elif text.lower() in ("quit", "exit"):
            self._handle_command("/quit")
        elif self._nl_mode:
            self._run_nl_async(text)
        else:
            self._run_keyword_async(text)

    def _run_keyword_async(self, text: str) -> None:
        pending = ActionResult(raw=text, status=ActionStatus.RUNNING)
        self._append(pending)
        self._busy = True
        self._keyword_worker(text, pending)

    @work(thread=True)
    def _keyword_worker(self, text: str, pending: ActionResult) -> None:
        result: Optional[ActionResult] = None
        exc: Optional[Exception] = None
        try:
            result = self.controller.run_keyword(text)
        except Exception as err:  # noqa: BLE001 - never crash the UI
            exc = err
        if self.is_running:
            self.call_from_thread(self._finish_keyword, pending, result, exc)

    def _finish_keyword(
        self,
        pending: ActionResult,
        result: Optional[ActionResult],
        exc: Optional[Exception],
    ) -> None:
        if exc is not None:
            pending.status = ActionStatus.FAIL
            pending.message = f"{type(exc).__name__}: {exc}"
        elif result is not None:
            pending.status = result.status
            pending.keyword = result.keyword
            pending.params = result.params
            pending.elapsed = result.elapsed
            pending.strategy = result.strategy
            pending.message = result.message
        self._busy = False
        self._update_entry(pending)

    # -- Natural-language mode ----------------------------------------------------

    def _toggle_nl_mode(self) -> None:
        if self._nl_running:
            self._info(
                "Can't switch modes while a natural-language run is active (Ctrl-X to abort)."
            )
            return
        self._nl_mode = not self._nl_mode
        self._hide_completions()
        if self._prefix_label is not None and self._prefix_label.is_mounted:
            self._prefix_label.update("ai › " if self._nl_mode else "› ")
            self._prefix_label.set_class(self._nl_mode, "nl-active")
        if self._nl_mode:
            self._info("Natural-language mode ON — describe an action in English. Ctrl-N to exit.")
            if not self.controller.natural_language_available():
                self._info(
                    "No LLM engine is enabled. Add an enabled 'llm_models' entry (gemini, openai or anthropic) "
                    "to your config.yaml and restart optics live."
                )
        else:
            self._info("Natural-language mode OFF — back to keyword input.")
        self._refresh_status()

    def _abort_nl(self) -> None:
        if not self._nl_running:
            return
        self._nl_abort = True
        self._info("Aborting natural-language run — stopping at the next step…")

    @staticmethod
    def _nl_summary_message(summary: NLSummary) -> str:
        status_labels = {
            NLRunStatus.PASS: "done",
            NLRunStatus.UNVERIFIED: "PASS (unverified)",
            NLRunStatus.ABORTED: "aborted",
            NLRunStatus.MAX_STEPS: "stopped (max steps)",
        }
        label = status_labels.get(summary.status, "failed")
        parts = [f"{label} · {summary.steps} step(s) · {summary.elapsed:.1f}s"]
        done = summary.status in (NLRunStatus.PASS, NLRunStatus.UNVERIFIED)
        if done and summary.steps:
            parts.append(f"recorded {summary.steps} (/save to keep)")
        if summary.message and summary.status != NLRunStatus.PASS:
            parts.append(summary.message)
        return " · ".join(parts)

    def _run_nl_async(self, instruction: str) -> None:
        header = ActionResult(raw=f"[ai] {instruction}", status=ActionStatus.RUNNING)
        self._append(header)
        self._busy = True
        self._nl_running = True
        self._nl_abort = False
        self._refresh_status()
        self._nl_worker(instruction, header)

    @work(thread=True)
    def _nl_worker(self, instruction: str, header: ActionResult) -> None:
        def on_step(step: NLStep) -> None:
            if step.kind == NLStepKind.KEYWORD and step.result is not None:
                entry = step.result
                entry.nl_child = True
            else:
                entry = ActionResult(raw=step.text, status=ActionStatus.INFO, nl_thinking=True)
            if self.is_running:
                self.call_from_thread(self._append, entry)

        summary: Optional[NLSummary] = None
        exc: Optional[Exception] = None
        try:
            summary = self.controller.run_natural_language(
                instruction,
                on_step,
                lambda: self._nl_abort,
            )
        except Exception as err:  # noqa: BLE001 - never crash the UI
            exc = err
        if self.is_running:
            self.call_from_thread(self._finish_nl, header, summary, exc)

    def _finish_nl(
        self,
        header: ActionResult,
        summary: Optional[NLSummary],
        exc: Optional[Exception],
    ) -> None:
        if exc is not None:
            header.status = ActionStatus.FAIL
            header.message = f"{type(exc).__name__}: {exc}"
        elif summary is not None:
            header.status = {
                NLRunStatus.PASS: ActionStatus.PASS,
                NLRunStatus.UNVERIFIED: ActionStatus.WARN,
            }.get(summary.status, ActionStatus.FAIL)
            header.elapsed = summary.elapsed
            header.message = self._nl_summary_message(summary)
        self._busy = False
        self._nl_running = False
        self._update_entry(header)
        self._refresh_status()

    def _handle_command(self, text: str) -> None:
        parts = text.split(maxsplit=1)
        command = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        handlers: Dict[str, Callable[[str], None]] = {
            "/save": self._cmd_save,
            "/device": self._cmd_device,
            "/elements": self._cmd_elements,
            "/screenshot": self._cmd_screenshot,
            "/help": self._cmd_help,
            "/quit": self._cmd_quit,
            "/exit": self._cmd_quit,
        }
        handler = handlers.get(command)
        if handler is None:
            self._info(f"Unknown command: {command} — available: {' '.join(handlers)}")
            return
        handler(arg)

    def _cmd_save(self, arg: str) -> None:
        tokens = arg.split()
        if len(tokens) != 2:
            self._info("Usage: /save <test_case> <module_name>")
            return
        test_case, module_name = tokens
        allow_append = self._save_armed == (test_case, module_name)
        try:
            result = self.controller.save(
                test_case, module_name, allow_append=allow_append
            )
        except SaveConflictError as conflict:
            self._save_armed = (test_case, module_name)
            existing = ", ".join(f"{kind} '{name}'" for kind, name in conflict.conflicts)
            self._info(
                f"{existing} already exist(s). Re-run the same /save to append, "
                "or run /save with a different name."
            )
            return
        except Exception as exc:  # noqa: BLE001
            self._save_armed = None
            self._info(f"Save failed: {exc}")
            return
        self._save_armed = None
        verb = "Appended" if (result.appended_module or result.appended_test_case) else "Saved"
        self._info(
            f"{verb} {result.step_count} step(s) → module '{result.module_name}' in "
            f"{result.modules_path}, test case '{result.test_case}' in {result.test_cases_path}"
        )
        if result.artifacts_path:
            count = len(os.listdir(result.artifacts_path))
            self._info(f"Snapshotted {count} artifact(s) → {result.artifacts_path}")

    def _cmd_device(self, arg: str) -> None:
        if not self.controller.supports_device_switching():
            self._info(
                f"Device switching is available for Appium sessions only — this session "
                f"uses {self.controller.driver_type}."
            )
            return
        if arg:
            self._switch_device(arg)
            return
        devices = self.controller.list_devices()
        if not devices:
            self._info("No connected devices found (adb / idevice_id).")
            return
        active = self.controller.active_target()
        items: List[Tuple[str, str]] = []
        for udid, platform in devices:
            label = f"{udid}  ({platform})"
            if active.endswith(udid):
                label += "  (active)"
            items.append((label, udid))
        self.open_overlay("Select device", items, self._switch_device)

    def _switch_device(self, serial: str) -> None:
        self._info(f"Switching to device {serial}…")
        try:
            self.controller.switch_device(serial)
        except Exception as exc:  # noqa: BLE001
            self._info(f"Device switch failed: {exc}")
            return
        self._info(f"Active device is now {serial}")
        self._refresh_status()

    def _cmd_elements(self, _arg: str) -> None:
        names = self.controller.element_names()
        if not names:
            self.open_popup("Elements", " No named elements found in this project. ")
            return
        lines = ["Named elements (read-only):", ""]
        for name in names:
            locator = self.controller.element_first_locator(name) or ""
            lines.append(f"  {name}")
            if locator:
                lines.append(f"      → {locator}")
        lines.append("")
        lines.append("Press Esc to close.")
        self.open_popup("Elements", "\n".join(lines))

    def _cmd_screenshot(self, _arg: str) -> None:
        if self._busy:
            self._info(_BUSY_MESSAGE)
            return
        self._busy = True
        pending = ActionResult(raw="/screenshot", status=ActionStatus.RUNNING)
        self._append(pending)
        self._screenshot_worker(pending)

    @work(thread=True)
    def _screenshot_worker(self, pending: ActionResult) -> None:
        path: Optional[str] = None
        exc: Optional[Exception] = None
        try:
            path = self.controller.capture_screenshot()
        except Exception as err:  # noqa: BLE001
            exc = err
        if self.is_running:
            self.call_from_thread(self._finish_screenshot, pending, path, exc)

    def _finish_screenshot(
        self,
        pending: ActionResult,
        path: Optional[str],
        exc: Optional[Exception],
    ) -> None:
        if exc is not None:
            pending.status = ActionStatus.FAIL
            pending.message = f"Screenshot failed: {exc}"
        else:
            pending.status = ActionStatus.INFO
            pending.message = f"Screenshot saved → {path}"
        self._busy = False
        self._update_entry(pending)

    def _cmd_help(self, _arg: str) -> None:
        self.open_popup("Help", _HELP_TEXT)

    def _cmd_quit(self, _arg: str) -> None:
        self._request_quit()

    def _request_quit(self) -> None:
        if not self.controller.saved and self.controller.recorded and not self._quit_armed:
            self._quit_armed = True
            self._info(
                f"{len(self.controller.recorded)} recorded step(s) are unsaved. "
                "Use /save <test_case> <module_name> to keep them, or /quit again to "
                "discard and exit."
            )
            return
        self.exit()

    # -- Keyword browser ----------------------------------------------------------

    def _open_keyword_browser(self) -> None:
        items = [(kw, kw) for kw in self.controller.keyword_names()]
        self.open_overlay("Keywords (Enter to pick)", items, self._pick_keyword)

    def _pick_keyword(self, keyword: str) -> None:
        inp = self._input
        if inp is None or not inp.is_mounted:
            return
        self._suppress_next_complete = True
        inp.value = keyword + " "
        inp.cursor_position = len(inp.value)

    # -- Startup & device monitor -------------------------------------------------

    def _handle_new_device(self, serial: str) -> None:
        if self._busy:
            self._info(f"New device detected: {serial} — run /device to switch when ready")
            return
        self._info(f"New device connected: {serial} — initializing…")
        self._auto_init_worker(serial)

    @work(thread=True)
    def _auto_init_worker(self, serial: str) -> None:
        exc: Optional[Exception] = None
        try:
            self.controller.switch_device(serial)
        except Exception as err:  # noqa: BLE001 - reported to the user and never crashes
            exc = err
        if self.is_running:
            self.call_from_thread(self._finish_auto_init, serial, exc)

    def _finish_auto_init(self, serial: str, exc: Optional[Exception]) -> None:
        if exc is not None:
            self._info(f"Auto-init for {serial} failed: {exc}")
            return
        self._info(f"Active device: {serial}")
        self._refresh_status()
        self._run_keyword_async("launch_app")

    @work(exclusive=True)
    async def _start_device_monitor(self) -> None:
        """Poll adb every 3 s; auto-initialize any newly connected device."""

        async def _poll_devices() -> Optional[List[str]]:
            try:
                return await asyncio.to_thread(self.controller.list_android_devices)
            except Exception:  # noqa: BLE001 - transient adb hiccup retried next tick
                return None

        self._known_devices = await _poll_devices() or []
        while self.is_running:
            await asyncio.sleep(3)
            devices = await _poll_devices()
            if devices is None:
                continue
            new_serials = [d for d in devices if d not in self._known_devices]
            self._known_devices = list(devices)
            for serial in new_serials:
                self._handle_new_device(serial)

    def _on_startup(self) -> None:
        """Show where the session log is going, then open the configured session."""
        log_path = getattr(self.controller, "live_log_path", None)
        if log_path:
            self._info(f"Session log: {log_path}")
        self._run_keyword_async("launch_app")
        # adb hot-plug auto-init only applies to Android Appium sessions; iOS devices
        # are still listed/switchable via /device.
        if self.controller.supports_adb_hotplug():
            self._start_device_monitor()
