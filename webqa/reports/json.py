"""JSON reports.

The machine-readable form: the bug collection plus, when available, the run it
was built from. Nothing is summarised away, so a CI job can assert on any
field the terminal shows.
"""

from __future__ import annotations

import json

from webqa.reports.models import BugCollection
from webqa.tests.results import RunSummary


def render(collection: BugCollection, summary: RunSummary | None = None) -> str:
    payload = {
        "schema_version": collection.schema_version,
        "generated_at": collection.generated_at,
        "run": summary.to_dict() if summary is not None else None,
        "bugs": [bug.to_dict() for bug in collection.sorted_bugs()],
        "counts": {
            "tests_run": collection.tests_run,
            "passed": collection.tests_passed,
            "failed": collection.tests_failed,
            "errored": collection.tests_errored,
            "skipped": collection.tests_skipped,
            "by_severity": collection.counts(),
        },
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
