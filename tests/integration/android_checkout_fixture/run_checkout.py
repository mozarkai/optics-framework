"""Run the same Optics checkout suite on upstream and the feature branch."""
import argparse
import csv
import json
import os
from pathlib import Path

from server import CHECKOUT_TOKEN

from optics_framework.helper.execute import run_project


def project(args):
    caps = {
        "platformName": "Android",
        "appium:automationName": "UiAutomator2",
        "appium:systemPort": 8262,
        "appium:chromedriverPort": 9562,
        "appium:webviewDevtoolsPort": 11062,
        "capture_responses": True,
    }
    if args.cloud:
        # Resolve the account values at runtime. Keep them out of the generated project.
        caps["bstack:options"] = {
            "userName": "${BROWSERSTACK_USERNAME}",
            "accessKey": "${BROWSERSTACK_ACCESS_KEY}",
            "local": True,
            "localIdentifier": args.tunnel,
            "deviceName": args.cloud,
            "osVersion": "14.0",
            "appiumVersion": "3.9.0",
            "debug": True,
            "buildName": "Optics Android checkout response",
            "sessionName": args.run,
        }
        if args.platform == "webview":
            caps["appium:app"] = "${OPTICS_BS_APP}"
    else:
        caps["appium:udid"] = args.serial
        if chromedriver := os.environ.get("OPTICS_TEST_CHROMEDRIVER"):
            caps["appium:chromedriverExecutable"] = chromedriver

    url = f"{args.site}/?run={args.run}&mode={args.mode}"
    opening = []
    if args.platform == "chrome":
        caps["browserName"] = "Chrome"
        caps["appium:noReset"] = True
        opening.append(["Checkout", "Launch App", url])
    else:
        caps.update({
            "appium:appPackage": "org.optics.checkout",
            "appium:appActivity": ".CheckoutActivity",
            "appium:optionalIntentArguments": f"--es checkoutUrl '{url}'",
        })
        opening.extend([["Checkout", "Launch App"], ["Checkout", "Press Element", "Open checkout"]])
    cfg = {
        "driver_sources": [{"appium": {"enabled": True, "url": args.appium, "capabilities": caps}}],
        "elements_sources": [
            {name: {"enabled": True}}
            for name in ("appium_find_element", "appium_page_source", "appium_web", "appium_screenshot")
        ],
    }
    os.environ["OPTICS_FIXTURE_CHECKOUT_TOKEN"] = CHECKOUT_TOKEN
    steps = [
        ["Checkout", "Read Data", "${checkout_token}", "ENV:OPTICS_FIXTURE_CHECKOUT_TOKEN", "raw"],
        ["Checkout", "Assert Presence", "css=#place-order", "15"],
        ["Checkout", "Press Element", "css=#place-order"],
        ["Checkout", "Assert Visibility", "css=#banner", "15"],
        ["Checkout", "Capture Screenshot"],
        ["Checkout", "Wait For Response", "/api/orders", "method=POST", "path=$",
         "condition=$['decision'] == 'order accepted'", "timeout=10"],
    ]
    for path in ("test_cases", "modules"):
        (args.output / path).mkdir(parents=True, exist_ok=True)
    (args.output / "config.yaml").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    (args.output / "test_cases/test_cases.csv").write_text(
        "test_case,test_step\nCheckout validates the order response,Checkout\n", encoding="utf-8"
    )
    with (args.output / "modules/modules.csv").open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(["module_name", "module_step", *(f"param_{i}" for i in range(1, 6))])
        writer.writerows(opening + steps)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=("chrome", "webview"))
    parser.add_argument("mode", choices=("accepted", "rejected", "stale", "missing", "delayed"))
    parser.add_argument("--run", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--appium", default="http://127.0.0.1:4762")
    parser.add_argument("--site", default="http://127.0.0.1:8762")
    parser.add_argument("--serial", default="emulator-5586")
    parser.add_argument("--cloud")
    parser.add_argument("--tunnel", default="optics-network-4762")
    options = parser.parse_args()
    project(options)
    passed = run_project(str(options.output), use_printer=False)
    print(json.dumps({"run": options.run, "verdict": "passed" if passed else "failed"}))
    raise SystemExit(0 if passed else 1)
