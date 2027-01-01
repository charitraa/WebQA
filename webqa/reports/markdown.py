"""Markdown reports.

The report is written from the bug collection and the run it came from. Every
number in it is counted from real results, and every bug shows the confidence
of its explanation next to the explanation itself, so a reader can tell a
proven defect from a lead.
"""

from __future__ import annotations

from webqa.reports.models import SEVERITY_ORDER, BugCollection, BugReport, BugStatus
from webqa.tests.results import Outcome, RunSummary

STATUS_MARK = {
    Outcome.PASSED: "PASS",
    Outcome.FAILED: "FAIL",
    Outcome.ERROR: "ERROR",
    Outcome.SKIPPED: "SKIP",
}


def render(collection: BugCollection, summary: RunSummary | None = None) -> str:
    """The full report as Markdown."""
    lines: list[str] = ["# WebQA report", ""]
    if collection.project_name:
        lines.append(f"**Project:** {collection.project_name}  ")
    if collection.target_url:
        lines.append(f"**Target:** {collection.target_url}  ")
    lines.append(f"**Run:** {collection.run_id or 'unknown'}  ")
    lines.append(f"**Generated:** {collection.generated_at}")
    lines.append("")

    lines += _summary_section(collection)
    lines += _bugs_section(collection)
    if summary is not None:
        lines += _coverage_section(summary)
        lines += _results_section(summary)
    return "\n".join(lines).rstrip() + "\n"


def _summary_section(collection: BugCollection) -> list[str]:
    counts = collection.counts()
    lines = ["## Summary", ""]
    lines += [
        f"- Tests run: **{collection.tests_run}**",
        f"- Passed: **{collection.tests_passed}**",
        f"- Failed: **{collection.tests_failed}**",
        f"- Errored: **{collection.tests_errored}**",
        f"- Skipped: **{collection.tests_skipped}**",
        "",
        "| Severity | Bugs |",
        "|----------|------|",
    ]
    for severity in SEVERITY_ORDER:
        lines.append(f"| {severity.value} | {counts[severity.value]} |")
    lines.append("")
    if not collection.bugs:
        lines += ["No bugs were reported for this run.", ""]
    return lines


def _bugs_section(collection: BugCollection) -> list[str]:
    if not collection.bugs:
        return []
    lines = ["## Bugs", ""]
    for bug in collection.sorted_bugs():
        lines += _bug(bug)
    return lines


def _bug(bug: BugReport) -> list[str]:
    lines = [f"### {bug.id} — {bug.title}", ""]
    lines.append(
        f"**Severity:** {bug.severity.value}  |  **Confidence:** {bug.confidence.value}"
        f"  |  **Category:** {bug.category}"
    )
    if bug.status is BugStatus.NOT_REPRODUCED:
        lines.append("")
        lines.append("> Not reproduced in the latest run.")
    lines.append("")
    lines.append(f"**Found by:** {', '.join(bug.test_ids)}")
    if bug.times_seen > 1:
        lines.append(f"**Seen in:** {bug.times_seen} runs")
    lines.append("")

    if bug.expected:
        lines += [f"**Expected:** {bug.expected}", ""]
    if bug.observed:
        lines += ["**Observed:**", ""]
        lines += [f"- {line}" for line in bug.observed]
        lines.append("")
    if bug.explanation:
        lines += ["**Why:**", ""]
        lines += [f"- {line}" for line in bug.explanation if line]
        lines.append("")
    if bug.sources:
        lines += ["**Source:**", ""]
        lines += [f"- `{ref}`" for ref in bug.sources]
        lines.append("")
    if bug.network:
        lines += ["**Network:**", "", "```text"]
        lines += list(bug.network)
        lines += ["```", ""]
    if bug.console:
        lines += ["**Console:**", "", "```text"]
        lines += [line[:300] for line in bug.console]
        lines += ["```", ""]
    if bug.evidence_dir:
        lines += [f"**Evidence:** `{bug.evidence_dir}`", ""]
    if bug.git_commit:
        branch = f" ({bug.git_branch})" if bug.git_branch else ""
        lines += [f"**Commit:** `{bug.git_commit}`{branch}", ""]
    return lines


def _coverage_section(summary: RunSummary) -> list[str]:
    """Every control used, and the API requests no test caused."""
    lines: list[str] = []
    used = summary.interactions()
    if used:
        lines += ["## Buttons and actions", "", "| Page | Control | Result | Detail |",
                  "|---|---|---|---|"]
        for item in used:
            cells = (item.page, item.control, item.verdict.label, item.detail)
            lines.append("| " + " | ".join(c.replace("|", "\\|") for c in cells) + " |")
        lines.append("")
    coverage = summary.coverage
    if coverage is not None:
        total = len(coverage.api_exercised) + len(coverage.api_missed)
        lines += ["## API requests", "",
                  f"{len(coverage.api_exercised)} of {total} requests in the source were sent.", ""]
        if coverage.api_missed:
            lines += ["Never sent:", "", *(f"- `{line}`" for line in coverage.api_missed), ""]
    return lines


def _results_section(summary: RunSummary) -> list[str]:
    lines = ["## Test results", "", "| Test | Name | Result | Duration |", "|---|---|---|---|"]
    for result in summary.results:
        lines.append(
            f"| {result.test_id} | {result.name} | "
            f"{STATUS_MARK[result.outcome]} | {result.duration_ms:.0f}ms |"
        )
    lines.append("")
    if summary.seed is not None:
        lines += [f"Replay this run with `webqa test --seed {summary.seed}`.", ""]
    return lines
