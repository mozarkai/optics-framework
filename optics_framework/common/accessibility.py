"""axe-core audits of the web pages a run visits, scored as the weighted share of applicable rules that pass."""

import json
import os
import re
from dataclasses import dataclass, field
from functools import cache
from importlib.resources import files
from statistics import mean
from typing import Any, Literal, Optional, Protocol
from urllib.parse import urlsplit, urlunsplit

from optics_framework.common.accessibility_report import render_html
from optics_framework.common.config_handler import AccessibilityConfig
from optics_framework.common.logging_config import execution_logger, internal_logger, mask_secrets

WEIGHTS = {"minor": 1, "moderate": 3, "serious": 7, "critical": 10}
NODES_KEPT = 25
HTML_KEPT = 300
AUDIT_TIMEOUT_S = 30
AXE_LOADED_JS = "typeof window.axe === 'object' && typeof window.axe.run === 'function'"
# Reduced in the page: a raw axe result can run to megabytes, and drivers log what a script returns.
AUDIT_JS = """async (tags) => {
    const impacts = Object.fromEntries(axe._audit.rules.map(rule => [rule.id, rule.impact]));
    const result = await axe.run(document, {
        runOnly: {type: 'tag', values: tags}, resultTypes: ['violations', 'incomplete'],
    });
    const node = n => ({
        target: n.target.flat(Infinity).join(' >>> '), html: n.html.slice(0, %d), fix: n.failureSummary || '',
    });
    const rules = (outcome, list) => list.map(r => ({
        rule: r.id, outcome, impact: r.impact || impacts[r.id], help: r.help, help_url: r.helpUrl,
        tags: r.tags.filter(tag => tag.startsWith('wcag')),
        count: outcome === 'pass' ? 0 : r.nodes.length,
        nodes: outcome === 'pass' ? [] : r.nodes.slice(0, %d).map(node),
    }));
    return {
        title: document.title, engine: axe.version,
        rules: [...rules('fail', result.violations), ...rules('review', result.incomplete), ...rules('pass', result.passes)],
    };
}""" % (HTML_KEPT, NODES_KEPT)
ACCESSIBILITY_CASE = "Accessibility"
REPORT_JSON = "accessibility.json"
REPORT_HTML = "accessibility.html"
_CRITERION = re.compile(r"^wcag(\d)(\d)(\d+)$")
_LEVEL = re.compile(r"^wcag2\d?(a{1,3})$")
_WEB_SCHEMES = ("http", "https", "file")


@cache
def axe_source() -> str:
    return (files("optics_framework.common") / "vendor" / "axe-core" / "axe.min.js").read_text(encoding="utf-8")


class PageAuditor(Protocol):
    def current_url(self) -> str: ...

    def audit_accessibility(self, tags: list[str]) -> dict[str, Any]: ...


@dataclass(frozen=True)
class Finding:
    rule: str
    outcome: Literal["fail", "review", "pass"]
    impact: str
    help: str
    help_url: str
    criteria: tuple[str, ...]
    level: str
    count: int
    nodes: tuple[dict[str, str], ...]

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> "Finding":
        tags = raw.get("tags") or []
        levels = [m.group(1).upper() for m in map(_LEVEL.match, tags) if m]
        return cls(
            rule=raw["rule"],
            outcome=raw["outcome"],
            impact=raw.get("impact") if raw.get("impact") in WEIGHTS else "minor",
            help=raw.get("help", ""),
            help_url=raw.get("help_url", ""),
            criteria=tuple(".".join(m.groups()) for m in map(_CRITERION.match, tags) if m),
            level=min(levels, key=len, default=""),
            count=int(raw.get("count", 0)),
            nodes=tuple(
                {key: mask_secrets(str(node.get(key, ""))) for key in ("target", "html", "fix")}
                for node in raw.get("nodes") or []
            ),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "rule": self.rule, "impact": self.impact, "help": self.help, "help_url": self.help_url,
            "criteria": list(self.criteria), "level": self.level, "count": self.count, "nodes": list(self.nodes),
        }


@dataclass(frozen=True)
class PageAudit:
    url: str
    title: str
    findings: tuple[Finding, ...]

    @property
    def violations(self) -> list[Finding]:
        return [f for f in self.findings if f.outcome == "fail"]

    @property
    def needs_review(self) -> list[Finding]:
        return [f for f in self.findings if f.outcome == "review"]

    @property
    def score(self) -> Optional[int]:
        """A rule with any violation fails; rules that only need review, or match nothing, are not scored."""
        failed = {f.rule: f.impact for f in self.violations}
        passed = {f.rule: f.impact for f in self.findings if f.outcome == "pass" and f.rule not in failed}
        total = sum(WEIGHTS[impact] for impact in (*failed.values(), *passed.values()))
        return round(100 * sum(WEIGHTS[impact] for impact in passed.values()) / total) if total else None

    def issues(self) -> dict[str, int]:
        counts = dict.fromkeys(WEIGHTS, 0)
        for finding in self.violations:
            counts[finding.impact] += finding.count
        return counts

    def to_json(self) -> dict[str, Any]:
        return {
            "url": self.url, "title": self.title, "score": self.score, "issues": self.issues(),
            "violations": [f.to_json() for f in self.violations],
            "needs_review": [f.to_json() for f in self.needs_review],
            "passed": sorted({f.rule for f in self.findings if f.outcome == "pass"} - {f.rule for f in self.violations}),
        }


def page_of(url: str) -> Optional[str]:
    """The page a URL shows: no credentials or query, so a token in either stays out of the report."""
    parts = urlsplit(url)
    if parts.scheme not in _WEB_SCHEMES:
        return None
    host = f"{parts.hostname}:{parts.port}" if parts.port else parts.hostname or ""
    return urlunsplit((parts.scheme, host, parts.path, "", parts.fragment))


@dataclass
class AccessibilityAudit:
    config: AccessibilityConfig
    auditor: PageAuditor
    pages: dict[str, PageAudit] = field(default_factory=dict, init=False)
    engine: str = field(default="", init=False)

    def visit(self) -> None:
        """Audit the page in front once per run; a failed audit is logged, tried again at the next step, and never fails one."""
        page = None
        try:
            page = page_of(self.auditor.current_url())
            if page is None or page in self.pages:
                return
            raw = self.auditor.audit_accessibility(self.config.tags)
            self.engine = str(raw.get("engine", ""))
            audit = PageAudit(page, mask_secrets(str(raw.get("title", ""))), tuple(map(Finding.parse, raw["rules"])))
            self.pages[page] = audit
            execution_logger.info("Accessibility score %s for %s", audit.score, page)
        except Exception as e:
            internal_logger.warning("Accessibility audit of %s skipped: %s", page or "the current page", e)

    @property
    def score(self) -> Optional[int]:
        scores = [page.score for page in self.pages.values() if page.score is not None]
        return round(mean(scores)) if scores else None

    def breaches(self) -> list[str]:
        """One line per page with a violation at ``fail_on`` or worse."""
        if self.config.fail_on is None:
            return []
        floor = WEIGHTS[self.config.fail_on]
        lines = []
        for page in self.pages.values():
            rules = [f"{f.rule} ({f.impact})" for f in page.violations if WEIGHTS[f.impact] >= floor]
            if rules:
                lines.append(f"{page.url}: {', '.join(rules)}")
        return lines

    def to_json(self, name: str) -> dict[str, Any]:
        issues = dict.fromkeys(WEIGHTS, 0)
        for page in self.pages.values():
            for impact, count in page.issues().items():
                issues[impact] += count
        return {
            "name": name, "standard": self.config.standard, "engine": f"axe-core {self.engine}".strip(),
            "score": self.score, "issues": issues, "pages": [page.to_json() for page in self.pages.values()],
        }

    def write(self, output_dir: str, name: str) -> None:
        report = self.to_json(name)
        os.makedirs(output_dir, exist_ok=True)
        with open(os.path.join(output_dir, REPORT_JSON), "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
        with open(os.path.join(output_dir, REPORT_HTML), "w", encoding="utf-8") as f:
            f.write(render_html(report))
        execution_logger.info(
            "Accessibility score %s over %d page(s): %s", report["score"], len(self.pages),
            os.path.join(output_dir, REPORT_HTML),
        )


def start_audit(config: Optional[AccessibilityConfig], drivers: Any) -> Optional[AccessibilityAudit]:
    """The run's audit when ``config`` asks for one and an enabled driver can run axe in a page."""
    if config is None:
        return None
    auditor = next((d for d in getattr(drivers, "instances", None) or [] if d.supports("audit_accessibility")), None)
    if auditor is None:
        internal_logger.warning("Accessibility audit is on, but no enabled driver shows web pages (playwright, selenium).")
        return None
    return AccessibilityAudit(config, auditor)
