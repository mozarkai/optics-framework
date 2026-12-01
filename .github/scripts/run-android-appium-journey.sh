#!/usr/bin/env bash
set -euo pipefail

collect_android_logcat() {
  local status=$?
  if [ "$status" -ne 0 ]; then
    adb -s "$OPTICS_E2E_EMULATOR" logcat -d > android-logcat.log 2>&1 || true
  fi
}
trap collect_android_logcat EXIT

echo 'Connected Android devices:'
adb devices -l
if [ "$(adb -s "$OPTICS_E2E_EMULATOR" get-state 2>/dev/null || true)" != 'device' ]; then
  echo "Expected emulator $OPTICS_E2E_EMULATOR is not connected and ready." >&2
  adb devices -l >&2
  exit 1
fi

appium --address 127.0.0.1 --port 4723 \
  --allow-insecure uiautomator2:chromedriver_autodownload > appium.log 2>&1 &
APPIUM_PID=$!
echo "Started Appium (pid $APPIUM_PID); waiting for $OPTICS_E2E_APPIUM_URL/status"
for _ in $(seq 90); do
  if curl --fail --silent "$OPTICS_E2E_APPIUM_URL/status" >/dev/null; then
    break
  fi
  if ! kill -0 "$APPIUM_PID" 2>/dev/null; then
    echo 'Appium exited before its status endpoint became ready.' >&2
    cat appium.log >&2
    exit 1
  fi
  sleep 2
done
if ! curl --fail --silent "$OPTICS_E2E_APPIUM_URL/status"; then
  echo 'Appium status endpoint did not respond within 180 seconds.' >&2
  cat appium.log >&2
  exit 1
fi
echo

for package in com.google.android.apps.messaging com.android.chrome; do
  if ! adb -s "$OPTICS_E2E_EMULATOR" shell pm path "$package"; then
    echo "Failed to query package $package on $OPTICS_E2E_EMULATOR." >&2
    exit 1
  fi
  if ! adb -s "$OPTICS_E2E_EMULATOR" shell pm path "$package" | grep -q '^package:'; then
    echo "Required Android package $package is not installed." >&2
    adb -s "$OPTICS_E2E_EMULATOR" shell pm list packages >&2
    exit 1
  fi
done

poetry run pytest -c pytest.toml --no-cov -q \
  tests/integration/test_appium_app_to_browser.py
