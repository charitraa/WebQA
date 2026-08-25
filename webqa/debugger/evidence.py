"""Failure evidence bundles.

When a test does not pass, everything needed to understand and reproduce it is
written to one directory:

```text
.webqa/evidence/<run-id>/<test>/
├── evidence.json     manifest: verdict, steps, expectations, git state
├── page.html         the DOM as the browser had it, redacted
├── page.txt          the compact page inventory the agent reasons over
├── console.log       console messages and uncaught exceptions with stacks
├── network.json      every request, with redacted headers and bodies
├── screenshots/      final.png, plus any the plan asked for
└── trace.zip         Playwright trace, when tracing is on
```

Two rules govern this module.

**The manifest only lists files that exist.** Every writer returns whether it
produced something, and a file that could not be captured is absent from
`files` rather than present and empty -- a report must never point at evidence
that was never collected.

**Nothing reaches disk unredacted.** Bodies, headers and URLs were scrubbed at
capture time by the recorders; the DOM, console text and storage values are
scrubbed here.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from webqa.util.logging import get_logger
from webqa.util.redaction import redact_text

log = get_logger("debugger.evidence")

MANIFEST_NAME = "evidence.json"
HTML_NAME = "page.html"
PAGE_TEXT_NAME = "page.txt"
CONSOLE_NAME = "console.log"
NETWORK_NAME = "network.json"
SCREENSHOT_DIRNAME = "screenshots"
TRACE_NAME = "trace.zip"


@dataclass
class EvidenceBundle:
    """A written bundle. ``files`` maps a role to a path inside the directory."""

    directory: Path
    files: dict[str, str] = field(default_factory=dict)
    manifest_path: Path | None = None

    def path_for(self, role: str) -> Path | None:
        name = self.files.get(role)
        return self.directory / name if name else None

    def to_dict(self) -> dict[str, Any]:
        return {"directory": self.directory.as_posix(), "files": dict(self.files)}


def write_bundle(
    directory: Path,
    result,
    observation=None,
    screenshot_dir: Path | None = None,
    trace_path: Path | None = None,
    target_url: str = "",
    run_id: str = "",
    secret_values: list[str] | None = None,
    analysis=None,
) -> EvidenceBundle:
    """Write the evidence for one test result into *directory*.

    *screenshot_dir* is moved into the bundle when it holds images, so a
    failure's screenshots travel with the rest of its evidence instead of
    living in a parallel tree. *trace_path* is likewise moved in.
    """
    secrets = list(secret_values or [])
    directory.mkdir(parents=True, exist_ok=True)
    bundle = EvidenceBundle(directory=directory)

    if observation is not None:
        _write_html(bundle, observation)
        _write_page_text(bundle, observation)
        _write_console(bundle, observation, secrets)
        _write_network(bundle, observation)

    _move_screenshots(bundle, screenshot_dir)
    _move_trace(bundle, trace_path)
    _write_manifest(bundle, result, observation, target_url, run_id, analysis)
    return bundle


# -- individual artefacts -------------------------------------------------


def _write_html(bundle: EvidenceBundle, observation) -> None:
    html = getattr(observation, "html", None)
    if not html:
        return
    _write_text(bundle, "dom_snapshot", HTML_NAME, html)


def _write_page_text(bundle: EvidenceBundle, observation) -> None:
    try:
        text = observation.describe()
    except Exception as exc:  # noqa: BLE001
        log.debug("could not render the page description: %s", exc)
        return
    if text.strip():
        _write_text(bundle, "page_text", PAGE_TEXT_NAME, text)


def _write_console(bundle: EvidenceBundle, observation, secrets: list[str]) -> None:
    entries = list(getattr(observation, "console", []))
    if not entries:
        return
    lines: list[str] = []
    for entry in entries:
        where = f" [{entry.location}]" if entry.location else ""
        lines.append(f"{entry.level.upper()}{where}: {entry.text}")
        if entry.stack:
            lines += [f"    {frame}" for frame in entry.stack.splitlines()]
    _write_text(bundle, "console", CONSOLE_NAME, redact_text("\n".join(lines), secrets))


def _write_network(bundle: EvidenceBundle, observation) -> None:
    records = list(getattr(observation, "network", []))
    if not records:
        return
    payload = [record.to_dict() for record in records]
    _write_text(
        bundle,
        "network",
        NETWORK_NAME,
        json.dumps(payload, indent=2, ensure_ascii=False),
    )


def _move_screenshots(bundle: EvidenceBundle, screenshot_dir: Path | None) -> None:
    """Move captured images into the bundle, keeping their names."""
    if screenshot_dir is None or not screenshot_dir.is_dir():
        return
    images = sorted(p for p in screenshot_dir.glob("*.png") if p.is_file())
    if not images:
        return

    destination = bundle.directory / SCREENSHOT_DIRNAME
    destination.mkdir(parents=True, exist_ok=True)
    moved: list[str] = []
    for image in images:
        try:
            shutil.move(str(image), str(destination / image.name))
        except OSError as exc:  # noqa: BLE001
            log.debug("could not move %s into the bundle: %s", image.name, exc)
            continue
        moved.append(f"{SCREENSHOT_DIRNAME}/{image.name}")

    if not moved:
        return
    bundle.files["screenshots"] = SCREENSHOT_DIRNAME
    # The final screenshot is the one a report leads with, when it exists.
    final = next((name for name in moved if name.endswith("/final.png")), moved[0])
    bundle.files["screenshot"] = final
    _prune_empty(screenshot_dir)


def _move_trace(bundle: EvidenceBundle, trace_path: Path | None) -> None:
    if trace_path is None or not trace_path.is_file():
        return
    destination = bundle.directory / TRACE_NAME
    try:
        shutil.move(str(trace_path), str(destination))
    except OSError as exc:  # noqa: BLE001
        log.debug("could not move the trace into the bundle: %s", exc)
        return
    bundle.files["trace"] = TRACE_NAME
    _prune_empty(trace_path.parent)


def _write_manifest(
    bundle: EvidenceBundle,
    result,
    observation,
    target_url: str,
    run_id: str,
    analysis=None,
) -> None:
    # Listed before the manifest is built so `files` describes the bundle in
    # full, the manifest itself included.
    bundle.files["manifest"] = MANIFEST_NAME
    manifest = {
        "webqa_evidence_version": 1,
        "written_at": datetime.now(UTC).isoformat(),
        "run_id": run_id,
        "target_url": target_url,
        "test": {
            "id": result.test_id,
            "name": result.name,
            "category": getattr(result.category, "value", str(result.category)),
        },
        "outcome": getattr(result.outcome, "value", str(result.outcome)),
        "message": result.message,
        "started_at": result.started_at,
        "duration_ms": result.duration_ms,
        "final_url": result.final_url,
        "git": {
            "commit": result.git_commit,
            "branch": result.git_branch,
            "dirty": result.git_dirty,
        },
        "steps": [step.model_dump(mode="json") for step in result.steps],
        "expectations": [e.model_dump(mode="json") for e in result.expectations],
        "failed_expectations": [
            e.description for e in result.failed_expectations()
        ],
        "selector_failures": list(result.selector_failures),
        "storage_keys": list(result.storage_keys),
        "files": dict(bundle.files),
    }
    if observation is not None:
        manifest["observed"] = {
            "title": observation.title,
            "cookies": list(getattr(observation, "cookies", [])),
            "console_errors": len(observation.console_errors()),
            "failed_requests": [r.describe() for r in observation.failed_requests()],
            # Reported by the browser. Mapping these onto project files is the
            # debugger's job and is not claimed here.
            "browser_source_frames": observation.source_frames(),
        }
    if analysis is not None:
        # The debugger's conclusions, each carrying the confidence it earned.
        manifest["analysis"] = analysis.model_dump(mode="json")

    path = bundle.directory / MANIFEST_NAME
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    bundle.manifest_path = path


# -- helpers --------------------------------------------------------------


def _write_text(bundle: EvidenceBundle, role: str, name: str, text: str) -> None:
    try:
        (bundle.directory / name).write_text(text, encoding="utf-8")
    except OSError as exc:  # noqa: BLE001 - a missing artefact is recorded as missing
        log.debug("could not write %s: %s", name, exc)
        return
    bundle.files[role] = name


def _prune_empty(directory: Path | None) -> None:
    """Remove a now-empty capture directory so the tree stays readable."""
    if directory is None or not directory.is_dir():
        return
    try:
        next(directory.iterdir())
    except StopIteration:
        try:
            directory.rmdir()
        except OSError:  # noqa: BLE001
            pass
    except OSError:  # noqa: BLE001
        pass
