# Optics project format

An optics test project is a folder of CSV files plus a `config.yaml` that
`optics execute <folder>` runs. Write one from the steps you ran in this session.
The MCP has no save or record tool. The `optics://session/{id}/steps` resource
gives you the rows to start from, also after the session ended: a stdio server keeps
them for 7 days, an HTTP server for its 64 latest ended sessions until it stops.

## Layout
    <project>/
      config.yaml                 # driver + element sources
      test_cases/test_cases.csv   # which modules each test case runs, in order
      modules/modules.csv         # the keyword steps of each module
      test_data/elements.csv      # named locators / variables

## test_cases/test_cases.csv  — columns: test_case,test_step
One row per (test case, module) in run order; `test_step` holds a MODULE name
(not a keyword).
    test_case,test_step
    Set Alarm,Open Clock
    Set Alarm,Create Alarm

A project for several devices adds a `device` column: each row names the device
of the `devices` block of config.yaml that runs the module.
    test_case,test_step,device
    Book Ride,Sign In,rider
    Book Ride,Accept Ride,driver

## modules/modules.csv  — columns: module_name,module_step,param_1,param_2,...
One row per step. `module_step` is a keyword's display name (Title Case of the
tool/keyword name: `press_element` -> "Press Element"; full catalog at the
`optics://keywords` resource). Params are positional; an optional keyword arg is
written `name=value` (e.g. `index=2`). A locator such as `text=Save` stays one
positional value.
    module_name,module_step,param_1,param_2
    Open Clock,Launch App
    Create Alarm,Press Element,${add_alarm}
    Create Alarm,Enter Text,${hour_field},${time}

## test_data/elements.csv  — columns: Element_Name,Element_ID
Maps a name to a locator OR a value; steps reference it as `${Element_Name}`.
This is also how you parameterize a suite: put the run-specific value here and
reference it, so "set alarm to 22:00" becomes a reusable `${time}`. A cell that is
exactly `${Name}` tries each of the element's values in order; `${name}` inside a
longer value is replaced by its first value (`Hello ${name}`). Write `$${` for a
literal `${`.
    Element_Name,Element_ID
    add_alarm,//*[@content-desc="Add alarm"]
    hour_field,text=Hour
    time,22:00

Give an element more than one value when you can: the runner tries them in
order. Put a locator that matches only that element first and the visible label
last. Every value must match that same element: on the web, the wait for a value
ends as soon as a later one is on the screen, so a stale first locator costs no
wait:
    Element_Name,Element_ID,Element_ID_2
    password_field,[data-test="password"],Password
    login_button,[data-test="login-button"],Login

Web element values understand `xpath=`, `css=`, `text=`, `label=`,
`placeholder=`, `alt=`, `title=`, `role=button[name="Sign in"]`,
`data-testid=...` (or `testid=`), `loc=css:`/`loc=role:`/`loc=href:`,
`#id`/`.class` CSS, `css=li >> nth=-1` for the last match, and plain visible
text (also matched as a label, placeholder, or button or link name). Quotes ask
for the whole text: `text="Save"` does not match "Save changes", while
`text=Save` does. A YAML module step removes the quotes from a value, so put a
quoted locator in the elements file. An exact match wins over a partial one; when several elements match, the
first visible one is used, so pick another with `index=2` or a `loc`. Enter Text
and Clear Element Text on a caption type into the field it names when only one
field fits; a text field's own `loc` (its `act` is `input`) is the surest locator.

## Secrets
A value that starts with `@:` (`pin,@:4321`) is typed without the prefix and shown
as `****` in logs and reports. To keep a secret out of the files, read it from the
environment: `Read Data,${pin},ENV:LOGIN_PIN`. Values that Read Data or
`store_as=` set under a name with a word such as `pin`, `password`, `otp`, `token`
or `key` are masked too.

## Choosing keywords
- `Assert Presence` and `Assert Equality` fail the step when the check does not hold.
  `Validate Screen` never fails a step: it only returns whether the check held.
- `Assert Text,${price_label},9.99` fails the step unless the element shows that
  text (or a field holds that value) within the timeout (default 10 s).
- `Enter Text Direct` types into whatever has focus at once. Prefer `Enter Text`
  with the field's locator; on the web it waits until the field accepts input.
- `Is Element` checks `visible`, `invisible`, `enabled`, `disabled`, `checked` and
  `unchecked`.
- Add `store_as=name` to a keyword that returns a value to keep it for later
  steps as `${name}`: `Get Text,${state_field},store_as=state`. Get Text returns
  a text field's value.
- With Playwright, `Press Keycode` takes a key name: `Press Keycode,ControlOrMeta+A`
  selects all and `Press Keycode,Backspace` deletes.
- On a desktop app, `Press Keycode` takes a chord: `Press Keycode,cmd+n` (macOS),
  `Press Keycode,ctrl+s` (Windows, Linux), `Press Keycode,Escape`.

## config.yaml  — driver + element sources
`elements_sources` for a driver are `{driver}_find_element`,
`{driver}_page_source`, `{driver}_screenshot`. appium is only an example here —
selenium and playwright follow the same shape. appium adds `appium_web` for `css=`
and DOM XPath locators in mobile browsers and debuggable WebViews.
    driver_sources:
      - appium:            # or selenium / playwright / ...
          enabled: true
          url: "<driver server url>"
          capabilities: {}   # e.g. platformName, deviceName/udid for appium
    elements_sources:
      - appium_find_element: { enabled: true }
      - appium_page_source: { enabled: true }
      - appium_web: { enabled: true }
      - appium_screenshot: { enabled: true }

A website, run in a local browser:
    driver_sources:
      - playwright:
          enabled: true
          capabilities:
            browser: chromium        # or firefox / webkit
            headless: false          # true for CI
    elements_sources:
      - playwright_find_element: { enabled: true }
      - playwright_page_source: { enabled: true }
      - playwright_screenshot: { enabled: true }

and the first module step opens the site: `Open Site,Launch App,https://...`.
On macOS, `background: true` in `capabilities` keeps a headed browser behind the
user's windows (`playwright` with Chromium or an Electron app, `selenium` with Chrome, `chrome`).

A desktop app (macOS, Windows, Linux) through Appium and appium-xa11y-driver,
which runs on the machine that shows the app. Install it there with
`appium driver install --source=npm appium-xa11y-driver`. `app` is an `.app` path or bundle
id on macOS and an executable elsewhere; `appName` attaches to a running app
instead. Locators are XPath over the role tags (`//button[@name="Save"]`),
`@id` or visible text. On macOS, `background: true` keeps the app behind other
windows and leaves the pointer alone, so a person can use the Mac during the run.
The start of the session says so; a driver that does not say it keeps the app in front.
    driver_sources:
      - appium:
          enabled: true
          url: "http://127.0.0.1:4723"
          capabilities:
            platformName: Mac          # or Windows / Linux
            automationName: Xa11y
            app: com.apple.TextEdit
    elements_sources:
      - appium_find_element: { enabled: true }
      - appium_page_source: { enabled: true }
      - appium_screenshot: { enabled: true }

A website on a remote browser grid: add its endpoint as `url`, with the
provider's options in the query, plus any auth `headers`. Leave `protocol` at
its default (`cdp`) unless the provider documents Playwright's `connect`
(a Playwright server); a `/playwright` path alone does not mean that. Write secrets as
`${ENV_VAR}` references, never literal values; `optics execute` reads them from
the environment.
    driver_sources:
      - playwright:
          enabled: true
          url: "wss://<grid>/<path>?<provider options>"
          capabilities:
            protocol: cdp
            headers:
              Authorization: Bearer ${GRID_TOKEN}

## The user's own browser (chrome)
The user's own signed-in Chrome, Brave or Edge uses `driver_sources: chrome` and `elements_sources: chrome_screen` (`capabilities: {profile, browser, tab}`, where `profile` is a row's `selector` from `optics://browser-profiles`); the user runs `optics chrome setup` once.

## Mainframe (TN3270)
Mainframe 3270 terminals use `driver_sources: tn3270` and `elements_sources: tn3270_screen` (`url: "tn3270://host:port"` or `"tn3270s://host:port"`, with `capabilities: {model, codepage, lu_name}`).
Supported locators: `field=<caption_or_label>`, `label=<label>`, `pos=row,col`, `region=r1,c1,r2,c2`, `value=<text>`, `key=<Exit|PF3>`, `//field[...]`, and `//key[...]`. Non-display password fields are masked from XML, CRT screenshots, and `region=`/`value=` reads. Popup rules support `action: {type: key, target: ENTER}`.

## Control flow & data (author these into modules; the runner executes them)
A module step is any keyword from the `optics://keywords` catalog — including the
control-flow/data keywords that only run under the CSV runner, not as a live
tool: `Run Loop`, `Condition`, `Execute Module`, `Evaluate`, `Date Evaluate`,
`Read Data`, `Invoke Api`. Use them when a suite needs loops, branching, computed
values, or API calls (e.g. a picker's read-current -> compute -> repeat pattern
becomes an `Evaluate` + `Run Loop`). Live, you drive that logic yourself by
calling the primitive keyword tools in the loop/branch you decide; you only need
these keywords when authoring a suite to run headless via `optics execute`.

## From the steps resource
`optics://session/{id}/steps` lists every action of the session with `ok` and
`verified`, plus two CSV texts:
- `modules_csv`: one `recorded` module with a row per keyword of each `ok` step.
  A passed `check` becomes an `Assert Presence` row. A ref in it becomes its
  locator; a text that is only part of a row's text is left out with a note.
- `elements_csv`: one row per element the steps acted on. Its values are the
  locators the server used for the ref, then the label as the last fallback.
  These locators are what the refs hide from you, so use these rows rather
  than labels: a bare label can reach OCR when the suite runs.

Start the suite from these two texts, not from an earlier suite:
- Use only keywords that this session ran. A keyword that did not run live
  is not tested.
- Keep each recorded locator. Do not replace a text or an anchor with
  `Press By Percentage`: a position tap hits what is there, also a banner.
- Do what each note says, for example remove a number that changes between runs.

Text typed into a secure or password field, or into a field whose label,
caption, id or locator has a secret word such as password or PIN, is written as
its own element with the value `<redacted>`. Before you run the suite, write the
value as `@:value` or set it with `Read Data,${name},ENV:NAME`. A `check` with
`absent` items has no keyword form and is left out.

## Several devices
A session that `start_session` started with `devices` gives one steps resource for
each device. To write one suite from them, give config.yaml a `devices` block and
each test case row its device:
    devices:
      rider:
        driver_sources:
          - appium: {enabled: true, url: "<driver server url>", capabilities: {}}
        values: {phone_number: "5550100"}
      driver:
        driver_sources:
          - appium: {enabled: true, url: "<driver server url>", capabilities: {}}
A top-level `driver_sources` entry must not be enabled beside the block; the other
top-level sections are for every device, and an entry can set its own. A step reads
a value of its device as `${phone_number}`, and a value that one device keeps with
`store_as=name` is `${name}` on every device.

## Escaping
CSV values containing commas are quoted by the writer; a literal newline, tab or
backslash in a value is written escaped (`\n`, `\t`, `\\`) and the runner
un-escapes it on read.

## Running
`optics execute <project>` runs every test case; JUnit XML, logs and screenshots
land in `<project>/execution_output/`. When a step fails, `failed_steps_elements.json`
there holds the same compact element list as the elements resource for the screen
at that moment, so a broken locator can be fixed from it.
