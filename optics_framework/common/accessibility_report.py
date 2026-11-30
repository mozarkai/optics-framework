"""The accessibility report as one self-contained HTML page; every value from a page is escaped."""

import re
from datetime import datetime
from html import escape
from typing import Any, Optional

IMPACTS = ("critical", "serious", "moderate", "minor")
_STANDARD = re.compile(r"^wcag2(\d?)(a+)$")

_CSS = """
:root{--bg:#f7f7f5;--card:#fff;--ink:#1c1c1a;--muted:#6b6b66;--line:#e4e3de;--good:#1f7a4d;--warn:#a15c00;--bad:#b42318;
--critical:#b42318;--serious:#c4320a;--moderate:#a15c00;--minor:#5b5b57;--code:#f1f0ec}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--card:#1d1d1b;--ink:#ecebe6;--muted:#9c9b95;--line:#2e2e2b;
--good:#5fcf95;--warn:#f0b44c;--bad:#ff7b6b;--critical:#ff7b6b;--serious:#ff9a62;--moderate:#f0b44c;--minor:#b5b4ae;--code:#262624}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1080px;margin:0 auto;padding:32px 16px 64px}h1{font-size:26px;margin:0}h2{font-size:18px;margin:40px 0 12px}
.meta{color:var(--muted);margin:4px 0 24px}.note{color:var(--muted);font-size:13px;margin-top:12px}
.summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px}
.tile b{display:block;font-size:30px;font-variant-numeric:tabular-nums}.tile span{color:var(--muted);font-size:13px}
.good{color:var(--good)}.warn{color:var(--warn)}.bad{color:var(--bad)}
.scroll{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
table{width:100%;border-collapse:collapse;min-width:640px}
th,td{text-align:left;padding:10px 12px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);font-weight:600}
td.n{text-align:right;font-variant-numeric:tabular-nums}tr:last-child td{border-bottom:0}
.url{color:var(--muted);font-size:13px;word-break:break-all}
.badge{display:inline-block;padding:1px 8px;border-radius:999px;font-size:12px;font-weight:600;border:1px solid currentColor}
.critical{color:var(--critical)}.serious{color:var(--serious)}.moderate{color:var(--moderate)}.minor{color:var(--minor)}
details{background:var(--card);border:1px solid var(--line);border-radius:10px;margin:10px 0}
summary{cursor:pointer;padding:12px 16px;font-weight:600}.body{padding:0 16px 12px}
.rule{border-top:1px solid var(--line);padding:12px 0}.rule h3{font-size:15px;margin:0 0 4px}
.node{background:var(--code);border-radius:6px;padding:8px 10px;margin:8px 0;font-size:13px}
code,pre{font:12px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace;white-space:pre-wrap;word-break:break-word;margin:0}
a{color:inherit}
"""


def _standard_label(standard: str) -> str:
    match = _STANDARD.match(standard)
    return f"WCAG 2.{match.group(1) or 0} {match.group(2).upper()}" if match else standard


def _score_class(score: Optional[int], issues: dict[str, int]) -> str:
    """Coloured by the worst violation first, so a high score never reads as fine beside a critical one."""
    if score is None:
        return ""
    if issues["critical"] or score < 50:
        return "bad"
    return "warn" if issues["serious"] or score < 90 else "good"


def _score(score: Optional[int], issues: dict[str, int]) -> str:
    return f'<b class="{_score_class(score, issues)}">{"–" if score is None else score}</b>'


def _link(url: str, text: str) -> str:
    """A link only for http(s): the page under test can tamper with what axe returns."""
    if url.startswith(("https://", "http://")):
        return f'<a href="{escape(url)}" rel="noreferrer">{escape(text)}</a>'
    return escape(text)


def _summary(report: dict[str, Any]) -> str:
    tiles = [f'<div class="tile">{_score(report["score"], report["issues"])}<span>Score</span></div>',
             f'<div class="tile"><b>{len(report["pages"])}</b><span>Pages</span></div>']
    tiles += [f'<div class="tile"><b class="{impact if report["issues"][impact] else ""}">{report["issues"][impact]}</b>'
              f'<span>{impact.title()}</span></div>' for impact in IMPACTS]
    return f'<section class="summary">{"".join(tiles)}</section>'


def _pages_table(pages: list[dict[str, Any]]) -> str:
    head = "".join(f'<th class="n">{impact.title()}</th>' for impact in IMPACTS)
    rows = []
    for index, page in enumerate(pages):
        counts = "".join(f'<td class="n">{page["issues"][impact] or ""}</td>' for impact in IMPACTS)
        rows.append(
            f'<tr><td><a href="#page-{index}">{escape(page["title"] or page["url"])}</a>'
            f'<div class="url">{escape(page["url"])}</div></td>'
            f'<td class="n">{_score(page["score"], page["issues"])}</td>{counts}<td class="n">{len(page["needs_review"]) or ""}</td></tr>'
        )
    return (f'<div class="scroll"><table><thead><tr><th>Page</th><th class="n">Score</th>{head}<th class="n">Review</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def _criteria_table(pages: list[dict[str, Any]]) -> str:
    criteria: dict[str, dict[str, Any]] = {}
    for page in pages:
        for finding in page["violations"]:
            for criterion in finding["criteria"]:
                entry = criteria.setdefault(criterion, {"level": finding["level"], "rules": set(), "pages": set()})
                entry["rules"].add(finding["rule"])
                entry["pages"].add(page["url"])
    if not criteria:
        return '<p class="note">No WCAG success criterion failed an automated check.</p>'
    order = sorted(criteria, key=lambda c: tuple(int(part) for part in c.split(".")))
    rows = "".join(
        f'<tr><td>{escape(c)}</td><td>{escape(criteria[c]["level"])}</td>'
        f'<td>{escape(", ".join(sorted(criteria[c]["rules"])))}</td><td class="n">{len(criteria[c]["pages"])}</td></tr>'
        for c in order
    )
    return ('<div class="scroll"><table><thead><tr><th>Criterion</th><th>Level</th><th>Rules</th><th class="n">Pages</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>')


def _finding(finding: dict[str, Any]) -> str:
    criteria = ", ".join(finding["criteria"])
    nodes = "".join(
        f'<div class="node"><code>{escape(node["target"])}</code><pre>{escape(node["html"])}</pre>'
        f'<pre class="note">{escape(node["fix"])}</pre></div>'
        for node in finding["nodes"]
    )
    more = finding["count"] - len(finding["nodes"])
    return (
        f'<div class="rule"><h3>{_link(finding["help_url"], finding["help"] or finding["rule"])}</h3>'
        f'<span class="badge {finding["impact"]}">{finding["impact"]}</span> '
        f'<span class="url">{escape(finding["rule"])}{" · WCAG " + escape(criteria) if criteria else ""}'
        f' · {finding["count"]} element(s)</span>{nodes}'
        f'{f"<p class=note>{more} more not listed.</p>" if more > 0 else ""}</div>'
    )


def _page_detail(index: int, page: dict[str, Any]) -> str:
    violations = "".join(map(_finding, page["violations"])) or '<p class="note">No violations.</p>'
    review = ""
    if page["needs_review"]:
        review = (f'<details><summary>Needs review ({len(page["needs_review"])})</summary>'
                  f'<div class="body">{"".join(map(_finding, page["needs_review"]))}</div></details>')
    return (
        f'<details id="page-{index}"><summary>{escape(page["title"] or page["url"])} · score '
        f'{"–" if page["score"] is None else page["score"]}</summary><div class="body">'
        f'<div class="url">{escape(page["url"])}</div>{violations}{review}</div></details>'
    )


def render_html(report: dict[str, Any]) -> str:
    pages = report["pages"]
    title = f'{report["name"]} accessibility'
    meta = " · ".join(filter(None, [
        _standard_label(report["standard"]), report["engine"], datetime.now().strftime("%Y-%m-%d %H:%M"),
    ]))
    details = "".join(_page_detail(index, page) for index, page in enumerate(pages))
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)}</title>'
        f'<style>{_CSS}</style></head><body><main><h1>{escape(title)}</h1><p class="meta">{escape(meta)}</p>'
        f'{_summary(report)}'
        '<p class="note">Automated checks cover part of WCAG. Items under review, and criteria no rule checks, '
        'need a manual review.</p>'
        f'<h2>Pages</h2>{_pages_table(pages)}<h2>Failed WCAG criteria</h2>{_criteria_table(pages)}'
        f'<h2>Details</h2>{details}</main></body></html>'
    )
