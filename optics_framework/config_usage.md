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
- appium:skipLogcatCapture (Android) and appium:skipLogCapture (iOS): leave these out to use Get Logs. Set to true, they turn off the device log it reads.
- capture_responses: Optional boolean (default `false`). Set `capture_responses: true` in Android `capabilities` to enable `Wait For Response` on Chrome and debuggable WebViews. Off by default because arming switches into the web context and talks to ChromeDriver before each action. Requires UiAutomator2 access to ChromeDriver performance logs and CDP, a matching ChromeDriver binary, and `recreateChromeDriverSessions` left at `false`.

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
- Get Logs reads Chrome's browser log. Chromedriver leaves out console.log and other INFO lines unless the capabilities set `goog:loggingPrefs: {browser: ALL}`.

### Selenium network responses

Set `capabilities.capture_responses: true` on a Selenium driver to use `Wait For Response`
in Chrome, Edge or Firefox; it needs selenium 4.50 or later. It is off by default, as on Appium, because capture reads
responses over WebDriver BiDi and costs every action one more round trip to the WebDriver
server. With it off, `Wait For Response` refuses with E0105 and MCP does not offer it.

### Playwright failure traces

Set `capabilities.trace_on_failure` to `true` on a Playwright driver to keep traces
from failing local `optics execute` runs or local Python SDK sessions. Tracing is
off by default.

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

With the Python SDK (artifacts go under `execution_output_path`, default `execution_output/`), use `with Optics(config) as optics:`.
An exception leaving the block retains the traces, and `optics.run_artifact_paths`
lists the saved files after cleanup. A normal exit or an explicit `optics.quit()`
discards the traces.

### Browsers behind other windows

On macOS, set `capabilities.background: true` on a `playwright`, `selenium` or `chrome`
driver to keep a headed browser behind the windows of the app you use, so you can work
while the run goes on. Optics does not bring a browser window to the front, takes
screenshots through the browser's debugger, and gives the front back when the browser
takes it. The run log says so at the start of the session.

```yaml
driver_sources:
  - playwright:
      enabled: true
      capabilities:
        headless: false
        background: true
```

- `playwright`: Chromium, and an Electron app that `app` names. Optics opens its pages
  behind your windows, and gives the front back when a browser or an app that it starts
  on this Mac, or a window that a page opens, takes it. A browser that Optics reaches
  through `url` also opens its pages behind, with no give-back. A headless browser has
  no window, so the setting changes nothing there; a headed Firefox or WebKit stops the
  session with `E0501`.
- `selenium`: Chrome through a ChromeDriver. Chrome starts in front and a window switch
  brings it to the front for a moment; with a ChromeDriver on this Mac, Optics gives the
  front back after the start, after a window switch and after each action that opens a
  window. A window that a page opens later, on its own, can stay in front. A headless
  Chrome ignores the setting; another browser stops the session with `E0501`.
- `chrome`: your own browser through the Optics extension. Optics does not focus its
  window, and gives the front back after a start that opened the browser and after a
  press that opens a popup. After you update Optics, run `optics chrome setup` and
  reload the extension; an older extension stops the session with `E0501`. The give-back
  starts when the bridge of the older Optics stops, after ten idle minutes.
- On Windows or Linux, a headed browser on this computer stops the session with `E0501`.

### Android Appium failure recordings

Set `capabilities.record_on_failure` to `true` on an Android Appium driver to
save an MP4 when a local `optics execute` run fails. The option is off by default.

```yaml
driver_sources:
  - appium:
      enabled: true
      url: http://127.0.0.1:4723
      capabilities:
        platformName: Android
        automationName: UiAutomator2
        record_on_failure: true
```

Recording starts when Optics creates a session and captures up to its first
three minutes. Attached sessions are excluded. A failed run keeps recordings
in `appium-recordings-*/recording-*.mp4` beneath `execution_output_path`. A
passing run discards them. Recordings can show sensitive screen content, so
review them before sharing or publishing them as CI artifacts.

### chrome
- What it does: Drives your own Chromium browser (Chrome, Chrome Beta, Chrome for Testing, Chromium, Brave, Edge) with your signed-in profiles and tabs through the bundled Optics Chrome Bridge MV3 extension and local Python native messaging host. No Playwright or Node.js install is required. Run `optics chrome setup` once per browser.
```yaml
driver_sources:
  - chrome:
      enabled: true
      capabilities:
        browser: chrome           # chrome | chrome-beta | chrome-for-testing | chromium | brave | msedge (optional)
        profile: Work             # selector from `optics chrome status`; leave out for the default browser
        tab: auto                 # auto (default) | new | active
        auto_launch: true         # launch a closed profile that already has the extension
        auto_setup: true          # bootstrap extension files and native host manifests on first run
        trusted_input: false      # dispatch real CDP mouse input for element presses
        capture_responses: false  # read fetch and XHR responses for Wait For Response
        background: false         # keep the browser behind your windows (macOS)
        allowed_origins:          # optional allowlist of http(s)://host[:port] origins
          - "https://app.example.com"
        element_timeout_ms: 10000
        navigation_timeout_ms: 60000
        action_timeout_ms: 15000
        connect_timeout_ms: 20000
        settle_timeout_ms: 3000

elements_sources:
  - chrome_screen:
      enabled: true
```
- `capabilities.profile`: A selector shown by `optics chrome status` (Chrome profile name, directory, signed-in email, toolbar popup label, or a unique instance-id prefix of at least 6 characters). When set, Optics connects only to that profile and fails with `E0501` or `E0102` rather than falling back to another profile. Leave it out to use the default connected browser (chosen with `optics chrome default` or the toolbar popup).
- `capabilities.browser`: Keeps the run to one browser. `optics chrome status` prints for each profile a selector that names only that profile; when two browsers hold a profile of the same name, set `browser` too. On Windows, Chrome Beta connects as `chrome`, so name its profile with `capabilities.profile`.
- `capabilities.tab`: With `auto` (default), `Launch App <url>` opens a dedicated tab and teardown closes only tabs Optics opened (leaving a blank tab if it is the last tab so the browser stays open); `Launch App` with no URL attaches to the active tab and leaves it open on teardown. `tab: active` with a URL navigates the active tab in place. A `Launch App <url>` whose page does not start to load within `navigation_timeout_ms` fails with `E0401`. Window keywords (`Get Window Titles`, `Switch Window`, `Close Window`) see only tabs owned or attached by the run, and screen reads after `Close And Terminate App` raise `E0106`. Tab locks expire after 60 s of inactivity.
- `capabilities.auto_setup`: On by default. In non-interactive runs (`CI` or `OPTICS_NON_INTERACTIVE=1`), auto-setup writes manifests only when a detected profile already has the extension installed; otherwise the run fails fast with the setup command.
- `capabilities.trusted_input`: Off by default. With it on, element presses use real mouse input through Chrome's debugger, so a press can open a popup (`window.open`) and a page that reads `isTrusted` sees a real click. With it off, a press whose popup Chrome blocks fails with `E0405` and names this setting; the page's handler runs one time only.
- `capabilities.capture_responses`: Off by default. With it on, `Wait For Response` reads the fetch and XHR responses of the run's tab through Chrome's debugger, which stays attached to that tab until the run lets go of it, so Chrome shows its debugging infobar meanwhile. A wait counts only a request that started after the last action, on the tab the run is on once that action is done: after an action moves the run to a popup or another tab, a request counts from then on. `Launch App <url>` opens its tab blank and arms it before the page loads, so the requests the page makes as it loads count. With `allowed_origins`, a request counts only when the page or frame that sent it is on the list, so a tab that leaves the list keeps none of what it sends there. Requests from out-of-process cross-origin iframes (which run in their own debugger target) and server-sent events (`method=EVENT`) are not read. A page Chrome lets no extension debug (such as a `chrome://` page) makes the wait refuse with `E0105` and say why. With it off, `Wait For Response` refuses with `E0105` and MCP does not offer it.
- Debugger input: `Press Keycode`, presses at a point, `Swipe`, `Long Press Element`, `Drag Element`, `Upload File` and `trusted_input` presses use Chrome's debugger, and Chrome shows its debugging infobar while they run. A screenshot reads the size of the page area through the debugger too, so the infobar shows from the first screenshot of a run. `Swipe` scrolls the page the way `Scroll` does for the same direction. A run that used a clipboard keyword empties the clipboard when it ends. `Upload File` presses the element with the file chooser held back and gives the files to the field that the press opens: a file field, its label, a button that opens one or a button under a transparent file field, also in a shadow root or an iframe. `Drag Element` needs its element and its target in the viewport together.
- `capabilities.allowed_origins`: Optional list of exact `http://host[:port]` or `https://host[:port]` origins. When set, both the driver and the extension refuse navigations, redirects, and actions on any tab whose origin is not in the list (`E0401`); teardown still closes or hands back the tab.
- Environment variables: `OPTICS_NON_INTERACTIVE` (disable interactive setup guides, browser launches during setup, and clipboard writes), `OPTICS_CHROME_BRIDGE_HOME` (override state directory, default `$OPTICS_HOME/chrome-bridge`), `OPTICS_CHROME_BRIDGE_SOCKET` (override Unix socket path on macOS/Linux), `OPTICS_CHROME_BRIDGE_ENDPOINT` (force authenticated loopback TCP using a `broker.json` path; default on Windows), and `OPTICS_CHROME_BRIDGE_HOST_DIR` (write native host manifests to one directory and skip Windows HKCU registry writes).
- Remote sessions and local security: `optics serve` and HTTP `optics mcp` refuse the `chrome` driver (`E0501`). Locally, any process running as the same OS user can reach the Optics Chrome Bridge broker (Unix socket `0600` inside a `0700` directory on macOS/Linux, or loopback TCP authenticated with the `0600` token in `broker.json` on Windows) and drive any browser profile where the extension is enabled. The extension shows a toolbar badge while connected (`ON`), while a command runs (`RUN`), and when paused (`OFF`); the toolbar popup includes an "Allow Optics to control this profile" toggle that blocks all automation RPCs (`control_disabled` -> `E0102`/`E0106`) without uninstalling the extension.
- `Set Network`, `Mock Response` and `Use Virtual Authenticator` keep Chrome's debugger attached to the run's tabs, so Chrome shows its debugging infobar, until `Set Network online`, `Clear Mocks` or the end of the session. They do not reach a frame from another site, a service worker or a web worker (a web worker's requests are mocked). A run that ends puts its tabs back as they were; after a run that was killed, press Cancel on the infobar of a tab it left offline.
- Migrating from `playwright` `capabilities.profile`: `playwright` `capabilities.profile` was removed and raises `E0501` when the driver starts. Set `enabled: false` on `playwright` and each `playwright_*` element source, enable `chrome` (moving `channel` to `capabilities.browser`) and `chrome_screen`, run `optics chrome setup`, and set `capabilities.profile` to a selector from `optics chrome status` (old profile values do not carry over automatically). Compared to Playwright, the `chrome` driver runs `Wait For Response` only with `capabilities.capture_responses: true` and does not run `Wait For Download` yet (and `Swipe` scrolls by mouse wheel, so swipe up scrolls down).

### ble
- What it does: Drives a phone, tablet, computer or TV through an ESP32 board on USB that pairs with it over Bluetooth as a keyboard, pointer and touch screen. Flash the board once with `airhand setup`.
```yaml
driver_sources:
  - ble:
      enabled: false  # Set to true when needed
      capabilities:
        serial: "0001"                # the board's USB serial number from airhand list, or use port; leave both out for the only board
        platform: android             # android | ios
        frame: {width: 1080, height: 2340}
```
- Remote sessions: `optics serve` and an HTTP `optics mcp` open only a board whose `serial` the server lists in `OPTICS_BLE_SERIALS` (comma-separated), because any CP210x or CH340 device looks like a board.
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
- What it does: Reads the screen of a phone on USB, for a `ble` (or any other) project that has no native driver screen source. It only takes screenshots: taps still go through the driver, and elements come from OCR and template matching.
- Android: `adb exec-out screencap -p`, with USB debugging on. iOS: `xcrun devicectl device capture screenshot`, on a Mac with Xcode, the phone in Developer Mode and trusting the Mac.
- `capabilities.serial`: the Android serial or iOS UDID; leave it out when one USB phone is attached.
- `capabilities.platform`: `android` or `ios`; taken from the driver when left out.
- `capabilities.log_package`: optional Android application ID (for example `com.example.checkout`) to restrict `Get Logs` to that app's exclusive Android UID.
- **Android `Get Logs` over USB**: enabled automatically for local Android `usb_screenshot` sessions when the driver does not already provide its own logs. Without `log_package`, the first `Get Logs` call pins the attached USB ADB transport (`-t <transport_id>`) and reads the newest 2,000 binary `main` and `crash` records, then polls incrementally. With `log_package`, setup immediately verifies the pinned USB transport, current Android user, APK install, and exclusive UID, excludes pre-session records, and filters every binary Logcat record by kernel-recorded writer UID (covering restarts and secondary processes under that UID; shared UIDs, network/non-USB transports, and ambiguous devices are refused). Secrets are masked, device buffers stay intact, and each poll enforces an 8 MiB read cap plus 5-second host and device deadlines with a 1-second replay overlap. Camera-only BLE sessions (without `usb_screenshot`) still return `E0105`.
- The `ble` `frame` must equal the screenshot size; `optics doctor` checks it.
- A remote `optics serve` or HTTP MCP caller cannot use `usb_screenshot` or USB logs (`E0501`).
- Tips: a screen that blocks screenshots (Android `FLAG_SECURE`) comes back black and fails with `E0303`, so use a webcam for those apps. Some apps refuse to run while USB debugging is on. An iOS screenshot takes 1 to 2.5 s. If multiple phones are paired or attached, set both `ble.capabilities.host` and `usb_screenshot.capabilities.serial` to confirm they name the same physical phone.
```yaml
elements_sources:
  - usb_screenshot:
      enabled: true
      capabilities:
        serial: "YOUR_ADB_SERIAL"       # optional when one USB phone is attached
        log_package: com.example.app    # optional: strict exclusive-UID app scoping
```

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

### chrome_screen
- What it does: Locates web elements (`css=`, `xpath=`, `id=`, `testid=`, `role=`, `text=`, `label=`, `placeholder=`, `alt=`, `title=`) in the page and in its iframes, captures screenshots, and reads page sources and interactive elements through the `chrome` driver. The page source and the interactive elements list hold the page and its iframes; a row inside an iframe has a `frame=<iframe> >> <element>` locator.
```yaml
elements_sources:
  - chrome_screen:
      enabled: true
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
### ocr_while_waiting
- What it does: While a web find-element lookup waits for a text, reads the screen with a local OCR engine and acts on a hit once the text is still in place on a new screenshot. Text only OCR can see (a canvas, an image) is then found in about a second instead of after `element_timeout_ms`. With it on, OCR-visible text wins over a page element that appears after about the first second. On by default; set to `false` to turn off. Cloud OCR engines are never read early.
```bash
ocr_while_waiting: true  # on by default; set to false to turn off
```

### strict_xpath_match
- What it does: On Appium, an XPath locator never matches another label: `@content-desc="Payment"` does not find "Payment to", and an id shared by two rows does not stand in for the text of one. By default it still finds the same label written with other capitals, spacing, quotes or closing punctuation (`@text="Sign In"` finds "Sign in"), and the same `resource-id` in another build of the app. With this on, it must match as written. Text and OCR locators keep their loose matching. `strict_element_match: true` makes every locator exact, XPath included. Off by default. To recover from a label that changed, use `ai_self_heal`, which reports the locator it used instead.
```bash
strict_xpath_match: true
```

### fallbacks_while_waiting
- What it does: When an element has more than one value (`Element_ID`, `Element_ID_2`, ...), a lookup that waits in the app (Playwright, Selenium, Chrome) stops waiting for a value once a value after it is on the screen, and the step goes on to that value. A stale first locator then costs about one look instead of `element_timeout_ms`. When the later value cannot take the action either, the step tries every value again with its whole wait. A step with an area of interest waits for each value as before. On by default; set to `false` to wait for each value in turn.
```bash
fallbacks_while_waiting: true  # on by default; set to false to turn off
```

### decision_models
- What it does: Gives a feature that makes a closed choice its own model, such as a small, fast one. `recording_cleanup` keeps the steps that a self-heal or an `optics live` instruction needs. Each feature's `engine` must be an enabled `llm_models` entry; `model` replaces that entry's model for this feature only. Before the model sees anything, Optics masks the value of a secret-named variable (4 or more characters), a URL password, a secret-named query value and an `@:` value; any other text, such as a password written in an instruction, reaches it as typed. When the model fails, times out, or has made its `max_decisions` and the situation is new, `recording_cleanup` keeps every step that passed (a repeated situation still gets its earlier answer); it does not ask the main LLM. Without this block, the main LLM cleans up the recording.
- `popup_handling` handles a popup that no popup rule matches; it needs no rule and no `ai_self_heal`. When a step does not find its element, the model gets the step, the texts on the screen and the controls that could close a popup, and picks one: Optics uses it and tries the step again, at most twice in one step. When nothing closes the popup safely, the step fails with `E0206` and the model's reason. When there is no popup, the step goes on as without the model. Popup rules are always tried first, so write a rule for a popup where the choice matters, such as a permission, and `sensitive: true` for one that nothing may press. The model reads text only, so it cannot see a popup that is one image. Each choice is in the run's popup events, with the model that made it and its reason. It is asked once for each failed lookup on a new screen, and not again in a step where it saw no popup, so a suite that often checks for absent elements uses more of `max_decisions`.
- `optics serve` and MCP: send the same block in the session start request. The engine is the session's `llm_provider`.
```bash
decision_models:
  timeout_s: 10            # per decision
  max_decisions: 50        # per feature and session; a repeated situation reuses its answer
  max_context_chars: 20000 # the recording is cut to this; the question and the steps to choose from are not
  features:
    recording_cleanup:
      engine: gemini
      model: gemini-2.5-flash
    popup_handling:
      engine: gemini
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
- lease: Optional (`provider`, `count` default `1`, `wait_s` default `600`, optional `api` URL). Leases cloud devices (such as `provider: browserstack`) during `optics execute --on`; requires one enabled driver with the provider's hub `url`, of the drivers that provider serves: `appium` for `browserstack`. A provider written to lease browser sessions from a Selenium Grid or browser cloud can also serve `selenium`; the pool then ends the Selenium session a killed device left open.
- values: Text that only this device reads as `${name}`. Put a number in quotes (`"0123"`), because YAML reads `0123` as the number 83.
- Own hardware: Two devices cannot use the same phone, dongle, camera, or browser profile. Set a different `udid` (appium), `serial` or `port` (ble), `serial` (usb_screenshot), `camera_index` or `url` (camera_screenshot), or `profile` (chrome; one profile name in two browsers is two profiles when each entry sets its `browser`) for each device. An Appium phone can leave out its `udid`: then its server or device farm picks the phone.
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
