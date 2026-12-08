# How to use a config.yaml

## Driver Sources
Driver sources define the automation frameworks used to control devices or browsers.
### appium
**Mobile app testing (Android or iOS)**
```bash
driver_sources:
  - appium:
      enabled: true  #Set to false to disable
      url: "https://your-appium-server.com/wd/hub"
      capabilities:
            {
            automationName: UiAutomator2
            deviceName: emulator-5554
            platformName: Android
            }
```
### Key settings to update:

- platformVersion: Your Android/iOS version
- deviceName: Your device name
- udid: Your device's unique identifier (find with adb devices)
- url: Your Appium server address (usually localhost)

### selenium
**Web application testing**
```bash
driver_sources:
  - selenium:
      enabled: false  #Set to true to enable
      url: "http://localhost:4444/wd/hub"
      capabilities:
        {
        browserName: chrome
        browserURL: <website name>
        }
```

### Playwright failure traces

Set `capabilities.trace_on_failure` to `true` on a Playwright driver to keep traces
from failing local `optics execute` runs. Tracing is off by default.

```yaml
driver_sources:
  - playwright:
      enabled: true
      capabilities:
        headless: true
        trace_on_failure: true
```

A failed run writes `playwright-traces-*/trace.zip` under its execution output
directory. A run that opens multiple browser contexts can leave several ZIPs.
Open one locally with `playwright show-trace path/to/trace.zip`. Successful
runs discard traces. Archives can contain screenshots, page contents, and
network data, so review them before sharing or uploading them as CI artifacts.

### ble
- What it does: Drives a phone through a USB HID dongle that pairs with it over Bluetooth as a keyboard and pointer.
```yaml
driver_sources:
  - ble:
      enabled: false  # Set to true when needed
      capabilities:
        serial: "3F9A21C0"            # the dongle's USB serial number, or use port
        platform: android             # android | ios
        frame: {width: 1080, height: 2340}
```
## Element Sources
Element sources define methods for locating and capturing UI elements.

### appium_find_element
- What it does: Locates elements using Appium's element finding strategies.
```bash
elements_sources:
  - appium_find_element:
      enabled: true
      url: null
      capabilities: {}
```

### appium_page_source
- What it does: Retrieves the entire XML page source from Appium.
```bash
elements_sources:
  - appium_page_source:
      enabled: true
      url: null
      capabilities: {}
```

### appium_web
- What it does: Finds `css=` and DOM XPath locators in a mobile browser or debuggable WebView on Android and iOS, then acts natively.
```bash
elements_sources:
  - appium_web:
      enabled: true
```

### appium_screenshot
- What it does: Captures screenshots through Appium.
```bash
elements_sources:
  - appium_screenshot:
      enabled: true
      url: null
      capabilities: {}
```

### camera_screenshot
- What it does: Captures images from a physical webcam, a raw-TCP screenshot server, or an HTTP screenshot endpoint.
- `capabilities.url`: `ip:port` (raw TCP, unchanged) or an `http://` / `https://` URL (HTTP GET).
- `capabilities.token`: bearer token sent as `Authorization: Bearer <token>` to an HTTP url (never logged; redirects are not followed).
- `capabilities.camera_index`: local webcam index (used instead of `url`).
- Env fallback, only when neither `url` nor `camera_index` is set: `WEBCAM_SCREENSHOT_URL` (+ `WEBCAM_SCREENSHOT_TOKEN`), else `WEBCAM_SCREENSHOT_TCP_PORT` (raw TCP to `127.0.0.1:<port>`). `WEBCAM_SCREENSHOT_TOKEN` goes only to `WEBCAM_SCREENSHOT_URL`; for a `url` in config, set `token: ${WEBCAM_SCREENSHOT_TOKEN}`. Explicit config always wins over env.
```bash
elements_sources:
  - camera_screenshot:
      enabled: true
      url: null
      capabilities:
        url: http://127.0.0.1:8080/screenshot
        token: <bearer-token>
```

### usb_screenshot
- What it does: Reads the screen of a phone on USB, for a `ble` project that has no webcam. It only takes screenshots: taps still go through the dongle, and elements come from OCR and template matching.
- Android: `adb exec-out screencap -p`, with USB debugging on. iOS: `xcrun devicectl device capture screenshot`, on a Mac with Xcode, the phone in Developer Mode and trusting the Mac.
- `capabilities.serial`: the Android serial or iOS UDID; leave it out when one phone is attached.
- `capabilities.platform`: `android` or `ios`; taken from the `ble` driver when left out.
- The `ble` `frame` must equal the screenshot size; `optics doctor` checks it.
- A remote `optics serve` or HTTP MCP caller cannot use it.
- Tips: a screen that blocks screenshots (Android `FLAG_SECURE`) comes back black and fails with `E0303`, so use a webcam for those apps. Some apps refuse to run while USB debugging is on. An iOS screenshot takes 1 to 2.5 s.
```bash
elements_sources:
  - usb_screenshot:
      enabled: true
```

#### Android application logs with BLE

On the machine driving the phone, enable USB debugging and authorize ADB. Confirm that
`adb devices -l` shows the intended phone as `device` with a transport ID. Use one
BLE driver and one USB screenshot source. Point `host` at the paired phone
by Bluetooth address or unique name, `usb_screenshot.capabilities.serial` at its ADB
serial, and `app_logs.package` at the installed Android application ID.

```yaml
driver_sources:
  - ble:
      enabled: true
      capabilities:
        platform: android
        host: "QA Pixel"
        frame: {width: 1080, height: 2400}
        app_logs:
          package: com.example.checkout
elements_sources:
  - usb_screenshot:
      enabled: true
      capabilities:
        serial: "YOUR_ADB_SERIAL"
```

The operator must verify that the Bluetooth host and the USB serial refer to the same
phone. BLE HID cannot determine its USB identity. Optics binds screenshots and logs to
the selected ADB transport for the session. Ambiguous, offline, or non-USB transports
are refused. If ADB omits the `usb:` path, `adb -d get-serialno` must identify the
selected serial as the only USB phone. If the phone reconnects or the app installation
or Android user changes, start a new session.

After reproducing the failure, run `Get Logs` with the usual `level`, `contains`,
`max_lines` and `since_last_call` options. In a local `optics mcp` stdio session pass
the same driver capabilities and screenshot source to `start_session` and use
`run_keyword` with `keyword: get_logs`. REST and HTTP MCP refuse this capability
even when other local reads are enabled. Without `app_logs`, including camera-only
BLE sessions, `Get Logs` returns `E0105`.

The reader uses Android's recorded writer UID for the selected package in the current
user. Ordinary restarts and secondary processes under that UID are included. Android
system messages, isolated processes, and other UIDs are excluded. Packages with shared
UIDs are refused. ADB polls the existing `main` and `crash` buffers starting at session
creation and leaves them intact. Device buffer rotation can remove unread history.
Optics keeps its newest 2,000 records. Each poll allows up to 8 MiB of Logcat data and
five seconds of ADB time, with a device-side timeout as well. Each poll checks a one-second overlap for entries that arrive
out of order. A poll error leaves the last successful cursor intact.

### selenium_find_element
- What it does: Locates web elements using Selenium strategies.
```bash
elements_sources:
  - selenium_find_element:
      enabled: false
      capabilities: {}
```

### selenium_screenshot
- What it does: Captures browser screenshots via Selenium.
```bash
elements_sources:
  - selenium_screenshot:
      enabled: false
      capabilities: {}
```
## Text Detection
Text detection engines extract text from images or screenshots.

### easyocr
- What it does: Uses EasyOCR library for optical character recognition.
```bash
text_detection:
  - easyocr:
      enabled: true
      url: null
      capabilities: {}
```
**Download easyocr to use this**
```bash
pip install easyocr
```

### pytesseract
- What it does: Uses Tesseract OCR engine for text recognition.
```bash
text_detection:
  - pytesseract:
      enabled: false
      url: null
      capabilities: {}
```
**Download pytesseract to use this**
```bash
pip install pytesseract
```

### google_vision
- What it does: Uses Google Cloud Vision API for text detection.
```bash
text_detection:
  - google_vision:
      enabled: false
      url: null
      capabilities: {}
```

### remote_ocr
- What it does: Connects to a remote Optical Image Recognition (OIR) service for advanced visual element detection.
```bash
text_detection:
  - remote_oir:
      enabled: false
      url: "https://your-oir-service.com/api/recognize"
      capabilities:{}
```

## Image Detection
Image detection methods for visual element recognition.

### templatematch
- What it does: Finds images within screenshots using template matching (OpenCV). A template cut on one device also matches on screens 20% smaller or 25% larger; set `scale_range` to change that range.
```bash
image_detection:
  - templatematch:
      enabled: true
      url: null
      capabilities:
        scale_range: [0.8, 1.25]
```

### remote_oir
- What it does: Connects to a remote Optical Character Recognition (OCR) service for text extraction.
```bash
text_detection:
  - remote_ocr:
      enabled: false
      url: "https://your-ocr-service.com/api/extract"
      capabilities: {}
```

## Logging Configuration

### log_level
- What it does: Sets the verbosity of log messages.
1. DEBUG: Troubleshooting test failures, development
2. INFO: Normal test execution
3. WARNING: Only warnings and errors
4. ERROR: Only errors
5. CRITICAL: Only critical failures

```bash
log_level: DEBUG
```

### file_log
- What it does: Enables writing logs to a file.
```bash
file_log: true
log_path: "./logs/test_execution.log"  #Optional
```

### console
- What it does: Enables/disables console log output.
```bash
console: true
```

### json_log
- What it does: Outputs logs in JSON format.
```bash
json_log: true
json_path: "./logs/test_logs.json"
```

## Execution Settings
### halt_duration
- What it does: Pause duration (in seconds) between actions.
```bash
halt_duration: 0.1  # 100ms pause between actions
```

### ocr_while_waiting
- What it does: While a web find-element lookup waits for a text, reads the screen with a local OCR engine and acts on a hit once the text is still in place on a new screenshot. Text only OCR can see (a canvas, an image) is then found in about a second instead of after `element_timeout_ms`. With it on, OCR-visible text wins over a page element that appears after about the first second. On by default; set to `false` to turn off. Cloud OCR engines are never read early.
```bash
ocr_while_waiting: true  # on by default; set to false to turn off
```

### project_path
- What it does: Root directory for test project files.
```bash
project_path: "./tests"
```

## Devices
- What it does: Lets one test case use several devices. Each entry of the `devices` block is one device. Its key is a name that you choose (letters, digits, `-` and `_`).
```bash
elements_sources:
  - playwright_find_element:
      enabled: true

devices:
  first:
    driver_sources:
      - playwright:
          enabled: true
          capabilities:
            browser: chromium
    values:
      topic: Appium
  second:
    driver_sources:
      - playwright:
          enabled: true
          capabilities:
            browser: chromium
    values:
      topic: Selenium
```
### Key settings to update:

- Device name: Starts with a letter or a digit. Two names cannot differ only by case or by a `-`.
- driver_sources: Each device needs its own enabled driver. Do not enable a driver at the top level when the file has a `devices` block.
- elements_sources, text_detection, image_detection, llm_models, permissions: Optional. A device that does not set one of these uses the top-level setting.
- lease: Optional (`provider`, `count` default `1`, `wait_s` default `600`, optional `api` URL). Leases cloud devices (such as `provider: browserstack`) during `optics execute --on`; requires one enabled `appium` driver with the provider's hub `url`.
- values: Text that only this device reads as `${name}`. Put a number in quotes (`"0123"`), because YAML reads `0123` as the number 83.
- Own hardware: Two devices cannot use the same phone, dongle or camera. Set a different `udid` (appium), `serial` or `port` (ble), `serial` (usb_screenshot), or `camera_index` or `url` (camera_screenshot) for each device. An Appium phone can leave out its `udid`: then its server or device farm picks the phone.
- $from: `devices: {$from: $RUN_DEVICES}` takes the devices from an environment variable that holds a JSON object of device entries. An entry in the file replaces the one of the same name (ignoring case and `-`). The JSON gives each entry as it is: write full paths in it, not `./` paths. `$from` is resolved only when reading `config.yaml` (`optics execute`, `optics dry_run`, `optics live`, `optics doctor`); `optics generate`, the Python/Robot `Optics` SDK, and `optics serve`/MCP refuse `$from`.

### Pool runs, repeats, and builder
- `optics execute <folder> --on <devices...>`: Runs the suite on each selected device in parallel (one process per device) with a combined `junit_output.xml` and `report.html`. Add `--split` to distribute test cases across the devices, or `--repeat N` to repeat each selected test case `N` times and write `flaky.json` with likely causes.
- `Wait For Devices` and `Check Across Devices`: Synchronize and assert across parallel `--on` pool devices (`--repeat` cannot be combined with these keywords, and multi-device runs outside `--on` refuse them).
- `optics serve` exposes `GET /builder` (an interactive page for picking elements, running steps, and saving edits via `POST /v1/project/edits`) and `POST /v1/sessions/{id}/locators` (measures candidate locators across screen changes).

### Device of each step
The `device` column of `test_cases.csv` sets the device that runs each step. Each step must name a device of the block.
```bash
test_case,test_step,device
Two Readers,Search My Topic,first
Two Readers,Search My Topic,second
```
In a YAML test case, write the step as `- Search My Topic: first`.

All devices share one store. A value that one device keeps with `store_as=name` is `${name}` on each device. A step cannot store a name that is a value of a device.

### Devices that wait
While one device runs its steps, the other devices wait. A device server can end a session that gets no command, so Optics sends a small command to each device that waits.

- OPTICS_DEVICE_IDLE_S: Environment variable. Time in seconds without a command before Optics sends one to a device that waits (default 240, `0` to send none).
- OPTICS_SERVE_CLIENT_IDLE_S: Environment variable, for `optics serve` only. When the client of a start call with a `devices` block sends no request for this time in seconds (default 900, `0` for no limit), Optics stops these commands, so the device server can take the devices back. The next request of the client starts them again.

## Best Practices ✅
- Enable only what you need: Disabled sources reduce overhead
- Use appropriate OCR: EasyOCR for accuracy, Pytesseract for speed
- Use DEBUG logging: Only during development, not in production
- Keep in mind config is priority based
