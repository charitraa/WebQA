"""Which of the application's API requests a run exercised.

The list to compare against comes from the source, so a request that no test
ever caused is visible as a gap rather than silently absent.
"""

from __future__ import annotations

from webqa.analyzer.models import Confidence, ProjectAnalysis
from webqa.browser.network import NetworkRecord, paths_match
from webqa.tests.results import RunCoverage


class Coverage:
    """Collects the distinct requests seen across a whole run."""

    def __init__(self) -> None:
        self._seen: set[tuple[str, str]] = set()

    def add(self, records: list[NetworkRecord]) -> None:
        self._seen |= {(r.method.upper(), r.path) for r in records if r.is_api}

    def summarise(self, analysis: ProjectAnalysis | None) -> RunCoverage | None:
        if analysis is None:
            return None
        known = {
            (call.method.upper(), _path(call.url_template))
            for call in analysis.api_calls
            if call.url_confidence is not Confidence.UNKNOWN
        }
        if not known:
            return None
        coverage = RunCoverage()
        for method, path in sorted(known, key=lambda item: (item[1], item[0])):
            exercised = any(
                method == seen_method and _same(seen_path, path, known)
                for seen_method, seen_path in self._seen
            )
            target = coverage.api_exercised if exercised else coverage.api_missed
            target.append(f"{method} {path}")
        return coverage


def _path(url: str) -> str:
    if url.startswith(("http://", "https://")):
        return "/" + url.split("/", 3)[-1].split("?", 1)[0]
    return url.split("?", 1)[0]


def _same(seen: str, pattern: str, known: set[tuple[str, str]]) -> bool:
    """Whether *seen* is *pattern*, and not a more literal path it also fits.

    ``/staff/departments/`` fits ``/staff/:id/`` too, but belongs to its own
    entry when the source has one.
    """
    if not paths_match(seen, pattern):
        return False
    if ":" not in pattern:
        return True
    return not any(
        ":" not in other and other != pattern and paths_match(seen, other) for _, other in known
    )
