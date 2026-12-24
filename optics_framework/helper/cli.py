import argparse
import math
import os
import sys
from collections.abc import Callable
from typing import NoReturn

from optics_framework.helper.abort import MissingExtraError, abort_with_panel, reinstall_guidance


def _abort_on_import_error(exc: ImportError, *, during_dispatch: bool = False) -> NoReturn:
    """Report a startup import failure as guidance instead of a traceback."""
    abort_with_panel([
        ("This Optics command could not load one of its dependencies." if during_dispatch
         else "Optics could not load one of its dependencies, so no command can run."),
        "",
        f"Underlying error: {exc}",
        "",
        *reinstall_guidance(),
    ])


try:
    from optics_framework.helper.initialize import available_templates
    from optics_framework.helper.version import VERSION
    from optics_framework.common.runner.event_stream import OutputMode
    from optics_framework.helper.autocompletion import update_shell_rc
    from optics_framework.helper.onboarding import welcome, is_first_run, mark_onboarded
    from optics_framework.helper import updates
    from optics_framework.common.error import OpticsError
    from optics_framework.common.logging_config import mask_secrets
except ImportError as exc:
    _abort_on_import_error(exc)


class Command:
    """Base interface for CLI subcommands."""

    def register(self, subparsers: argparse._SubParsersAction):
        raise NotImplementedError(
            "Subclasses must implement the `register` method.")

    def execute(self, args):
        raise NotImplementedError(
            "Subclasses must implement the `execute` method.")


class ListCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "list", help="List the keywords, or show one keyword's parameters"
        )
        parser.add_argument("keyword", nargs="*", help="A keyword, e.g. Assert Presence")
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        from optics_framework.helper.list_keyword import main as list_main

        list_main(" ".join(args.keyword) or None)

class AutocompletionCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "completion",
            help="Enable shell autocompletion for optics CLI",
            description=(
                "Enable Tab-completion of optics commands and arguments in bash or zsh.\n"
                "\n"
                "Writes the completion scripts to ~/.optics/optics_completion.sh (bash) and\n"
                "~/.optics/optics_completion.zsh (zsh), then asks before appending a\n"
                '"# Optics CLI autocompletion" comment and one "source" line to the rc file\n'
                "for your $SHELL: ~/.bashrc for bash, ~/.zshrc for zsh. Declining the prompt,\n"
                "or running without an interactive terminal, leaves the rc file untouched and\n"
                "prints the line to add by hand instead.\n"
                "\n"
                "There is no uninstall flag: to undo, delete those two lines from the rc file\n"
                "and, if you want, remove ~/.optics/optics_completion.*."
            ),
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        update_shell_rc()

class GenerateCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "generate", help="Generate test framework code")
        parser.add_argument("project_path", help="Project name (required)")
        parser.add_argument(
            "--output",
            help="File name of the generated test, written to <project_path>/generated/Tests/",
            nargs="?",
        )
        parser.add_argument(
            "--framework",
            choices=["pytest", "robot"],
            default="pytest",
            help="Test framework to use for code generation (default: pytest)",
        )
        parser.add_argument(
            "--keep-secrets",
            action="store_true",
            help="Keep literal secrets in generated config instead of redacting to '****' (unsafe; prefer ${ENV_VAR})",
        )
        _add_on_argument(parser, "Write the code that runs the suite on this device of the devices block in config.yaml.")
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        from optics_framework.helper.generate import generate_test_file as generate_framework_code

        output_file = args.output
        if output_file is None:
            output_file = "test_generated.robot" if args.framework == "robot" else "test_generated.py"
        generate_framework_code(
            args.project_path,
            args.framework,
            output_file,
            keep_secrets=args.keep_secrets,
            on=args.on,
        )


def _seconds(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        value = -1
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"must be a finite number above 0, not {raw!r}")
    return value


def _run_server(run: Callable[..., None], **options: object) -> None:
    """Run a server; a setting it refuses at startup shows in the start panel, not as an unexpected error."""
    try:
        run(**options)
    except OpticsError as e:
        abort_with_panel([e.message], e.code.value)


class ServerCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "serve", help="Run the Optics Framework API server"
        )
        parser.add_argument(
            "--host", default="127.0.0.1", help="Host to bind the server (default: 127.0.0.1)"
        )
        parser.add_argument(
            "--port", type=int, default=8000, help="Port to bind the server (default: 8000)"
        )
        parser.add_argument(
            "--workers", type=int, default=1, help="Number of worker processes (default: 1)"
        )
        parser.add_argument(
            "--keep-alive", type=_seconds, default=None, metavar="SECONDS",
            help="Seconds an idle kept-alive connection stays open (default: OPTICS_KEEP_ALIVE_S, else 5)",
        )
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        from optics_framework.helper.serve import run_uvicorn_server

        _run_server(run_uvicorn_server, host=args.host, port=args.port, workers=args.workers,
                    keep_alive_s=args.keep_alive)


class MCPCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "mcp", help="Run the Optics Framework MCP server (requires the 'mcp' extra)"
        )
        parser.add_argument(
            "action", nargs="?", choices=["install"],
            help="register the server with Claude Code for all folders, or print its config"
        )
        parser.add_argument(
            "--transport", choices=["stdio", "http"], default="stdio",
            help="MCP transport: stdio (default, local clients) or http"
        )
        parser.add_argument(
            "--host", default="127.0.0.1", help="Host to bind for http transport (default: 127.0.0.1)"
        )
        parser.add_argument(
            "--port", type=int, default=8090, help="Port to bind for http transport (default: 8090)"
        )
        parser.add_argument(
            "--toolset", choices=["core", "full"],
            help="core (default) or full: also one tool per keyword; default from OPTICS_MCP_TOOLSET"
        )
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        if args.action == "install":
            if args.transport != "stdio":
                raise SystemExit("optics mcp install registers a stdio server: leave out --transport.")
            from optics_framework.helper.mcp_install import install
            install(args.toolset)
            return
        from optics_framework.helper.mcp_server import run_mcp_server
        _run_server(
            run_mcp_server,
            transport=args.transport,
            host=args.host,
            port=args.port,
            toolset=args.toolset,
        )

class ConfigureCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "configure", help="Edit a project's config.yaml (beginner prompts or --edit TUI)"
        )
        parser.add_argument(
            "folder", nargs="?", default=None,
            help="Project folder whose config.yaml to edit (default: current directory)",
        )
        parser.add_argument(
            "--edit", action="store_true",
            help="Launch the full-field Textual editor instead of the guided prompts",
        )
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        from optics_framework.helper.config_manager import configure as configure_project

        configure_project(folder=args.folder, edit=args.edit)


class ConfigCommand(Command):
    """Deprecated alias for ``optics configure``.

    ``optics config`` used to edit a global file the runner never read. It now
    forwards to the project-scoped guided configuration in the current directory
    with a deprecation notice, so existing muscle memory keeps working."""

    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "config", help="Manage configuration (deprecated; use `configure`)"
        )
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        print(
            "`optics config` is deprecated; use `optics configure [folder]` — "
            "answering a few questions to configure the project in the current directory."
        )
        from optics_framework.helper.config_manager import configure as configure_project

        configure_project(folder=os.getcwd(), edit=False)


class DoctorCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "doctor", help="Diagnose a project's setup (engines, config, tooling)"
        )
        parser.add_argument(
            "folder", nargs="?", default=None,
            help="Project folder to diagnose (default: current directory)",
        )
        parser.add_argument(
            "--check", action="store_true",
            help="Non-interactive: exit non-zero if any check fails",
        )
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        from optics_framework.helper.doctor import run_doctor

        raise SystemExit(run_doctor(folder=args.folder, check=args.check))


class BenchCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "bench", help="Score the project's OCR engines on its own screens, labelled by the app's element tree"
        )
        parser.add_argument(
            "folder", nargs="?", default=None,
            help="Project folder whose config.yaml names the driver and the text_detection engines (default: current directory)",
        )
        parser.add_argument(
            "--open", nargs="+", action="extend", default=[], metavar="APP_OR_URL", dest="opens",
            help="Open each app or URL and score the screen it shows (default: the app config.yaml names)",
        )
        parser.add_argument(
            "--screens", default=None, metavar="FOLDER",
            help="Score the screens an earlier run saved instead of opening the app",
        )
        parser.add_argument("--output", choices=["table", "json"], default="table", help="How to print the results")
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        from optics_framework.helper.bench import run_bench

        raise SystemExit(run_bench(args.folder, args.opens, args.screens, args.output))


class UpgradeCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser("upgrade", help="Upgrade Optics to the newest release")
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        raise SystemExit(updates.upgrade())


class QuickstartCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "quickstart", help="Guided walkthrough to create and configure a first project"
        )
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        from optics_framework.helper.quickstart import run_quickstart

        run_quickstart()


class InitCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser("init", help="Initialize a new project")
        parser.add_argument(
            "name_positional", nargs="?", default=None,
            help="Project name (positional, preferred)",
        )
        parser.add_argument("--name", dest="name_flag", default=None,
                            help="Project name (deprecated; pass it as a positional instead)")
        parser.add_argument(
            "--path", help="Directory where the project will be created"
        )
        parser.add_argument(
            "--force", action="store_true", help="Override if the project exists"
        )
        parser.add_argument(
            "--template",
            help=(
                "Start from a sample template: "
                + ", ".join(available_templates())
                + ". Omit to choose one from an interactive picker; with no "
                "interactive terminal, a blank project is created instead."
            ),
        )
        parser.add_argument(
            "--git-init",
            action="store_true",
            help="Initialize a git repository for the project",
        )
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        positional = args.name_positional
        flag = args.name_flag
        if positional is not None and flag is not None and positional != flag:
            raise ValueError(
                f"Conflicting project names: '{positional}' (positional) vs "
                f"'{flag}' (--name). Pass the name once."
            )
        if positional is not None:
            name = positional
        elif flag is not None:
            print(
                "Note: `--name` is deprecated; use a positional, e.g. "
                "`optics init myproject`."
            )
            name = flag
        elif sys.stdin.isatty():
            name = input("Project name: ").strip()
            if not name:
                raise ValueError("A project name is required.")
        else:
            name = sys.stdin.readline().strip()
            if not name:
                raise ValueError("A project name is required (pass it as a positional).")

        from optics_framework.helper.initialize import create_project

        create_project(argparse.Namespace(
            name=name,
            path=args.path,
            force=args.force,
            template=args.template,
            git_init=args.git_init,
        ))


def _add_selection_arguments(parser: argparse.ArgumentParser) -> None:
    """Add --include/--exclude, which replace the project config's selection."""
    names_help = (
        "Matching ignores case and accepts * and ? wildcards. Takes one or more "
        "names; repeatable. Overrides include/exclude in config.yaml."
    )
    parser.add_argument(
        "--include",
        nargs="+",
        action="extend",
        metavar="TEST_CASE",
        help=f"Run only these test cases. {names_help}",
    )
    parser.add_argument(
        "--exclude",
        nargs="+",
        action="extend",
        metavar="TEST_CASE",
        help=f"Skip these test cases. {names_help}",
    )


def _add_output_arguments(parser: argparse.ArgumentParser) -> None:
    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument(
        "--output",
        type=OutputMode,
        choices=list(OutputMode),
        default=OutputMode.AUTO,
        metavar="{" + ",".join(mode.value for mode in OutputMode) + "}",
        help=(
            "How to show progress: auto (default) is the live tree on a terminal and plain "
            "lines otherwise; plain is one line per step; jsonl is one JSON event per line; "
            "none shows nothing. Plain and jsonl send logs to stderr."
        ),
    )
    output_group.add_argument(
        "--use-printer",
        dest="output",
        action="store_const",
        const=OutputMode.TREE,
        help="Same as --output tree",
    )
    output_group.add_argument(
        "--no-use-printer",
        dest="output",
        action="store_const",
        const=OutputMode.NONE,
        help="Same as --output none",
    )


def _add_on_argument(parser: argparse.ArgumentParser, purpose: str) -> None:
    parser.add_argument(
        "--on", nargs="+", action="extend", metavar="DEVICE",
        help=f"{purpose} Matching ignores case and accepts * and ? wildcards.",
    )


class DryRunCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "dry_run", aliases=["dry-run"], help="Validate a project's test cases without running them"
        )
        parser.add_argument(
            "folder_path", type=str, help="Path to the folder containing CSV files"
        )
        parser.add_argument(
            "--runner",
            type=str,
            default="test_runner",
            help="Test runner to use (default: test_runner)"
        )
        _add_output_arguments(parser)
        _add_selection_arguments(parser)
        _add_on_argument(parser, "Check the suite for these devices of the devices block in config.yaml; none is opened or leased.")
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        if args.on:
            from optics_framework.helper.device_pool import dry_run_pool_main

            dry_run_pool_main(
                args.folder_path,
                args.on,
                include=args.include,
                exclude=args.exclude,
                output=args.output,
                runner=args.runner,
            )
            return
        from optics_framework.helper.execute import dryrun_main

        dryrun_main(
            args.folder_path,
            args.runner,
            output=args.output,
            include=args.include,
            exclude=args.exclude,
        )


class ExecuteCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "execute", help="Execute test cases from CSV files"
        )
        parser.add_argument(
            "folder_path", type=str, help="Path to the folder containing CSV files"
        )
        parser.add_argument(
            "--runner",
            type=str,
            default="test_runner",
            help="Test runner to use (default: test_runner)"
        )
        _add_output_arguments(parser)
        _add_selection_arguments(parser)
        _add_on_argument(
            parser, "Run the suite on these devices of the devices block in config.yaml, at once. "
            "Each device's own run goes to execution_output/<device>/.")
        parser.add_argument(
            "--split",
            action="store_true",
            help="With --on, share the test cases out across the devices instead of running each on every device.",
        )
        parser.add_argument(
            "--repeat", type=int, default=1, metavar="N",
            help="Run each selected test case N times, sharing the N attempts across any devices selected by --on.",
        )
        parser.set_defaults(func=self.execute)
        self.parser = parser

    def execute(self, args):
        if args.repeat < 1:
            self.parser.error("--repeat requires a positive integer.")
        if args.split and not args.on:
            self.parser.error("--split shares the test cases out across the devices of --on; name them with --on.")
        if args.on:
            from optics_framework.helper.device_pool import pool_main

            pool_main(
                args.folder_path,
                args.on,
                args.split,
                include=args.include,
                exclude=args.exclude,
                output=args.output,
                runner=args.runner,
                repeat=args.repeat,
            )
            return
        from optics_framework.helper.execute import execute_main

        execute_main(
            args.folder_path,
            args.runner,
            output=args.output,
            include=args.include,
            exclude=args.exclude,
            repeat=args.repeat,
        )


class LiveCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "live", help="Open an interactive session to run keywords against a live target"
        )
        parser.add_argument(
            "project_folder",
            type=str,
            nargs="?",
            default=None,
            help=(
                "Path to a project folder containing a config.yaml (with one enabled "
                "driver_sources entry — appium/selenium/playwright/chrome/ble/tn3270 — and elements_sources, "
                "or no enabled driver for API/flow-only projects) plus elements. Defaults to the current directory."
            ),
        )
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        from optics_framework.helper.live import live_main

        live_main(args.project_folder)


class ChromeCommand(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "chrome",
            help="Set up and inspect the Optics Chrome Bridge, which drives your own signed-in Chrome, Brave or Edge",
        )
        chrome_sub = parser.add_subparsers(dest="chrome_action")

        setup_p = chrome_sub.add_parser("setup", help="Install the native host and load the Optics extension")
        setup_p.add_argument("--browser", type=str, default=None, help="Browser to set up (chrome, chrome-beta, chrome-for-testing, chromium, brave, msedge)")
        setup_p.add_argument("--no-wait", action="store_true", help="Print the steps and exit without waiting")
        setup_p.add_argument("--no-open", action="store_true", help="Do not open the browser")

        status_p = chrome_sub.add_parser("status", help="List browser profiles, their connection state and the selector for capabilities.profile")
        status_p.add_argument("--json", action="store_true", dest="as_json", help="Emit status as JSON")

        default_p = chrome_sub.add_parser("default", help="Choose the connected browser that runs use when no profile is set")
        default_p.add_argument("target", type=str, help="A selector from `optics chrome status`: profile name, label, email or instance id")

        chrome_sub.add_parser("where", help="Print the extension folder, native host manifests and broker socket")
        chrome_sub.add_parser("uninstall", help="Remove the Optics Chrome Bridge manifests and files")
        parser.set_defaults(func=self.execute, _parser=parser)

    def execute(self, args):
        from optics_framework.helper import chrome_cli

        dispatch = {
            "setup": lambda: chrome_cli.run_setup(browser=args.browser, wait=not args.no_wait, open_browser=not args.no_open),
            "status": lambda: chrome_cli.run_status(as_json=args.as_json),
            "default": lambda: chrome_cli.run_set_default(args.target),
            "where": chrome_cli.run_where,
            "uninstall": chrome_cli.run_uninstall,
        }
        handler = dispatch.get(getattr(args, "chrome_action", None))
        if handler is None:
            args._parser.print_help()
            return
        code = handler()
        if code:
            sys.exit(code)


class EngineInstaller(Command):
    def register(self, subparsers: argparse._SubParsersAction):
        parser = subparsers.add_parser(
            "setup", help="Install optional engine backends (drivers/OCR/LLM)")
        parser.add_argument(
            "--install", nargs="+", metavar="NAME",
            help="Install the given engines, e.g. --install appium easyocr. "
                 "Append a version to pin it, e.g. --install appium==6.1.2")
        parser.add_argument("--list", action="store_true",
                        help="List all available engines")
        parser.set_defaults(func=self.execute)

    def execute(self, args):
        from optics_framework.helper.setup import (
            EngineInstallerApp, SetupError, install_extras, list_engines,
            print_install_next_steps, resolve_engines,
        )

        if args.list:
            list_engines()
        elif args.install:
            try:
                engines, invalid = resolve_engines(args.install)
            except SetupError as exc:
                print(f"Error: {exc}")
                sys.exit(1)
            if invalid:
                print(f"Error: Invalid engine(s): {', '.join(invalid)}")
                print("Use `optics setup --list` to see available engines")
                sys.exit(1)
            success, message = install_extras(engines)
            print(message)
            if not success:
                sys.exit(1)
            print_install_next_steps()
        else:
            EngineInstallerApp().run()


def main():
    parser = argparse.ArgumentParser(prog="optics", description="Optics Framework CLI")

    parser.add_argument(
        "--version",
        action="version",
        version=f"Optics Framework {VERSION}",
        help="Print the current version",
    )

    subparsers = parser.add_subparsers(dest="command")

    commands = [
        ListCommand(),
        ConfigureCommand(),
        ConfigCommand(),
        DoctorCommand(),
        BenchCommand(),
        UpgradeCommand(),
        QuickstartCommand(),
        DryRunCommand(),
        InitCommand(),
        ExecuteCommand(),
        LiveCommand(),
        GenerateCommand(),
        ChromeCommand(),
        EngineInstaller(),
        ServerCommand(),
        MCPCommand(),
        AutocompletionCommand(),
    ]
    for cmd in commands:
        cmd.register(subparsers)

    args = parser.parse_args()
    notify = bool(sys.stderr and sys.stderr.isatty()) and args.command not in _OWN_NOTICE
    if notify:
        updates.refresh_in_background("cli")
    if hasattr(args, "func"):
        try:
            _run(args)
        finally:
            if notify:
                _print_notice()
    elif len(sys.argv) == 1:
        _greet()
        if notify:
            _print_notice()


def _run(args: argparse.Namespace) -> None:
    try:
        args.func(args)
    except KeyboardInterrupt:
        print("Operation cancelled by user.", file=sys.stderr)
        sys.exit(130)
    except argparse.ArgumentError as e:
        print(mask_secrets(f"Argument error: {e}"), file=sys.stderr)
        sys.exit(2)
    except ValueError as e:
        print(mask_secrets(f"Error: {e}"), file=sys.stderr)
        sys.exit(3)
    except ImportError as e:
        _abort_on_import_error(e, during_dispatch=True)
    except MissingExtraError as e:
        abort_with_panel(str(e).splitlines())
    except Exception as e:
        print(mask_secrets(f"Unexpected error ({type(e).__name__}): {e}"), file=sys.stderr)
        print(
            "Run `optics doctor` to check your setup, "
            "or `optics <command> --help` for usage.",
            file=sys.stderr,
        )
        sys.exit(1)


# Long-running or full-screen commands show the notice their own way; upgrade and doctor report the version.
_OWN_NOTICE = frozenset({"mcp", "serve", "live", "upgrade", "doctor"})


def _print_notice() -> None:
    for line in updates.notice_lines():
        print(line, file=sys.stderr)


def _greet() -> None:
    """Bare `optics`: the full banner on a first run, then a one-line hint for returning users."""
    if is_first_run():
        welcome(first_run=True)
        mark_onboarded()
    else:
        print("Run `optics quickstart` to start a project, or `optics --help` for everything else.")


if __name__ == "__main__":
    main()
