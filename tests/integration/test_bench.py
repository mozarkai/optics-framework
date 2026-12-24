"""optics bench: label a real browser's screen from its element tree, score an OCR engine on it, and score it again later."""
import asyncio
import json
import threading

import cv2
import numpy as np
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

playwright_api = pytest.importorskip("playwright.async_api")

pytestmark = pytest.mark.black_box

PAGE = """\
<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Checkout</title>
<style>
  body { margin: 0; font: 20px sans-serif; }
  .at { position: absolute; margin: 0; padding: 0; border: 0; font: inherit; }
</style></head>
<body>
  <button class="at" style="left: 20px; top: 20px; width: 120px; height: 40px">Pay</button>
  <button class="at" style="left: 200px; top: 20px; width: 120px; height: 40px">Cancel</button>
  <p class="at" style="left: 20px; top: 100px; width: 200px; height: 30px">Help</p>
  <p class="at" style="left: 20px; top: 300px; width: 200px; height: 30px">Terms</p>
  <span class="at" style="left: 20px; top: 150px">Next</span>
  <span class="at" style="left: 200px; top: 150px">Next</span>
  <input class="at" aria-label="Email" style="left: 20px; top: 200px; width: 200px; height: 30px">
  <input class="at" type="password" aria-label="Password" style="left: 20px; top: 250px; width: 200px; height: 30px">
  <img class="at" alt="Logo" width="40" height="40" style="left: 400px; top: 20px"
       src="data:image/gif;base64,R0lGODlhAQABAAAAACw=">
</body></html>
"""

# What the scripted OCR engine reads: "Pay" on its button, "Cancel" where Help is, "Helpful" for Help, no "Terms".
READ = [
    {"text": "Pay", "bbox": [[60, 30], [100, 30], [100, 50], [60, 50]], "confidence": 0.99},
    {"text": "Cancel", "bbox": [[30, 105], [110, 105], [110, 125], [30, 125]], "confidence": 0.99},
    {"text": "Helpful", "bbox": [[120, 105], [200, 105], [200, 125], [120, 125]], "confidence": 0.99},
]

CONFIG = """driver_sources:
  - playwright:
      enabled: true
      capabilities:
        headless: true
elements_sources:
  - playwright_find_element:
      enabled: true
  - playwright_page_source:
      enabled: true
  - playwright_screenshot:
      enabled: true
text_detection:
  - remote_ocr:
      enabled: true
      url: {url}
"""
# An engine whose server is gone, and one that cannot start, to show that each fails alone.
GONE = """  - remote_ocr:
      enabled: true
      url: http://127.0.0.1:1
  - no_such_ocr:
      enabled: true
"""


@pytest.fixture(scope="module", autouse=True)
def _require_chromium():
    async def launch():
        async with playwright_api.async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            await browser.close()
    try:
        asyncio.run(launch())
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"Chromium is not installed for Playwright: {e}")


@pytest.fixture
def ocr_server():
    """A remote_ocr server that answers every read with READ and counts the reads."""
    reads = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            reads.append(self.path)
            body = json.dumps({"results": READ}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", reads
    server.shutdown()
    server.server_close()


@pytest.fixture
def project(tmp_path, ocr_server):
    url, _ = ocr_server
    (tmp_path / "config.yaml").write_text(CONFIG.format(url=url) + GONE, encoding="utf-8")
    page = tmp_path / "checkout.html"
    page.write_text(PAGE, encoding="utf-8")
    return tmp_path, page.as_uri()


def _outcomes(engine):
    return {(lookup["screen"], lookup["text"]): (lookup["outcome"], lookup["at"]) for lookup in engine["lookups"]}


def _per_screen(screen):
    return {
        (screen, "Pay"): ("found", [80, 40]),
        (screen, "Cancel"): ("elsewhere", [70, 115]),
        (screen, "Help"): ("found", [160, 115]),
        (screen, "Terms"): ("missed", None),
    }


def test_bench_scores_where_a_press_would_land_and_scores_saved_screens_again(cli, project, ocr_server):
    folder, page = project
    _, reads = ocr_server

    first = cli("bench", str(folder), "--open", f"{page}?token=secret", page, "--output", "json")

    assert first.returncode == 0, first.stderr
    report = json.loads(first.stdout)
    assert report["screens"] == [
        {"name": "checkout.html", "targets": 4, "skipped": 5},
        {"name": "checkout.html_2", "targets": 4, "skipped": 5},
    ]
    working, gone, broken = report["engines"]
    assert working["engine"] == "remote_ocr (1)"
    assert _outcomes(working) == {**_per_screen("checkout.html"), **_per_screen("checkout.html_2")}
    assert len(reads) == 3, "one untimed warm-up read, then one read for each screen, though both show the same pixels"
    assert (gone["engine"], gone["targets"]) == ("remote_ocr (2)", 0)
    assert gone["error"].startswith("checkout.html: ")
    assert (broken["engine"], broken["targets"]) == ("no_such_ocr", 0)
    assert broken["error"].startswith("could not start: ")

    saved = next((folder / "execution_output" / "bench").iterdir())
    assert sorted(path.name for path in saved.iterdir()) == [
        "checkout.html.json", "checkout.html.png", "checkout.html_2.json", "checkout.html_2.png", "report.json",
    ]
    assert json.loads((saved / "report.json").read_text(encoding="utf-8")) == report

    config = folder / "config.yaml"
    config.write_text("strict_element_match: true\n" + config.read_text(encoding="utf-8"), encoding="utf-8")
    again = cli("bench", str(folder), "--screens", str(saved), "--output", "json")

    assert again.returncode == 0, again.stderr
    rescored = json.loads(again.stdout)
    assert rescored["screens"] == report["screens"]
    strict = _outcomes(rescored["engines"][0])
    assert strict == {**_outcomes(working), ("checkout.html", "Help"): ("missed", None), ("checkout.html_2", "Help"): ("missed", None)}
    assert len(reads) == 6


def _no_engine(folder):
    (folder / "config.yaml").write_text(CONFIG.split("text_detection:")[0], encoding="utf-8")


def _no_target(folder):
    (folder / "config.yaml").write_text(CONFIG.format(url="http://127.0.0.1:1"), encoding="utf-8")
    _, png = cv2.imencode(".png", np.full((40, 40, 3), 255, dtype=np.uint8))
    (folder / "blank.png").write_bytes(png.tobytes())
    (folder / "blank.json").write_text(json.dumps({"targets": [], "skipped": 2}), encoding="utf-8")


@pytest.mark.parametrize("make, says", [
    pytest.param(_no_engine, "No enabled text_detection engine", id="no engine"),
    pytest.param(_no_target, "nothing to score", id="no text on any screen"),
])
def test_bench_names_what_it_lacks(cli, tmp_path, make, says):
    make(tmp_path)

    result = cli("bench", str(tmp_path), "--screens", str(tmp_path))

    assert result.returncode == 1
    assert says in " ".join((result.stdout + result.stderr).split())
