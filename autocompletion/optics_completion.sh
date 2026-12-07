#!/bin/bash

# mapfile keeps each candidate one word: no splitting on spaces, no glob expansion.
_optics_words() {
  mapfile -t COMPREPLY < <(compgen -W "$1" -- "$cur")
}

# Files and folders: readline quotes the inserted names instead of letting the shell parse them.
_optics_paths() {
  compopt -o filenames 2>/dev/null
  mapfile -t COMPREPLY < <(compgen "$1" -- "$cur")
}

_optics_has_project() {
  local i word selection=0 positional=0
  for ((i=2; i<COMP_CWORD; i++)); do
    word=${COMP_WORDS[i]}
    [[ $positional == 1 ]] && return 0
    case $word in
      --) positional=1 ;;
      --runner|--framework|--output)
        ((i++))
        [[ ${COMP_WORDS[i]} == = ]] && ((i++))
        selection=0
        ;;
      --include|--exclude|--on|--include=*|--exclude=*|--on=*) selection=1 ;;
      -*) selection=0 ;;
      *) [[ $selection == 0 ]] && return 0 ;;
    esac
  done
  return 1
}

_optics_completions() {
  local cur prev words cword
  _init_completion || return

  local subcommands="list configure config doctor quickstart dry_run dry-run init execute live generate chrome setup serve mcp upgrade completion"

  local template_options="android android_tv ble_camera ble_usb browser browser_profile electron ios lg_tv mac_cloud mac_local mainframe mobile_web samsung_tv two_browsers windows_cloud"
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
        _optics_words "--check --json -h --help"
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
      else
        _optics_words "--transport --host --port -h --help"
      fi
      ;;

    dry_run|dry-run|execute)
      if [[ $prev == "--runner" ]]; then
        _optics_words "$runner_options"
      elif [[ $prev == "--output" ]]; then
        _optics_words "auto tree plain jsonl none"
      elif [[ $cur == -* ]] || _optics_has_project; then
        _optics_words "--runner --output --use-printer --no-use-printer --include --exclude --on -h --help"
      elif [[ $prev != "--include" && $prev != "--exclude" && $prev != "--on" ]]; then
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
        _optics_words "--framework --output --on -h --help"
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
        _optics_words "chrome chrome-beta chrome-for-testing chromium brave msedge"
      elif [[ ${COMP_WORDS[2]} == "setup" ]]; then
        _optics_words "--browser --no-wait --no-open -h --help"
      elif [[ ${COMP_WORDS[2]} == "status" ]]; then
        _optics_words "--json -h --help"
      else
        _optics_words "-h --help"
      fi
      ;;

    serve)
      _optics_words "--host --port -h --help"
      ;;

    *)
      # Unknown subcommand: offer only --help.
      _optics_words "-h --help"
      ;;
  esac
}

complete -F _optics_completions optics
