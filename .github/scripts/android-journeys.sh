#!/usr/bin/env bash
# Runs the Android journeys on the emulator that android-emulator-runner has booted.
# The action runs each line of its script in its own shell and shuts the emulator
# down after the last one, so everything that needs the device runs here.
set -euo pipefail

serial=$OPTICS_E2E_EMULATOR
out=$RUNNER_TEMP/android
mkdir -p "$out"

adb -s "$serial" logcat -v threadtime > "$out/logcat.txt" 2>&1 < /dev/null &
logcat=$!
trap 'kill "$logcat" 2> /dev/null || true' EXIT

# The API level, target and arch select an image, not its revision or the Messages
# and Chrome builds in it, whose first-run screens the journeys go through.
shopt -s nullglob
{
  echo '| Component | Version |'
  echo '| --- | --- |'
  for props in "$ANDROID_HOME"/system-images/*/*/*/source.properties; do
    image=${props#"$ANDROID_HOME/system-images/"}
    echo "| ${image%/source.properties} | revision $(sed -n 's/^Pkg.Revision=//p' "$props") |"
  done
  echo "| Emulator | revision $(sed -n 's/^Pkg.Revision=//p' "$ANDROID_HOME/emulator/source.properties") |"
  echo "| Build | $(adb -s "$serial" shell getprop ro.build.fingerprint) |"
  for package in com.google.android.apps.messaging com.android.chrome; do
    info=$(adb -s "$serial" shell dumpsys package "$package")
    echo "| $package | $(awk -F= '/versionName=/ { print $2; exit }' <<< "$info") |"
  done
} | tee -a "$GITHUB_STEP_SUMMARY"

# Each journey's SMS shows as a heads-up notification over the top of the screen, with
# the same link text the journey presses in Messages.
adb -s "$serial" shell settings put global heads_up_notifications_enabled 0

timeout --kill-after=30s 15m poetry run pytest -c pytest.toml --no-cov \
  --junitxml="$out/junit.xml" --basetemp="$out/pytest" \
  tests/integration/test_appium_app_to_browser.py
