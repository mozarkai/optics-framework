"""Render a local JUnit report as a standalone, escaped HTML document."""
import argparse
import base64
import hashlib
from collections import Counter
from html import escape
from pathlib import Path


_FILTER_SCRIPT = """const query = document.getElementById('query');
query.addEventListener('input', () => {
  const value = query.value.toLowerCase().trim();
  for (const row of document.querySelectorAll('details')) {
    row.hidden = !row.textContent.toLowerCase().includes(value);
  }
});
"""


def _status(case) -> str:
    if case.get("status"):
        return case.get("status")
    for tag, status in (("failure", "FAIL"), ("error", "ERROR"), ("skipped", "SKIPPED")):
        if case.find(tag) is not None:
            return status
    return "PASS"


def _details(case) -> str:
    messages = [
        escape(node.get("message", "") + "\n" + (node.text or ""))
        for node in case if node.tag in {"failure", "error", "skipped"}
    ]
    steps = [
        f'<li>{escape(step.get("name", ""))} — {escape(step.get("status", ""))}'
        f' {escape(step.get("message", ""))}</li>'
        for step in case.iter("kw")
    ]
    return "".join(f"<pre>{message}</pre>" for message in messages) + "<ul>" + "".join(steps) + "</ul>"


def render_report(source: Path) -> str:
    from lxml import etree

    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    document = etree.parse(str(source), parser)
    if document.docinfo.doctype or document.getroot().tag not in {"testsuite", "testsuites"}:
        raise ValueError("Expected a JUnit report without a DTD.")
    counts = Counter()
    rows = []
    for case in document.iter("testcase"):
        status = _status(case)
        counts[status] += 1
        rows.append(
            f'<details><summary>{escape(case.get("name", ""))} | {escape(status)} | '
            f'{escape(case.get("time", "0"))}s</summary>{_details(case)}</details>'
        )
    summary = ", ".join(f"{escape(status)}: {count}" for status, count in sorted(counts.items()))
    script_hash = base64.b64encode(hashlib.sha256(_FILTER_SCRIPT.encode("utf-8")).digest()).decode("ascii")
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; '
        f'script-src \'sha256-{script_hash}\'">'
        '<title>Optics test report</title><style>body{font:1rem system-ui;max-width:70rem;margin:2rem auto;padding:0 1rem}'
        'details{padding:1rem;border-bottom:1px solid #888}summary{cursor:pointer}'
        'pre{white-space:pre-wrap;overflow-wrap:anywhere}</style></head><body>'
        f'<h1>Optics test report</h1><p>Total: {sum(counts.values())} | {summary}</p>'
        '<label for="query">Filter cases and keywords: </label><input id="query" type="search">'
        + "".join(rows) + f"<script>{_FILTER_SCRIPT}</script></body></html>"
    )


def _execute(args: argparse.Namespace) -> None:
    content = render_report(args.report)
    with args.output.open("x", encoding="utf-8") as handle:
        handle.write(content)
    print(f"Report written to {args.output}")


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("report", help="Create a standalone HTML report from JUnit XML")
    parser.add_argument("report", type=Path)
    parser.add_argument("--output", type=Path, required=True, help="New HTML file (never overwritten)")
    parser.set_defaults(func=_execute)
