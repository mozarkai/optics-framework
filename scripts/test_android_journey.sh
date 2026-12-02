#!/usr/bin/env bash
set -euo pipefail

appium --allow-insecure=uiautomator2:chromedriver_autodownload --address 127.0.0.1 --port 4723 >appium.log 2>&1 &
server_pid=$!
trap 'kill "$server_pid" 2>/dev/null || true; wait "$server_pid" || true' EXIT
curl --fail --silent --show-error --retry 20 --retry-connrefused --retry-delay 1 http://127.0.0.1:4723/status

poetry run pytest -c pytest.toml --no-cov -q --basetemp=android-journey-tmp --junitxml=android-journey.xml \
  tests/integration/test_appium_app_to_browser.py::test_app_script_continues_into_chrome_and_back

# The fixture skips on machines without a working emulator.
python - <<'PY'
import xml.etree.ElementTree as ET

cases = ET.parse("android-journey.xml").findall(".//testcase")
if len(cases) != 1 or cases[0].find("skipped") is not None:
    raise SystemExit("Expected one executed Android journey")
PY
