"""HTML reports.

A single self-contained file: no network requests, no bundled assets, so it
opens from disk and survives being emailed. Screenshots are linked relative to
the report's own location rather than embedded, which keeps a report with
dozens of failures small enough to open.
"""

from __future__ import annotations

import html
import os
from pathlib import Path

from webqa.reports.models import SEVERITY_ORDER, BugCollection, BugReport, BugStatus
from webqa.tests.results import Outcome, RunSummary, Verdict

STYLE = """
:root { color-scheme: light dark; --fg:#1c2024; --bg:#ffffff; --muted:#5b6672;
  --line:#e2e6ea; --card:#f7f9fb; --crit:#b3121f; --high:#c2410c; --med:#a16207;
  --low:#4b5563; --pass:#15803d; --fail:#b3121f; }
@media (prefers-color-scheme: dark) {
  :root { --fg:#e6e9ec; --bg:#14171a; --muted:#9aa4ae; --line:#2a3037;
    --card:#1b1f24; --crit:#ff6b6b; --high:#ff9f45; --med:#e8c547; --low:#9aa4ae;
    --pass:#4ade80; --fail:#ff6b6b; }
}
* { box-sizing: border-box; }
body { margin:0; padding:2rem 1.25rem 4rem; background:var(--bg); color:var(--fg);
  font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; }
main { max-width: 960px; margin: 0 auto; }
h1 { font-size:1.6rem; margin:0 0 .25rem; }
h2 { font-size:1.15rem; margin:2.5rem 0 .75rem; padding-bottom:.4rem;
  border-bottom:1px solid var(--line); }
h3 { font-size:1rem; margin:0 0 .5rem; }
.meta { color:var(--muted); font-size:.9rem; margin-bottom:1.5rem; }
.tiles { display:flex; flex-wrap:wrap; gap:.75rem; margin:1rem 0; }
.tile { flex:1 1 7rem; background:var(--card); border:1px solid var(--line);
  border-radius:8px; padding:.75rem .9rem; }
.tile .n { font-size:1.5rem; font-weight:600; }
.tile .l { color:var(--muted); font-size:.8rem; text-transform:uppercase;
  letter-spacing:.04em; }
.bug { background:var(--card); border:1px solid var(--line); border-left-width:4px;
  border-radius:8px; padding:1rem 1.1rem; margin:0 0 1rem; }
.bug.critical { border-left-color:var(--crit); }
.bug.high { border-left-color:var(--high); }
.bug.medium { border-left-color:var(--med); }
.bug.low { border-left-color:var(--low); }
.tag { display:inline-block; font-size:.72rem; text-transform:uppercase;
  letter-spacing:.05em; padding:.15rem .45rem; border:1px solid var(--line);
  border-radius:4px; margin-right:.35rem; color:var(--muted); }
.tag.critical { color:var(--crit); } .tag.high { color:var(--high); }
.tag.medium { color:var(--med); } .tag.low { color:var(--low); }
ul { margin:.35rem 0 .75rem; padding-left:1.1rem; }
li { margin:.15rem 0; }
code, pre { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:.85rem; }
pre { background:var(--bg); border:1px solid var(--line); border-radius:6px;
  padding:.6rem .75rem; overflow-x:auto; }
table { width:100%; border-collapse:collapse; font-size:.9rem; }
th, td { text-align:left; padding:.4rem .5rem; border-bottom:1px solid var(--line); }
th { color:var(--muted); font-weight:600; font-size:.8rem; text-transform:uppercase; }
.pass { color:var(--pass); font-weight:600; } .fail { color:var(--fail); font-weight:600; }
.dim { color:var(--muted); }
img.shot { max-width:100%; border:1px solid var(--line); border-radius:6px; margin:.5rem 0; }
a { color:inherit; }
"""


def render(
    collection: BugCollection,
    summary: RunSummary | None = None,
    output_path: Path | None = None,
    project_root: Path | None = None,
) -> str:
    """The full report as a standalone HTML document.

    *output_path* and *project_root* are used to make evidence links relative
    to where the report will live; without them, links are omitted rather than
    written as paths that would not resolve.
    """
    parts = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>WebQA report — {_e(collection.project_name or 'run')}</title>",
        f"<style>{STYLE}</style></head><body><main>",
        "<h1>WebQA report</h1>",
        _meta(collection),
        _summary(collection),
        _bugs(collection, output_path, project_root),
    ]
    if summary is not None:
        parts.append(_coverage(summary))
        parts.append(_results(summary))
    parts.append("</main></body></html>")
    return "\n".join(part for part in parts if part)


def _meta(collection: BugCollection) -> str:
    bits = []
    if collection.project_name:
        bits.append(_e(collection.project_name))
    if collection.target_url:
        bits.append(_e(collection.target_url))
    bits.append(f"run {_e(collection.run_id or 'unknown')}")
    bits.append(_e(collection.generated_at))
    return f'<p class="meta">{" · ".join(bits)}</p>'


def _summary(collection: BugCollection) -> str:
    counts = collection.counts()
    tiles = [
        ("Tests", collection.tests_run, ""),
        ("Passed", collection.tests_passed, "pass"),
        ("Failed", collection.tests_failed, "fail"),
        ("Errored", collection.tests_errored, "fail"),
        ("Skipped", collection.tests_skipped, "dim"),
    ]
    cells = "".join(
        f'<div class="tile"><div class="n {style}">{value}</div>'
        f'<div class="l">{_e(label)}</div></div>'
        for label, value, style in tiles
    )
    severity_cells = "".join(
        f'<div class="tile"><div class="n {level.value}">{counts[level.value]}</div>'
        f'<div class="l">{level.value}</div></div>'
        for level in SEVERITY_ORDER
    )
    return (
        f"<h2>Summary</h2><div class='tiles'>{cells}</div>"
        f"<div class='tiles'>{severity_cells}</div>"
    )


def _bugs(
    collection: BugCollection, output_path: Path | None, project_root: Path | None
) -> str:
    if not collection.bugs:
        return "<h2>Bugs</h2><p class='dim'>No bugs were reported for this run.</p>"

    blocks = ["<h2>Bugs</h2>"]
    for bug in collection.sorted_bugs():
        blocks.append(_bug(bug, output_path, project_root))
    return "".join(blocks)


def _bug(bug: BugReport, output_path: Path | None, project_root: Path | None) -> str:
    parts = [
        f'<section class="bug {bug.severity.value}">',
        f"<h3>{_e(bug.id)} — {_e(bug.title)}</h3>",
        f'<p><span class="tag {bug.severity.value}">{bug.severity.value}</span>'
        f'<span class="tag">{_e(bug.confidence.value)}</span>'
        f'<span class="tag">{_e(bug.category)}</span>'
        f'<span class="dim">found by {_e(", ".join(bug.test_ids))}</span></p>',
    ]
    if bug.status is BugStatus.NOT_REPRODUCED:
        parts.append('<p class="dim">Not reproduced in the latest run.</p>')
    if bug.expected:
        parts.append(f"<p><strong>Expected:</strong> {_e(bug.expected)}</p>")
    parts.append(_list("Observed", bug.observed))
    parts.append(_list("Why", [line for line in bug.explanation if line]))
    parts.append(_list("Source", [str(ref) for ref in bug.sources], code=True))
    parts.append(_block("Network", bug.network))
    parts.append(_block("Console", [line[:400] for line in bug.console]))

    link = _relative(bug.screenshot, output_path, project_root)
    if link:
        parts.append(
            f'<p><strong>Screenshot:</strong></p><a href="{_e(link)}">'
            f'<img class="shot" src="{_e(link)}" alt="screenshot for {_e(bug.id)}"></a>'
        )
    evidence = _relative(bug.evidence_dir, output_path, project_root)
    if evidence:
        parts.append(
            f'<p class="dim">Evidence: <a href="{_e(evidence)}">'
            f"<code>{_e(bug.evidence_dir)}</code></a></p>"
        )
    parts.append("</section>")
    return "".join(part for part in parts if part)


def _results(summary: RunSummary) -> str:
    rows = []
    for result in summary.results:
        style = "pass" if result.outcome is Outcome.PASSED else (
            "dim" if result.outcome is Outcome.SKIPPED else "fail"
        )
        rows.append(
            f"<tr><td><code>{_e(result.test_id)}</code></td><td>{_e(result.name)}</td>"
            f'<td class="{style}">{result.outcome.value.upper()}</td>'
            f"<td>{result.duration_ms:.0f}ms</td></tr>"
        )
    return (
        "<h2>Test results</h2><table><thead><tr><th>Test</th><th>Name</th>"
        f"<th>Result</th><th>Duration</th></tr></thead><tbody>{''.join(rows)}"
        "</tbody></table>"
    )


def _coverage(summary: RunSummary) -> str:
    """Every control used, and the API requests no test caused."""
    out = ""
    used = summary.interactions()
    if used:
        styles = {Verdict.BROKEN: "fail", Verdict.NOT_TESTED: "dim"}
        rows = "".join(
            f"<tr><td><code>{_e(i.page)}</code></td><td>{_e(i.control)}</td>"
            f'<td class="{styles.get(i.verdict, "pass")}">{_e(i.verdict.label)}</td>'
            f"<td>{_e(i.detail)}</td></tr>"
            for i in used
        )
        out += (
            "<h2>Buttons and actions</h2><table><thead><tr><th>Page</th><th>Control</th>"
            f"<th>Result</th><th>Detail</th></tr></thead><tbody>{rows}</tbody></table>"
        )
    coverage = summary.coverage
    if coverage is not None:
        total = len(coverage.api_exercised) + len(coverage.api_missed)
        out += (
            f"<h2>API requests</h2><p>{len(coverage.api_exercised)} of {total} requests in "
            "the source were sent.</p>"
        ) + _list("Never sent", coverage.api_missed, code=True)
    return out


# -- helpers --------------------------------------------------------------


def _list(title: str, items: list[str], code: bool = False) -> str:
    if not items:
        return ""
    rendered = "".join(
        f"<li><code>{_e(item)}</code></li>" if code else f"<li>{_e(item)}</li>"
        for item in items
    )
    return f"<p><strong>{_e(title)}:</strong></p><ul>{rendered}</ul>"


def _block(title: str, lines: list[str]) -> str:
    if not lines:
        return ""
    body = _e("\n".join(lines))
    return f"<p><strong>{_e(title)}:</strong></p><pre>{body}</pre>"


def _relative(
    target: str | None, output_path: Path | None, project_root: Path | None
) -> str | None:
    """A link from the report to a project-relative path, or nothing."""
    if not target or output_path is None or project_root is None:
        return None
    absolute = Path(project_root) / target
    if not absolute.exists():
        return None
    return os.path.relpath(absolute, Path(output_path).parent).replace(os.sep, "/")


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)
