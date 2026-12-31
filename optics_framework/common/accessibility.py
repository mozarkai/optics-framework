"""Shared accessibility results and the automated TV screen checks (WCAG 2.2 AA, partial).
Each check fills the same result shape (status, severity, WCAG criterion, fingerprint); it only reads
the page-source tree and never presses remote keys or moves focus.
"""
from __future__ import annotations
import hashlib
import html
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from lxml import etree
from optics_framework.common import utils
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import mask_secret_values

STANDARD = "WCAG 2.2 AA (automated checks cover only part of it)"
DISCLAIMER = "Automated checks find only part of accessibility problems. This report does not claim that a screen is accessible or compliant."
_STATUSES = ("violation", "needs_review", "passed", "not_applicable")
_SEVERITY = {"minor": 1, "moderate": 2, "serious": 3, "critical": 4}
_THRESHOLD = {"", "none", "off"} | set(_SEVERITY)
_NO_INTERACTIVE = "No interactive items are on the screen."
_FOCUS_ORDER = "A person should check that D-pad focus order follows the visual order and that the focused item has a visible focus indicator."
_RULES = {
    "tv-focus-reachable": ("Focus can reach interactive items", "serious", "2.1.1"),
    "tv-accessible-name": ("Interactive items have an accessible name", "serious", "4.1.2"),
    "tv-image-alt": ("Images have a text alternative", "serious", "1.1.1"),
    "tv-focus-visible": ("The focused item is visible", "serious", "2.4.7"),
    "tv-target-size": ("Focus targets are at least 24 x 24 pixels", "moderate", "2.5.8"),
    "tv-focus-order": ("Focus order and focus indicator need a person", "minor", "2.4.3"),
}
_INTERACTIVE_ROLES = frozenset("button link checkbox radio switch tab menuitem menuitemcheckbox menuitemradio option slider spinbutton textbox combobox searchbox listbox".split())
_WEB_FOCUSABLE = frozenset("button select textarea summary".split())
_NATIVE_CONTROLS = frozenset("Button EditText CheckBox RadioButton Switch ToggleButton SeekBar Spinner TabWidget ImageButton".split())
_BOUNDS = re.compile(r"\[\s*(-?\d+)\s*,\s*(-?\d+)\s*\]\[\s*(-?\d+)\s*,\s*(-?\d+)\s*\]")
_PLATFORMS = {"android": "Android TV (UiAutomator2)", "tizentv": "Samsung Tizen TV", "lgtv": "LG webOS TV"}

def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()
def _short(text: str, limit: int = 60) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"
def _bounds(node: etree._Element) -> tuple[int, int, int, int] | None:
    match = _BOUNDS.fullmatch((node.get("bounds") or "").strip())
    return tuple(int(value) for value in match.groups()) if match else None
def _visible(bounds: tuple[int, int, int, int] | None) -> bool:
    return bool(bounds and bounds[2] > bounds[0] and bounds[3] > bounds[1])
def _tag(node: etree._Element) -> str:
    return node.tag.rsplit(".", 1)[-1] if isinstance(node.tag, str) else ""
def _disabled(node: etree._Element, web: bool) -> bool:
    return node.get("enabled") == "false" if not web else node.get("disabled") is not None or (node.get("aria-disabled") or "").lower() == "true"
def _interactive(node: etree._Element, web: bool) -> bool:
    tag = _tag(node)
    if not web:
        return node.get("clickable") == "true" or node.get("long-clickable") == "true" or node.get("checkable") == "true" or tag in _NATIVE_CONTROLS
    if node.get("aria-hidden") == "true":
        return False
    lower = tag.lower()
    if (node.get("role") or "").lower() in _INTERACTIVE_ROLES or lower in ("button", "select", "textarea", "summary"):
        return True
    if lower == "a" and node.get("href") is not None:
        return True
    if lower == "input":
        return (node.get("type") or "text").lower() != "hidden"
    return node.get("tabindex") is not None or node.get("onclick") is not None or node.get("contenteditable") == "true"
def _focusable(node: etree._Element, web: bool) -> bool:
    if not web:
        attr = node.get("focusable")
        return attr == "true" if attr is not None else node.get("clickable") == "true"
    tabindex = node.get("tabindex")
    if tabindex is not None:
        try:
            return int(tabindex.strip()) >= 0
        except ValueError:
            return False
    lower = _tag(node).lower()
    if lower == "a":
        return node.get("href") is not None
    if lower == "input":
        return (node.get("type") or "text").lower() != "hidden"
    if lower in _WEB_FOCUSABLE:
        return True
    if lower in ("audio", "video"):
        return node.get("controls") is not None
    return node.get("contenteditable") == "true"
def _target(node: etree._Element, web: bool) -> str:
    tag = _tag(node)
    if not web:
        if node.get("resource-id"):
            return _short(f"id={node.get('resource-id')}")
        if node.get("content-desc"):
            return _short(f"content-desc={node.get('content-desc')!r}")
        if node.get("text") and node.get("password") != "true":
            return _short(f"text={node.get('text')!r}")
        return _short(tag)
    if node.get("id"):
        return _short(f"#{node.get('id')}")
    if node.get("aria-label"):
        return _short(f"{tag}[aria-label={node.get('aria-label')!r}]")
    if node.get("alt"):
        return _short(f"{tag}[alt={node.get('alt')!r}]")
    if (node.get("type") or "").lower() == "password":
        return _short(f"{tag}[type=password]")
    text = _norm(" ".join(node.itertext()))
    return _short(f"{tag}[{text!r}]") if text else _short(tag)
def _native_label(node: etree._Element) -> str:
    fields = ("content-desc", "hint") if node.get("password") == "true" else ("content-desc", "text", "hint")
    return _norm(next((node.get(key) for key in fields if node.get(key)), ""))
def _web_label(node: etree._Element, ids: dict[str, etree._Element], labels: dict[str, str]) -> str:  # NOSONAR
    lower, kind = _tag(node).lower(), (node.get("type") or "").lower()
    is_field = lower == "input"
    text = "" if is_field and kind == "password" else _norm(" ".join(node.itertext()))
    if node.get("aria-label"):
        return _norm(node.get("aria-label"))
    if node.get("aria-labelledby"):
        refs = (node.get("aria-labelledby") or "").split()
        named = _norm(" ".join(_norm(" ".join(ids[ref].itertext())) for ref in refs if ref in ids))
        if named:
            return named
    name = _norm(node.get("title") or node.get("alt") or "")
    if name:
        return name
    if is_field and kind in ("button", "submit", "reset") and node.get("value"):
        return _norm(node.get("value"))
    if node.get("id") in labels:
        return labels[node.get("id")]
    if text:
        return text
    return _norm(node.get("placeholder") or "") if is_field else ""
def _label(node: etree._Element, web: bool, ids: dict[str, etree._Element], labels: dict[str, str]) -> str:
    return _web_label(node, ids, labels) if web else _native_label(node)
def _fingerprint(rule: str, target: str, message: str) -> str:
    return hashlib.sha256(f"{rule}|{target}|{message}".encode("utf-8", "replace")).hexdigest()[:16]
def _result(rule: str, status: str, message: str, target: str = "", bounds: tuple[int, int, int, int] | None = None) -> dict[str, Any]:
    title, severity, wcag = _RULES[rule]
    clean_target, clean_message = mask_secret_values(target), mask_secret_values(message)
    result: dict[str, Any] = {"rule": rule, "title": title, "status": status, "severity": severity, "wcag": wcag, "message": clean_message}
    if clean_target:
        result["target"] = clean_target
    if bounds:
        result["bounds"] = list(bounds)
    if status in ("violation", "needs_review"):
        result["fingerprint"] = _fingerprint(rule, clean_target, clean_message)
    return result
def _summary(results: list[dict[str, Any]]) -> dict[str, int]:
    return {**{status: sum(1 for item in results if item["status"] == status) for status in _STATUSES}, "known": sum(1 for item in results if item.get("known"))}

def _interactive_results(interactive: list[tuple[etree._Element, tuple[int, int, int, int]]], web_ui: bool,
                         ids: dict[str, etree._Element], labels: dict[str, str]) -> list[dict[str, Any]]:
    if not interactive:
        return [_result("tv-focus-reachable", "not_applicable", _NO_INTERACTIVE),
                _result("tv-accessible-name", "not_applicable", _NO_INTERACTIVE)]
    results = []
    unreachable = [(node, bounds) for node, bounds in interactive if not _focusable(node, web_ui)]
    results += [_result("tv-focus-reachable", "violation", "Interactive item cannot receive remote focus: it is not focusable.", _target(node, web_ui), bounds)
                for node, bounds in unreachable]
    if not unreachable:
        results.append(_result("tv-focus-reachable", "passed", f"All {len(interactive)} interactive items can receive remote focus."))
    unnamed = [(node, bounds) for node, bounds in interactive if not _label(node, web_ui, ids, labels)]
    results += [_result("tv-accessible-name", "violation", "Interactive item has no accessible name for a screen reader.", _target(node, web_ui), bounds)
                for node, bounds in unnamed]
    if not unnamed:
        results.append(_result("tv-accessible-name", "passed", f"All {len(interactive)} interactive items have an accessible name."))
    return results
def _image_results(on_screen: list[tuple[etree._Element, tuple[int, int, int, int]]], web_ui: bool,
                   ids: dict[str, etree._Element], labels: dict[str, str]) -> list[dict[str, Any]]:
    if not web_ui:
        return [_result("tv-image-alt", "not_applicable", "Image text alternatives are checked on TV web pages; native interactive images use the name check.")]
    images = [(node, bounds) for node, bounds in on_screen if _tag(node).lower() == "img" and not _disabled(node, True)]
    if not images:
        return [_result("tv-image-alt", "not_applicable", "No images are on the screen.")]
    unnamed = [(node, bounds) for node, bounds in images if not (_label(node, True, ids, labels) or node.get("aria-hidden") == "true")]
    if not unnamed:
        return [_result("tv-image-alt", "passed", f"All {len(images)} images have a text alternative.")]
    return [_result("tv-image-alt", "violation", "Image has no text alternative.", _target(node, True), bounds) for node, bounds in unnamed]
def _focus_results(focused: list[etree._Element], interactive: list[Any], web_ui: bool) -> list[dict[str, Any]]:
    if not focused:
        return [_result("tv-focus-visible", "needs_review" if interactive else "not_applicable",
                        "No focused item is reported. If the screen expects remote focus, check that one item is focused and visibly indicated." if interactive else _NO_INTERACTIVE)]
    node, bounds = focused[0], _bounds(focused[0])
    if not _visible(bounds):
        return [_result("tv-focus-visible", "violation", "Focused item is hidden or off screen.", _target(node, web_ui), bounds)]
    return [_result("tv-focus-visible", "passed", "The focused item is on the screen.")]

def _size_results(interactive: list[tuple[etree._Element, tuple[int, int, int, int]]], web_ui: bool) -> list[dict[str, Any]]:
    if not interactive:
        return [_result("tv-target-size", "not_applicable", _NO_INTERACTIVE)]
    small = [(node, bounds) for node, bounds in interactive if bounds[2] - bounds[0] < 24 or bounds[3] - bounds[1] < 24]
    if not small:
        return [_result("tv-target-size", "passed", f"All {len(interactive)} interactive items meet the 24 x 24 pixel minimum.")]
    return [_result("tv-target-size", "violation", f"Focus target is {bounds[2] - bounds[0]} x {bounds[3] - bounds[1]} pixels, below the 24 x 24 pixel minimum.", _target(node, web_ui), bounds)
            for node, bounds in small]

def audit_tv_screen(page_source: str, platform: str, web_ui: bool, label: str = "") -> dict[str, Any]:
    """Audit the TV screen in ``page_source`` and return one shared accessibility check."""
    try:
        parser = etree.XMLParser(remove_comments=True, resolve_entities=False, no_network=True)
        root = etree.fromstring(page_source.encode("utf-8"), parser=parser)
    except (etree.XMLSyntaxError, ValueError) as error:
        raise OpticsError(Code.E0801, message=f"Could not read the TV screen tree for accessibility checks: {error}") from error
    nodes = [node for node in root.iter() if isinstance(node.tag, str)]
    ids = {node.get("id"): node for node in nodes if web_ui and node.get("id")}
    labels = {node.get("for"): _norm(" ".join(node.itertext())) for node in nodes if web_ui and _tag(node).lower() == "label" and node.get("for")}
    on_screen = [(node, bounds) for node in nodes if _visible(bounds := _bounds(node))]
    interactive = [(node, bounds) for node, bounds in on_screen if _interactive(node, web_ui) and not _disabled(node, web_ui)]
    focused = [node for node in nodes if (node.get("focused") or "").lower() == "true"]
    order = _result("tv-focus-order", "needs_review" if interactive else "not_applicable", _FOCUS_ORDER if interactive else _NO_INTERACTIVE)
    results = [*_interactive_results(interactive, web_ui, ids, labels), *_image_results(on_screen, web_ui, ids, labels),
               *_focus_results(focused, interactive, web_ui), *_size_results(interactive, web_ui), order]
    return {
        "name": mask_secret_values(label) or "TV screen",
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "platform": _PLATFORMS.get(platform, platform),
        "surface": "web app (DOM)" if web_ui else "native app",
        "results": results,
        "summary": _summary(results),
    }

def threshold_rank(value: str) -> int:
    """Validate ``fail_on``: none/off or the lowest severity that fails."""
    key = (value or "").strip().lower()
    if key not in _THRESHOLD:
        raise OpticsError(Code.E0403, message=f"Unknown fail_on threshold '{value}'. Use none, minor, moderate, serious or critical.")
    return 0 if key in ("", "none", "off") else _SEVERITY[key]
def load_baseline(value: str, *directories: str | None) -> set[str]:
    """Fingerprints accepted as known issues from a JSON list or ``{"known": [...]}``."""
    path = Path(value)
    if not path.is_absolute():
        path = next((Path(directory) / path for directory in directories if directory and (Path(directory) / path).is_file()), path)
    if not path.is_file():
        raise OpticsError(Code.E0501, message=f"Accessibility baseline file '{value}' was not found.")
    try:
        data = utils.parse_json(path.read_text(encoding="utf-8"), str(path))
    except (OSError, ValueError, OpticsError) as error:
        raise OpticsError(Code.E0503, message=f"Accessibility baseline file '{value}' is not valid: {error}") from error
    entries = data.get("known", data.get("issues", [])) if isinstance(data, dict) else data
    if not isinstance(entries, list):
        raise OpticsError(Code.E0503, message=f"Accessibility baseline file '{value}' must hold a list of known issues.")
    known: set[str] = set()
    for entry in entries:
        if isinstance(entry, str):
            known.add(entry)
        elif isinstance(entry, dict) and entry.get("fingerprint"):
            known.add(str(entry["fingerprint"]))
        elif isinstance(entry, dict) and entry.get("rule") and entry.get("message"):
            known.add(_fingerprint(str(entry["rule"]), str(entry.get("target", "")), str(entry["message"])))
    return known
def mark_known(check: dict[str, Any], known: set[str]) -> None:
    for result in check["results"]:
        if result.get("fingerprint") in known:
            result["known"] = True
    check["summary"] = _summary(check["results"])
def gate_failure(check: dict[str, Any], threshold: str) -> str | None:
    rank = threshold_rank(threshold)
    if rank <= 0:
        return None
    failing = [result for result in check["results"] if result["status"] == "violation" and not result.get("known") and _SEVERITY.get(result["severity"], 0) >= rank]
    if not failing:
        return None
    first = failing[0]
    return f"{len(failing)} new accessibility violation(s) at or above {threshold.strip().lower()} on '{check['name']}': {first['rule']} - {first['message']}"

def _html(report: dict[str, Any]) -> str:
    escape = html.escape
    sections = []
    for check in report["checks"]:
        rows = []
        for result in check["results"]:
            status = result["status"] + (" (known)" if result.get("known") else "")
            target = result.get("target", "") + (f" {result['bounds']}" if result.get("bounds") else "")
            rows.append(f"<tr class='{escape(result['status'])}'><td>{escape(status)}</td><td>{escape(result['severity'])}</td><td>{escape(result['rule'])}</td><td>{escape(result['wcag'])}</td><td>{escape(target)}</td><td>{escape(result['message'])}</td></tr>")
        summary = check["summary"]
        sections.append(
            f"<section><h2>{escape(check['name'])}</h2><p class='meta'>{escape(check['platform'])} &middot; {escape(check['surface'])} &middot; {escape(check['checked_at'])}</p>"
            f"<p class='summary'>{summary['violation']} violations, {summary['needs_review']} need review, {summary['passed']} passed, {summary['not_applicable']} not applicable, {summary['known']} known</p>"
            "<table><thead><tr><th>Status</th><th>Severity</th><th>Rule</th><th>WCAG</th><th>Target</th><th>Message</th></tr></thead><tbody>"
            + "".join(rows) + "</tbody></table></section>"
        )
    summary = report["summary"]
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'><title>Optics accessibility report</title>"
        "<style>body{font:14px/1.5 system-ui,sans-serif;margin:24px;color:#111}h1,h2{margin:0 0 8px}.disclaimer{border-left:4px solid #b45309;background:#fffbeb;padding:10px 14px;margin:16px 0}section{margin:24px 0}table{border-collapse:collapse;width:100%}th,td{border:1px solid #ddd;padding:6px;text-align:left;vertical-align:top}th{background:#f3f4f6}.meta,.summary{color:#555}.violation{background:#fef2f2}.needs_review{background:#fffbeb}tr.passed td:first-child{color:#166534}tr.not_applicable{color:#666}</style></head><body>"
        f"<h1>Optics accessibility report</h1><p class='meta'>Generated {escape(report['generated_at'])} &middot; Standard: {escape(report['standard'])}</p>"
        f"<p class='disclaimer'>{escape(report['disclaimer'])}</p><p class='summary'>{summary['checks']} check(s), {summary['violation']} violation(s), {summary['needs_review']} need review, {summary['known']} known</p>"
        + "".join(sections) + "</body></html>"
    )

def write_report(output_dir: str | None, checks: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the shared report and write ``accessibility.json`` and ``accessibility.html`` when an output folder is set."""
    summary = {key: sum(check["summary"].get(key, 0) for check in checks) for key in (*_STATUSES, "known")}
    summary["checks"] = len(checks)
    report = {
        "schema": "optics.accessibility.v1", "tool": "Optics", "standard": STANDARD, "disclaimer": DISCLAIMER,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "summary": summary, "checks": checks,
    }
    if output_dir:
        output = Path(output_dir)
        output.mkdir(parents=True, exist_ok=True)
        (output / "accessibility.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        (output / "accessibility.html").write_text(_html(report), encoding="utf-8")
    return report
