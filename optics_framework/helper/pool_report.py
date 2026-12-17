"""``report.html`` of a pool run: each test case by device, what differs between devices, and each device's timeline.

One file with nothing to fetch, so it opens from a CI artifact as it does on the machine that ran. Every text comes
from the run's ``junit_output.xml``, whose messages are already masked, and is escaped here.
"""
import base64
import glob
from fnmatch import fnmatchcase
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Optional
from urllib.parse import quote
from xml.etree.ElementTree import Element  # nosec B405 - builds nothing from outside data

from optics_framework.common.locator_health import rescue_lines
from optics_framework.common.utils import capture_file_label

_PROBLEMS = ("FAIL", "ERROR")


@dataclass
class Outcome:
    name: str
    status: str
    time: float
    start: Optional[float]
    message: str = ""
    code: str = ""
    moved_from: str = ""
    captures: list[str] = field(default_factory=list)


@dataclass
class PoolRun:
    """What a pool run did, for its report."""
    project: str
    devices: list[str]
    split: bool
    elapsed: float
    suites: Element
    notes: dict[str, list[str]]
    output_dir: Path
    repeat: int = 1
    case_order: tuple[str, ...] = ()
    flaky: list[dict] = field(default_factory=list)
    solo: bool = False
    health: dict[str, str] = field(default_factory=dict)


def write_report(run: PoolRun) -> Path:
    outcomes = {device: _outcomes(run, device) for device in [*run.devices, ""]}
    found = dict.fromkeys(outcome.name for by_device in outcomes.values() for outcome in by_device.values())
    cases = list(dict.fromkeys([*(name for name in run.case_order if name in found), *found]))
    path = run.output_dir / "report.html"
    path.write_text(_page(run, cases, outcomes), encoding="utf-8")
    return path


def _case_outcome(case: Element) -> Outcome:
    problem = case.find("failure")
    if problem is None:
        problem = case.find("error")
    if problem is None:
        problem = case.find("skipped")
    started = case.get("timestamp")
    return Outcome(
        name=case.get("name", ""),
        status=case.get("status", "NOT_RUN"),
        time=float(case.get("time", "0")),
        start=datetime.fromisoformat(started).timestamp() if started else None,
        message=problem.get("message", "") if problem is not None else "",
        code=problem.get("code", "") if problem is not None else "",
        moved_from=case.get("moved_from", ""),
    )


def _outcomes(run: PoolRun, device: str) -> dict[str, Outcome]:
    suite = next((suite for suite in run.suites.iter("testsuite") if run.solo or suite.get("id") == device), None)
    if suite is None:
        return {}
    found = {outcome.name: outcome for case in suite.iter("testcase") for outcome in (_case_outcome(case),)}
    failed = [outcome for outcome in found.values() if outcome.status in _PROBLEMS]
    for outcome in failed:
        outcome.captures = _captures(run.output_dir, device, outcome, failed, solo=run.solo)
    return found


def _captures(output_dir: Path, device: str, outcome: Outcome, failed: list[Outcome], *, solo: bool = False) -> list[str]:
    """Inline failure screenshot data URIs and page-source links for ``outcome``.

    When case names collide after punctuation stripping, matches the last case started before the file's mtime.
    """
    if not device and not solo:
        return []
    paths = sorted({path for pattern in _capture_patterns(device, outcome, solo) for path in (output_dir / device).glob(pattern)})
    rivals = {other.name: _capture_patterns(device, other, solo) for other in failed}
    return [f"data:image/jpeg;base64,{base64.b64encode(path.read_bytes()).decode()}" if path.suffix == ".jpg"
            else quote(f"{device}/{path.name}" if device else path.name)
            for path in paths if _owner(path, failed, rivals) is outcome]


def _capture_patterns(device: str, outcome: Outcome, solo: bool) -> list[str]:
    label = glob.escape(capture_file_label("_".join(filter(None, (f"failure_{outcome.name}", device)))))
    return [f"*-{label}.*", *([f"*-{label}_*.*"] if solo else [])]


_STAMP = len("2000-01-01T00-00-00-000000")


def _owner(path: Path, failed: list[Outcome], rivals: dict[str, list[str]]) -> Optional[Outcome]:
    """Failed case owning a capture file, or ``None`` if ambiguous or predating the run."""
    named = [other for other in failed if any(fnmatchcase(path.name, pattern) for pattern in rivals[other.name])]
    try:
        taken = datetime.strptime(path.name[:_STAMP], "%Y-%m-%dT%H-%M-%S-%f").timestamp()
    except ValueError:
        return named[0] if len(named) == 1 else None
    if len(named) == 1 and named[0].start is None:
        return named[0]
    started = [other for other in named if other.start is not None and other.start <= taken]
    return max(started, key=lambda other: other.start) if started else None


def _summary_stats(outcomes: dict[str, dict[str, Outcome]]) -> str:
    every = [outcome for by_device in outcomes.values() for outcome in by_device.values()]
    counts = {status: sum(1 for outcome in every if outcome.status == status) for status in ("PASS", "FAIL", "ERROR")}
    others = len(every) - sum(counts.values())
    return "".join(f'<li class="stat {status.lower()}"><b>{count}</b> {label}</li>' for status, label, count in (
        ("PASS", "passed", counts["PASS"]), ("FAIL", "failed", counts["FAIL"]), ("ERROR", "errors", counts["ERROR"]),
        ("NOT_RUN", "not run", others)))


def _page(run: PoolRun, cases: list[str], outcomes: dict[str, dict[str, Outcome]]) -> str:
    if run.repeat > 1:
        mode = f"repeated {run.repeat} times across the pool"
    else:
        mode = "shared out (--split)" if run.split else "on every device"
    heading = f"Optics {'repeat' if run.solo else 'pool'} run"
    title = run.project if run.solo else f"{run.project} on {len(run.devices)} devices"
    scope = f"{run.repeat} attempts per case" if run.solo else f"{len(run.devices)} devices: {', '.join(run.devices)} · test cases {mode}"
    stats = _summary_stats(outcomes)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title><style>{_STYLE}</style></head>
<body><main>
<header><p class="eyebrow">{heading}</p><h1>{escape(run.project)}</h1>
<p class="meta">{escape(scope)} · {run.elapsed:.1f}s</p>
<ul class="stats">{stats}</ul></header>
{_flaky(run.flaky) if run.repeat > 1 else _differs(cases, outcomes, run.devices)}{_notes(run.notes)}{_locator_health(run)}
<section><h2>{'Test cases' if run.solo else 'Test cases by device'}</h2><div class="scroll">{_matrix(cases, outcomes, run.devices)}</div></section>
<section><h2>Timeline</h2>{_timeline(outcomes, run.devices or [''])}</section>
</main><script>{_SCRIPT}</script></body></html>
"""


def _flaky_location(split: dict | None) -> str:
    if split is None:
        return "No comparable step showed a split."
    if split['kind'] == 'control_flow':
        passing = ', '.join(item['path'][-1]['module'] for item in split['passing_paths'])
        failing = ', '.join(item['path'][-1]['module'] for item in split['failing_paths'])
        anchor = split.get('path')
        where = f" at step {anchor[-1]['index']} · {anchor[-1]['module']} › {anchor[-1]['keyword']}" if anchor else ""
        return f"Control flow split{where} into {passing} on passes and {failing} on failures."
    step = split['path'][-1]
    return f"First split {split['phase']} step {step['index']} · {step['module']} › {step['keyword']}"


def _comparison(item: dict) -> str:
    kind = item['kind'].replace('_', ' ')
    summary = escape(item['summary'])
    step = item.get('path', [])
    where = f" · {escape(step[-1]['module'])} › {escape(step[-1]['keyword'])}" if step else ''
    return f"<li><b>{escape(kind)}</b>{where} · {summary} · adjusted p={item['adjusted_p_value']:.3g}</li>"


def _flaky(cases: list[dict]) -> str:
    if not cases:
        return '<section><h2>Flaky</h2><p>No case both passed and failed in this run.</p></section>'
    items = []
    for case in cases:
        counts = f"{case['failed']} failed · {case['passed']} passed"
        if case['unscored']:
            counts += f" · {case['unscored']} unscored"
        location = escape(_flaky_location(case['split']))
        comparisons = case['causes'] or case['comparisons_at_split']
        measurements = ''.join(_comparison(item) for item in comparisons)
        rescues = "".join(f"<p>{escape(line)}</p>" for line in rescue_lines(case))
        verdict = 'Likely causes' if case['causes'] else 'Cause unresolved'
        items.append(f"<li><h3>{escape(case['case'])}</h3><p>{counts} · {location}</p>{rescues}"
                     f"<b>{verdict}</b>{f'<ul>{measurements}</ul>' if measurements else ''}</li>")
    return f'<section class="callout"><h2>Flaky</h2><ul class="differs">{"".join(items)}</ul></section>'


def _differs(cases: list[str], outcomes: dict[str, dict[str, Outcome]], devices: list[str]) -> str:
    rows = []
    for case in cases:
        ran = {device: outcomes[device][case] for device in devices if case in outcomes[device]}
        passed = [device for device, outcome in ran.items() if outcome.status == "PASS"]
        failed = [(device, outcome) for device, outcome in ran.items() if outcome.status in _PROBLEMS]
        if passed and failed:
            why = "".join(f"<li><b>{escape(device)}</b> {_pill(outcome.status)} {escape(outcome.message)}{_code(outcome)}</li>"
                          for device, outcome in failed)
            rows.append(f"<li><h3>{escape(case)}</h3><p>Passed on {escape(', '.join(passed))}</p><ul>{why}</ul></li>")
    if not rows:
        return ""
    return f'<section class="callout"><h2>Differs by device</h2><p>These passed on some devices and failed on others: ' \
           f'a bug that only some devices have.</p><ul class="differs">{"".join(rows)}</ul></section>'


def _locator_health(run: PoolRun) -> str:
    items = [f"<li><b>{escape(device)}</b> {escape(line)}</li>"
             for device in run.devices for line in run.health.get(device, "").splitlines()]
    for suite in run.suites.iter("testsuite"):
        device = "" if run.solo else suite.get("device") or suite.get("id", "")
        for case in suite.iterfind("testcase"):
            for use in case.iter("fallback"):
                missed = ", ".join(f"{m.get('locator')} ({m.get('code')}, {m.get('time')}s)" for m in use.iterfind("missed"))
                where = " · ".join(filter(None, (device, case.get("name"), use.get("element"))))
                items.append(f"<li><b>{escape(where)}</b> {escape(missed)} missed. Passed on {escape(use.get('locator', ''))}.</li>")
    return f'<section class="notes"><h2>Locator health</h2><ul>{"".join(items)}</ul></section>' if items else ""


def _notes(notes: dict[str, list[str]]) -> str:
    items = "".join(f"<li><b>{escape(device)}</b> {escape(note)}</li>" for device, said in notes.items() for note in said)
    return f'<section class="notes"><h2>Devices</h2><ul>{items}</ul></section>' if items else ""


def _matrix(cases: list[str], outcomes: dict[str, dict[str, Outcome]], devices: list[str]) -> str:
    columns = [*devices, *([""] if outcomes[""] else [])]
    unnamed = "No device" if devices else "Result"
    head = "".join(f'<th scope="col">{escape(device) or unnamed}</th>' for device in columns)
    rows = []
    for number, case in enumerate(cases):
        cells, details = [], []
        for device in columns:
            label = device if devices else "Session"
            cell, detail = _cell(outcomes[device].get(case), label, f"d{number}-{len(details)}", len(columns) + 1)
            cells.append(cell)
            details.extend([detail] if detail else [])
        rows.append(f'<tr><th scope="row">{escape(case)}</th>{"".join(cells)}</tr>{"".join(details)}')
    return f'<table class="matrix"><thead><tr><th scope="col">Test case</th>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table>'


def _cell(outcome: Optional[Outcome], device: str, target: str, span: int) -> tuple[str, str]:
    """A device's cell for one test case, and the detail row that a cell with a failure or a message opens."""
    if outcome is None:
        return '<td class="none">·</td>', ""
    moved = f'<small>moved from {escape(outcome.moved_from)}</small>' if outcome.moved_from else ""
    if outcome.status not in _PROBLEMS and not outcome.message:
        return f"<td>{_pill(outcome.status)} {outcome.time:.1f}s{moved}</td>", ""
    button = f'<button aria-expanded="false" aria-controls="{target}">{_pill(outcome.status)} {outcome.time:.1f}s</button>'
    return f"<td>{button}{moved}</td>", _detail(target, device, outcome, span)


def _detail(target: str, device: str, outcome: Outcome, span: int) -> str:
    shots = "".join(f'<img src="{src}" alt="{escape(device)} when {escape(outcome.name)} failed" loading="lazy">'
                    for src in outcome.captures if src.startswith("data:image/"))
    sources = "".join(f'<a href="{src}">Page source</a>' for src in outcome.captures if not src.startswith("data:"))
    where = escape(device) or "No device"
    return (f'<tr class="detail" id="{target}" hidden><td colspan="{span}"><p><b>{where}</b> {_pill(outcome.status)} '
            f'{escape(outcome.message)}{_code(outcome)}</p>{shots}{sources}</td></tr>')


def _timeline(outcomes: dict[str, dict[str, Outcome]], devices: list[str]) -> str:
    timed = [outcome for device in devices for outcome in outcomes[device].values() if outcome.start is not None]
    if not timed:
        return "<p>No test case ran.</p>"
    start = min(outcome.start for outcome in timed)
    span = max(outcome.start + outcome.time for outcome in timed) - start or 1.0
    lanes = []
    for device in devices:
        bars = "".join(
            f'<span class="bar {outcome.status.lower()}" style="left:{(outcome.start - start) / span * 100:.2f}%;'
            f'width:{max(outcome.time / span * 100, 0.4):.2f}%" title="{escape(outcome.name)}: {outcome.status} '
            f'{outcome.time:.1f}s"></span>'
            for outcome in outcomes[device].values() if outcome.start is not None)
        lanes.append(f'<div class="lane"><span class="device">{escape(device) or "Session"}</span><div class="track">{bars}</div></div>')
    return f'<div class="timeline">{"".join(lanes)}<p class="axis"><span>0s</span><span>{span:.1f}s</span></p></div>'


def _pill(status: str) -> str:
    label = "NOT RUN" if status == "NOT_RUN" else status
    return f'<span class="pill {status.lower()}">{label}</span>'


def _code(outcome: Outcome) -> str:
    return f" <code>{escape(outcome.code)}</code>" if outcome.code else ""


_STYLE = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#1b1f24;--muted:#5b6470;--line:#e3e6ea;--pass:#1a7f37;--fail:#cf222e;
--error:#bc4c00;--skip:#6e7781;--accent:#0969da;--pass-bg:#dafbe1;--fail-bg:#ffebe9;--error-bg:#fff1e5;--skip-bg:#eaeef2}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--card:#161b22;--ink:#e6edf3;--muted:#8d96a0;--line:#30363d;
--pass:#3fb950;--fail:#f85149;--error:#db6d28;--skip:#8d96a0;--accent:#4493f8;--pass-bg:#12261e;--fail-bg:#2d1214;
--error-bg:#2b1a0e;--skip-bg:#21262d}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
main{max-width:1180px;margin:0 auto;padding:32px 16px 64px}h1{margin:0 0 4px;font-size:28px}
h2{font-size:17px;margin:0 0 12px}h3{font-size:15px;margin:0}.eyebrow{margin:0;color:var(--muted);font-size:13px;
text-transform:uppercase;letter-spacing:.06em}.meta{color:var(--muted);margin:0 0 16px}
section,header{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px;margin-bottom:16px}
.stats{display:flex;flex-wrap:wrap;gap:8px;list-style:none;margin:0;padding:0}.stat{padding:6px 12px;border-radius:8px;
background:var(--skip-bg)}.stat b{font-size:18px}.stat.pass{background:var(--pass-bg)}.stat.fail{background:var(--fail-bg)}
.stat.error{background:var(--error-bg)}.callout{border-color:var(--fail)}.differs{list-style:none;padding:0;margin:0;
display:grid;gap:12px}.differs>li{border-top:1px solid var(--line);padding-top:12px}.differs p{margin:2px 0;color:var(--muted)}
.differs ul,.notes ul{margin:6px 0 0;padding-left:18px}.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);
vertical-align:top;white-space:nowrap}thead th{font-size:13px;color:var(--muted);position:sticky;top:0;background:var(--card)}
tbody th{font-weight:500;white-space:normal;min-width:180px}td small{display:block;color:var(--accent)}td.none{color:var(--muted)}
button{font:inherit;color:inherit;background:none;border:1px solid var(--line);border-radius:8px;padding:2px 8px;cursor:pointer}
button:hover,button[aria-expanded=true]{border-color:var(--accent)}tr.detail td{white-space:normal;background:var(--bg)}
tr.detail img{display:block;max-width:min(100%,480px);max-height:520px;width:auto;margin:8px 0;
border:1px solid var(--line);border-radius:8px}
tr.detail a{color:var(--accent);margin-right:12px}.pill{display:inline-block;font-size:12px;font-weight:600;
padding:1px 8px;border-radius:999px;background:var(--skip-bg);color:var(--skip)}.pill.pass{background:var(--pass-bg);
color:var(--pass)}.pill.fail{background:var(--fail-bg);color:var(--fail)}.pill.error{background:var(--error-bg);
color:var(--error)}code{font-size:13px;color:var(--muted)}
.timeline{display:grid;gap:8px}.lane{display:grid;grid-template-columns:72px 1fr;align-items:center;gap:8px}
.device{font-weight:600;font-size:13px}.track{position:relative;height:26px;background:var(--bg);border-radius:6px}
.bar{position:absolute;top:4px;bottom:4px;border-radius:4px;background:var(--skip)}.bar.pass{background:var(--pass)}
.bar.fail{background:var(--fail)}.bar.error{background:var(--error)}
.axis{display:flex;justify-content:space-between;margin:0 0 0 80px;color:var(--muted);font-size:12px}
@media (max-width:640px){main{padding:16px}section,header{padding:14px}}
"""

_SCRIPT = """
document.querySelectorAll("button[aria-controls]").forEach(button => button.addEventListener("click", () => {
  const detail = document.getElementById(button.getAttribute("aria-controls"));
  const open = button.getAttribute("aria-expanded") !== "true";
  button.setAttribute("aria-expanded", String(open));
  detail.hidden = !open;
}));
"""
