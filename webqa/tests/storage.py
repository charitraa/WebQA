"""Reading and writing test plans on disk.

Plans live in ``.webqa/tests/plan.json`` so they can be reviewed, edited by
hand and committed alongside the code they test.
"""

from __future__ import annotations

import json
from pathlib import Path

from webqa.config.models import WebQAConfig
from webqa.tests.models import TestPlan
from webqa.util.logging import get_logger

log = get_logger("tests.storage")

PLAN_FILENAME = "plan.json"


def plan_path(config: WebQAConfig) -> Path:
    return config.tests_dir / PLAN_FILENAME


def save_plan(plan: TestPlan, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(plan.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def load_plan(path: Path) -> TestPlan | None:
    """Load a plan, or ``None`` when absent or unreadable."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("could not read the test plan at %s: %s", path, exc)
        return None
    try:
        return TestPlan.model_validate(data)
    except Exception as exc:  # noqa: BLE001 - schema drift must not crash the CLI
        log.warning("the test plan at %s is not compatible: %s", path, exc)
        return None
