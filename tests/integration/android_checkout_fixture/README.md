# Android checkout response fixture

The checkout displays “Order placed successfully” as soon as you tap **Place order**. Its fetch sends a JSON POST to the fixture server. An accepted order returns HTTP 200. A stock rejection returns HTTP 409 under the same banner.

## Run a suite on Android

Start Appium with UiAutomator2 and enable ChromeDriver autodownload, or set `OPTICS_TEST_CHROMEDRIVER` to a ChromeDriver that matches the device browser. Open Chrome once on a disposable emulator and dismiss its first-run prompts. Install the Optics Appium extra in the Python environment running the suite.

```sh
fixture=tests/integration/android_checkout_fixture
serial=emulator-5586

appium server --address 127.0.0.1 --port 4762 \
  --allow-insecure uiautomator2:chromedriver_autodownload
```

In a second terminal, start the fixture. Use the same `fixture` and `serial` values in each terminal.

```sh
export ANDROID_HOME=/path/to/android/sdk
"$fixture/build-apk.sh" /tmp/optics-checkout-apk
adb -s "$serial" install -r /tmp/optics-checkout-apk/checkout.apk
adb -s "$serial" reverse tcp:8762 tcp:8762
python "$fixture/server.py" --port 8762 | tee /tmp/optics-checkout-server.jsonl
```

Run the same suite with either server response. Replace `webview` with `chrome` to exercise the browser. The driver connects to the foreground WebView after a native **Open checkout** tap.

```sh
PYTHONPATH=. python "$fixture/run_checkout.py" webview accepted \
  --serial "$serial" --run accepted --output /tmp/optics-checkout-accepted
PYTHONPATH=. python "$fixture/run_checkout.py" webview rejected \
  --serial "$serial" --run rejected --output /tmp/optics-checkout-rejected
```

Each output directory contains the generated Optics project, the JUnit report, and a screenshot captured immediately before **Wait For Response**. The fixture records requests and actual responses with the same `--run` identifier. The `stale` mode sends a background POST before the tap and completes it after the tap but before the new order. The `delayed` mode holds the new response for four seconds. The `missing` mode returns HTTP 204, which the suite reports as an empty body when the JSON assertion runs.

For the integration test, set `OPTICS_E2E_APPIUM_URL`, `OPTICS_E2E_ANDROID_NETWORK_SERIAL`, and `OPTICS_E2E_ANDROID_NETWORK_APK`. Pytest starts its own HTTP listener, forwards its port, and removes the reverse after the run.

```sh
OPTICS_E2E_APPIUM_URL=http://127.0.0.1:4762 \
OPTICS_E2E_ANDROID_NETWORK_SERIAL="$serial" \
OPTICS_E2E_ANDROID_NETWORK_APK=/tmp/optics-checkout-apk/checkout.apk \
python -m pytest tests/integration/test_appium_network_response.py
```

## Enable capture in your own project

Set `capture_responses: true` in the Appium driver's `capabilities`. The session needs UiAutomator2 routing to ChromeDriver, ChromeDriver's performance log and CDP commands, a matching ChromeDriver binary, and a Chrome tab or a WebView with debugging enabled. Leave `recreateChromeDriverSessions` at its default of `false` so the browser session keeps collecting while Appium runs the native gesture.

Optics arms the foreground target before the action. Run the response-producing action after the browser or WebView appears. Requests made during the WebView's initial load can precede attachment to its DevTools target. Optics uses the same response matcher and JSONPath assertions as Playwright.

For BrowserStack, run the same fixture with a BrowserStack Local tunnel to its HTTP port. Pass `--cloud 'Google Pixel 8'`, `--appium https://hub-cloud.browserstack.com/wd/hub`, `--site` with the fixture's address from the device, and `--tunnel` with the tunnel identifier. Set `BROWSERSTACK_USERNAME` and `BROWSERSTACK_ACCESS_KEY` in the environment. For the WebView suite, pass the hostname or IPv4 address from `--site` as the second argument to `build-apk.sh` before uploading the APK to App Automate. The APK allows cleartext HTTP to the loopback addresses and that exact host. Set the uploaded APK reference in `OPTICS_BS_APP`.

## Hear a native Android receipt

For a local Appium session on a dedicated Android SDK emulator, install the
`appium`, `android_playback` and `faster_whisper` extras. Start the emulator
with a free gRPC port and token authentication. Leave audio enabled.
Use its exact adb serial in the Appium capabilities.

```yaml
driver_sources:
  - appium:
      enabled: true
      url: http://127.0.0.1:4723
      capabilities:
        platformName: Android
        automationName: UiAutomator2
        udid: emulator-5554
        appPackage: org.optics.checkout
        appActivity: .CheckoutActivity
elements_sources:
  - appium_find_element: {enabled: true}
audio_sources:
  - android_playback: {enabled: true}
speech_to_text:
  - faster_whisper: {enabled: true, capabilities: {language: en}}
```

The source reads the emulator's whole output, including notifications, into
the session's rolling recorder. It never opens a host input. Physical phones,
remote sessions and emulators without a local token are unsupported.
Keep the emulator's gRPC port private. Optics discovers the token from
the SDK's running-device files, so never put it in the project.

Start Appium with UiAutomator2 in a separate terminal using
`appium server --address 127.0.0.1 --port 4723`. If reusing the checkout
server above, use port 4762 in the export below instead. Pytest skips the
journey if the server cannot be reached.

Set `ANDROID_HOME` to your SDK and `AVD` to a disposable device name from
`emulator -list-avds`. The test uses the macOS system voice or the Kokoro
extra to generate speech. The first run may download models.

```sh
emulator -avd "$AVD" -port 5554 -grpc 8554 -grpc-use-token -no-snapshot &
export OPTICS_E2E_APPIUM_URL=http://127.0.0.1:4723
export OPTICS_E2E_EMULATOR=emulator-5554 OPTICS_E2E_EMULATOR_AUDIO=1
adb -s "$OPTICS_E2E_EMULATOR" wait-for-device
# Once Android has booted, build with JDK 17, Android platform and build tools 34.
sh tests/integration/android_checkout_fixture/build-apk.sh /tmp/checkout
adb -s "$OPTICS_E2E_EMULATOR" install -r /tmp/checkout/checkout.apk
python -m pytest -rs tests/integration/test_android_playback.py
```

The test puts a temporary WAV in the fixture's files directory. The activity plays it
through Android MediaPlayer when launched with the playReceipt intent extra. Assert Speech must hear “payment” and reject “declined”.
