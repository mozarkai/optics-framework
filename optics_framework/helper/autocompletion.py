import os
import sys
from pathlib import Path
from typing import Optional

from rich.prompt import Confirm

from optics_framework.engines.drivers.chrome_bridge.browsers import BROWSER_KEYS
from optics_framework.helper.initialize import available_templates

# Raw string: the `\` line-continuations below must reach the generated script
# verbatim. A normal string would let Python collapse each `\`+newline, emitting
# the `_arguments` calls as one unreadable line.
ZSH_COMPLETION_CONTENT = r"""# Description: Zsh completion script for the Optics CLI tool
local -a _optics_subcommands=(
  'list: List available API methods'
  'configure: Edit a project config.yaml (guided prompts or --edit TUI)'
  'config: Deprecated alias for configure'
  'doctor: Diagnose a project setup (engines, config, tooling)'
  'quickstart: Guided walkthrough to create and configure a first project'
  'dry_run: Run tests in dry-run mode'
  'dry-run: Run tests in dry-run mode'
  'init: Initialize a new project'
  'execute: Execute tests'
  'live: Interactive session against a live target'
  'generate: Generate framework code'
  'chrome: Set up and inspect the Optics Chrome Bridge'
  'setup: Install optional engine backends'
  'serve: Start the optics REST server'
  'mcp: Start the MCP server'
  'upgrade: Upgrade Optics to the newest release'
  'completion: Enable shell completion'
)

# Static or dynamic values
local -a templates=(__OPTICS_TEMPLATES_ZSH__)
local -a runners=("test_runner" "pytest")
local -a frameworks=("pytest" "robot")
local -a transports=("stdio" "http")
# `optics setup --list` indents each installable engine key by two spaces under a
# category header; take only those indented lines so this stays correct no matter
# what the category headers are named.
local -a engines=("${(f)$(optics setup --list 2>/dev/null | awk '/^  / {print $1}')}")

_optics_completions() {
  local state

  _arguments -C \
    '(-)--version[Show the Optics Framework version]' \
    '(-)--help[-h]' \
    '1:command:->cmds' \
    '*::arg:->args'

  case $state in
    cmds)
      _describe 'command' _optics_subcommands
      ;;
    args)
      # The *:: action shifts words so the subcommand is first.
      case $words[1] in
        list|config|completion|quickstart)
          _arguments '--help[-h]'
          ;;

        configure)
          _arguments \
            '*:project_folder:_files -/' \
            '--edit[Launch the full-field Textual editor]' \
            '--help[-h]'
          ;;

        doctor)
          _arguments \
            '*:project_folder:_files -/' \
            '--check[Exit non-zero if any check fails]' \
            '--help[-h]'
          ;;

        live)
          _arguments \
            '*:project_path:_files -/' \
            '--help[-h]'
          ;;

        mcp)
          _arguments \
            '1::action:(install)' \
            '--transport=[Transport]:transport:(${transports[@]})' \
            '--host=[Host address]:host:' \
            '--port=[Port number]:port:' \
            '--toolset=[Tools to offer]:toolset:(core full)' \
            '--help[-h]'
          ;;

        dry_run|dry-run|execute)
          local -a execute_only
          [[ $words[1] == execute ]] && execute_only=(
            '--split[With --on, share the test cases out across the devices]'
            '--repeat=[Run each test case N times]:times:'
          )
          _arguments \
            '1:project_folder:_files -/' \
            '--runner=[Runner]:runner:(${runners[@]})' \
            '--output=[Progress output]:output:(auto tree plain jsonl none)' \
            '--use-printer[Same as --output tree]' \
            '--no-use-printer[Same as --output none]' \
            '*--include=[Run only these test cases]:test case:' \
            '*--exclude=[Skip these test cases]:test case:' \
            '*--on=[Devices of the devices block]:device:' \
            $execute_only \
            '--help[-h]'
          ;;

        init)
          _arguments \
            '1:project_name:' \
            '--name=[Project name (deprecated; use the positional)]' \
            '--path=[Project path]' \
            '--force[Override existing]' \
            "--template=[Template name]:template:(${templates[@]})" \
            '--git-init[Initialize Git]' \
            '--help[-h]'
          ;;

        generate)
          _arguments \
            '1:project_folder:_files -/' \
            '--output=[Output file name]::output_file:_files' \
            '--framework=[Framework]:framework:(${frameworks[@]})' \
            '--keep-secrets[Keep literal secrets in the generated config]' \
            '--on=[Device of the devices block]:device:' \
            '--help[-h]'
          ;;

        setup)
          _arguments \
            "--install=[Engines]:engines:(${engines[@]})" \
            '--list[List all engines]' \
            '--help[-h]'
          ;;

        chrome)
          _arguments \
            '1:action:(setup status default where uninstall)' \
            '--browser=[Browser to set up]:browser:(__OPTICS_CHROME_BROWSERS__)' \
            '--no-wait[Print the steps and exit without waiting]' \
            '--no-open[Do not open the browser]' \
            '--json[Print status as JSON]' \
            '--help[-h]'
          ;;

        serve)
          _arguments \
            '--host=[Host address]:host:' \
            '--port=[Port number]:port:' \
            '--workers=[Number of worker processes]:workers:' \
            '--help[-h]'
          ;;

        *)
          # Unknown subcommand: offer only --help.
          _arguments '--help[-h]'
          ;;
      esac
      ;;

    *)
      # Unexpected state: nothing to complete.
      ;;
  esac
}

compdef _optics_completions optics
"""

BASH_COMPLETION_CONTENT = """#!/bin/bash

# mapfile keeps each candidate one word: no splitting on spaces, no glob expansion.
_optics_words() {
  mapfile -t COMPREPLY < <(compgen -W "$1" -- "$cur")
}

# Files and folders: readline quotes the inserted names instead of letting the shell parse them.
_optics_paths() {
  compopt -o filenames 2>/dev/null
  mapfile -t COMPREPLY < <(compgen "$1" -- "$cur")
}

# Also leaves _optics_selection=1 when the scan ends inside an --include/--exclude/--on list.
_optics_has_project() {
  local i word selection=0 positional=0
  _optics_selection=0
  for ((i=2; i<COMP_CWORD; i++)); do
    word=${COMP_WORDS[i]}
    [[ $positional == 1 ]] && return 0
    case $word in
      --) positional=1; selection=0 ;;
      --runner|--framework|--output|--repeat)
        ((i++))
        [[ ${COMP_WORDS[i]} == = ]] && ((i++))
        selection=0
        ;;
      --include|--exclude|--on)
        # An attached value (Bash splits `--on=pixel` into `--on`, `=`, `pixel`) is the option's
        # only value, so the next word is the project again.
        if [[ ${COMP_WORDS[i+1]} == = ]]; then
          ((i+=2))
          selection=0
        else
          selection=1
        fi
        ;;
      --include=*|--exclude=*|--on=*) selection=0 ;;
      -*) selection=0 ;;
      *) [[ $selection == 0 ]] && return 0 ;;
    esac
  done
  _optics_selection=$selection
  return 1
}

_optics_completions() {
  local cur prev words cword
  _init_completion || return

  local subcommands="list configure config doctor quickstart dry_run dry-run init execute live generate chrome setup serve mcp upgrade completion"

  local template_options="__OPTICS_TEMPLATES_BASH__"
  local runner_options="test_runner pytest"
  # Only the two-space-indented lines are engine keys; category headers are not
  # indented, so this needs no per-header filter.
  local engine_options=$(optics setup --list 2>/dev/null | awk '/^  / {print $1}')

  case ${COMP_CWORD} in
    1)
      _optics_words "$subcommands --version --help -h"
      return 0
      ;;
    *)
      # Beyond the subcommand: handled per-subcommand below.
      ;;
  esac

  case ${COMP_WORDS[1]} in
    list|config|completion|quickstart)
      _optics_words "--help -h"
      ;;

    configure)
      if [[ $cur == -* ]]; then
        _optics_words "--edit -h --help"
      else
        _optics_paths -d
      fi
      ;;

    doctor)
      if [[ $cur == -* ]]; then
        _optics_words "--check -h --help"
      else
        _optics_paths -d
      fi
      ;;

    live)
      _optics_paths -d
      ;;

    mcp)
      if [[ $prev == "--transport" ]]; then
        _optics_words "stdio http"
      elif [[ $prev == "--toolset" ]]; then
        _optics_words "core full"
      else
        _optics_words "install --transport --host --port --toolset -h --help"
      fi
      ;;

    dry_run|dry-run|execute)
      local run_options="--runner --output --use-printer --no-use-printer --include --exclude --on"
      [[ ${COMP_WORDS[1]} == execute ]] && run_options+=" --split --repeat"
      if [[ $prev == "--runner" ]]; then
        _optics_words "$runner_options"
      elif [[ $prev == "--output" ]]; then
        _optics_words "auto tree plain jsonl none"
      elif [[ $prev == "--repeat" ]]; then
        :  # a count: nothing to offer
      elif [[ $cur == -* ]] || _optics_has_project; then
        _optics_words "$run_options -h --help"
      elif [[ $_optics_selection == 0 ]]; then
        _optics_paths -d
      fi
      ;;

    init)
      case $prev in
        --template)
          _optics_words "$template_options"
          ;;
        *)
          _optics_words "--name --path --force --template --git-init -h --help"
          ;;
      esac
      ;;

    generate)
      if [[ $prev == "--framework" ]]; then
        _optics_words "pytest robot"
      elif [[ $prev == "--output" ]]; then
        _optics_paths -f
      elif [[ $cur == -* ]] || _optics_has_project; then
        _optics_words "--framework --output --keep-secrets --on -h --help"
      else
        _optics_paths -d
      fi
      ;;

    setup)
      case $prev in
        --install)
          _optics_words "$engine_options"
          ;;
        *)
          _optics_words "--install --list -h --help"
          ;;
      esac
      ;;

    chrome)
      if [[ $COMP_CWORD -eq 2 ]]; then
        _optics_words "setup status default where uninstall -h --help"
      elif [[ ${COMP_WORDS[2]} == "setup" && $prev == "--browser" ]]; then
        _optics_words "__OPTICS_CHROME_BROWSERS__"
      elif [[ ${COMP_WORDS[2]} == "setup" ]]; then
        _optics_words "--browser --no-wait --no-open -h --help"
      elif [[ ${COMP_WORDS[2]} == "status" ]]; then
        _optics_words "--json -h --help"
      else
        _optics_words "-h --help"
      fi
      ;;

    serve)
      _optics_words "--host --port --workers -h --help"
      ;;

    *)
      # Unknown subcommand: offer only --help.
      _optics_words "-h --help"
      ;;
  esac
}

complete -F _optics_completions optics
"""

def _render(content: str) -> str:
    """Fill template and browser placeholders from their single sources of truth."""
    templates = available_templates()
    zsh_arr = " ".join(f'"{t}"' for t in templates)
    bash_list = " ".join(templates)
    browser_list = " ".join(BROWSER_KEYS)
    return (content
            .replace("__OPTICS_TEMPLATES_ZSH__", zsh_arr)
            .replace("__OPTICS_TEMPLATES_BASH__", bash_list)
            .replace("__OPTICS_CHROME_BROWSERS__", browser_list))


def write_completion_scripts():
    optics_dir = Path.home() / ".optics"
    optics_dir.mkdir(exist_ok=True)
    zsh_path = optics_dir / "optics_completion.zsh"
    bash_path = optics_dir / "optics_completion.sh"
    zsh_path.write_text(_render(ZSH_COMPLETION_CONTENT), encoding="utf-8", newline="\n")
    bash_path.write_text(_render(BASH_COMPLETION_CONTENT), encoding="utf-8", newline="\n")
    return zsh_path, bash_path

def _manual_instruction(rc_file: Path, source_line: str) -> str:
    """The copy-pasteable fallback shown when the rc file is left untouched."""
    return (f"To enable manually, add this line to {rc_file}:\n"
            f"  {source_line.strip()}")


def update_shell_rc(shell: Optional[str] = None):
    """Enable shell autocompletion — with consent.

    The ``~/.optics/optics_completion.*`` scripts are always generated. The
    rc-file mutation itself is gated: with a TTY stdin the user is asked
    before anything is appended, and a decline (or a non-TTY stdin, which
    cannot answer prompts) leaves the rc file untouched and prints the manual
    ``source`` line instead."""
    zsh_path, bash_path = write_completion_scripts()
    home = Path.home()
    if shell is None:
        shell = os.environ.get("SHELL", "")
    if "zsh" in shell:
        rc_file = home / ".zshrc"
        completion_file = zsh_path
        source_line = f"source {completion_file}\n"
    elif "bash" in shell:
        rc_file = home / ".bashrc"
        completion_file = bash_path
        source_line = f"source {completion_file}\n"
    else:
        print("Unsupported shell. Only bash and zsh are supported.")
        return

    # Avoid duplicate source lines
    if rc_file.exists():
        with open(rc_file, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if any(source_line.strip() in line.strip() for line in lines):
            print(f"Autocompletion already enabled in {rc_file}")
            return

    if not sys.stdin.isatty() or not Confirm.ask(
        f"Add autocompletion to {rc_file}?", default=True
    ):
        print(_manual_instruction(rc_file, source_line))
        return

    with open(rc_file, "a", encoding="utf-8") as f:
        f.write(f"\n# Optics CLI autocompletion\n{source_line}")
    print(f"Added autocompletion to {rc_file}. Please restart your shell or run: source {rc_file}")
