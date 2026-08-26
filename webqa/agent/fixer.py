"""Proposing and applying code fixes.

This is the only part of WebQA that writes to a user's source, so it is built
to be refused easily and reverted completely.

The model is never asked for a patch file. Diffs from language models are
routinely malformed, and a malformed diff applied to real source is how a tool
destroys a working tree. Instead it returns **anchored edits**: for each change,
the exact text to replace and the text to replace it with. That form is
verifiable before anything is written -- WebQA checks the anchor appears in the
file exactly once, and refuses the whole proposal if any edit does not fit.

Five things are guaranteed:

* Nothing is written unless ``security.allow_ai_fixes`` is enabled *and* a
  human confirmed the diff.
* Every edit is validated against the file on disk first; a proposal is applied
  whole or not at all.
* Every touched file is backed up first, so `--revert` restores exactly.
* Nothing is committed. Git history is never modified.
* The result is reported from re-running the tests, never assumed.
"""

from __future__ import annotations

import difflib
import re
import shutil
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from webqa.analyzer.models import Confidence
from webqa.config.models import WebQAConfig
from webqa.providers.base import AIProvider, ProviderError
from webqa.reports.models import BugReport
from webqa.util.logging import get_logger
from webqa.util.paths import relative_to_root
from webqa.util.redaction import redact_text

log = get_logger("agent.fixer")

#: Lines of source given to the model around each implicated location.
CONTEXT_LINES = 60

#: A whole file is included when it is smaller than this, since a fix often
#: needs the imports and the surrounding component, not just one function.
WHOLE_FILE_CHARS = 6_000

#: Directories a fix may never touch, whatever the model proposes.
FORBIDDEN_DIRS = (".webqa", ".git", "node_modules", ".venv", "venv")

BACKUP_DIRNAME = "fixes"


class FixError(RuntimeError):
    """A fix could not be proposed or applied."""


class FixRefused(FixError):
    """The proposal was rejected before anything was written."""


# -- what the model returns ----------------------------------------------


class ProposedEdit(BaseModel):
    """One anchored replacement in one file."""

    file: str = Field(description="Path relative to the project root.")
    old_text: str = Field(
        description="The exact text to replace, copied from the file, "
        "including indentation. Must appear exactly once."
    )
    new_text: str = Field(description="The text to put in its place.")
    explanation: str = Field(default="", description="Why this change fixes the bug.")


class ProposedFix(BaseModel):
    """The model's answer: a set of edits, or a refusal."""

    summary: str = Field(default="", description="One line describing the fix.")
    edits: list[ProposedEdit] = Field(default_factory=list)
    confidence: str = Field(
        default="possible", description="confirmed, likely, possible or unknown."
    )
    #: Set when the model cannot propose a fix. This is a valid answer.
    cannot_fix: str = Field(
        default="", description="If no safe fix is possible, say why here and send no edits."
    )


# -- what WebQA works with ------------------------------------------------


@dataclass
class Edit:
    """A validated edit, ready to write."""

    path: Path
    relative: str
    old_text: str
    new_text: str
    explanation: str = ""
    line: int | None = None

    def diff(self) -> str:
        """A unified diff of this edit, as it would apply to the file."""
        original = self.path.read_text(encoding="utf-8")
        updated = original.replace(self.old_text, self.new_text, 1)
        return "".join(
            difflib.unified_diff(
                original.splitlines(keepends=True),
                updated.splitlines(keepends=True),
                fromfile=f"a/{self.relative}",
                tofile=f"b/{self.relative}",
                n=3,
            )
        )


@dataclass
class Fix:
    """A validated proposal for one bug."""

    bug_id: str
    summary: str
    confidence: Confidence
    edits: list[Edit] = field(default_factory=list)
    #: Why the model declined, when it did.
    declined: str = ""
    #: Whether the model itself declined, as opposed to WebQA rejecting edits.
    declined_by_model: bool = False
    #: How many attempts were made.
    attempts: int = 1
    #: Edits that were rejected, with the reason, so nothing is silently lost.
    rejected: list[tuple[str, str]] = field(default_factory=list)
    provider: str = ""

    @property
    def is_applicable(self) -> bool:
        return bool(self.edits) and not self.declined

    def files(self) -> list[str]:
        seen: list[str] = []
        for edit in self.edits:
            if edit.relative not in seen:
                seen.append(edit.relative)
        return seen

    def diff(self) -> str:
        return "\n".join(edit.diff() for edit in self.edits)


@dataclass
class AppliedFix:
    """The record of a fix that was written to disk."""

    bug_id: str
    backup_dir: Path
    files: list[str] = field(default_factory=list)
    applied_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


# -- proposing ------------------------------------------------------------

SYSTEM_PROMPT = (
    "You are a careful software engineer fixing one specific defect in an "
    "application. You make the smallest change that fixes the reported defect. "
    "You never refactor, never reformat, and never touch code unrelated to the "
    "defect. If the evidence does not show you a safe fix, you say so instead "
    "of guessing."
)


def propose(
    bug: BugReport,
    config: WebQAConfig,
    provider: AIProvider,
    max_files: int = 4,
) -> Fix:
    """Ask the provider for a fix, and validate every edit it returns."""
    sources = collect_sources(bug, config, max_files)
    if not sources:
        raise FixError(
            f"{bug.id} names no source file that exists in this project, so there "
            "is nothing to propose a fix against."
        )

    prompt = build_prompt(bug, sources)
    fix = _ask(provider, prompt, bug, config)

    # One retry, told exactly what did not fit. A model that quoted the source
    # loosely usually gets it right when shown the mismatch; one attempt is
    # enough to tell that apart from a model that cannot do the task.
    if fix.rejected and not fix.declined_by_model:
        reasons = "\n".join(f"- {label}: {reason}" for label, reason in fix.rejected)
        retry_prompt = (
            f"{prompt}\n\nYour previous answer could not be applied:\n{reasons}\n\n"
            "Copy `old_text` verbatim from the source above this time, and make "
            "sure it appears exactly once in the file."
        )
        retry = _ask(provider, retry_prompt, bug, config)
        retry.attempts = 2
        if retry.is_applicable or not fix.rejected:
            return retry
        return retry if retry.edits else fix

    return fix


def _ask(provider: AIProvider, prompt: str, bug: BugReport, config: WebQAConfig) -> Fix:
    try:
        proposal = provider.structured_output(ProposedFix, prompt, system=SYSTEM_PROMPT)
    except ProviderError as exc:
        raise FixError(str(exc)) from exc
    return validate(proposal, bug, config, provider.describe())


@dataclass
class SourceExcerpt:
    """A slice of a file, and where in the file it starts."""

    path: str
    text: str
    first_line: int = 1
    focus_line: int | None = None


def collect_sources(
    bug: BugReport, config: WebQAConfig, max_files: int = 4
) -> list[SourceExcerpt]:
    """Read the files the bug implicates, around the lines it names."""
    sources: list[SourceExcerpt] = []
    seen: set[str] = set()
    for ref in bug.sources:
        if len(sources) >= max_files or not ref.file or ref.file in seen:
            continue
        path = config.project_root / ref.file
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:  # noqa: BLE001
            log.debug("could not read %s: %s", ref.file, exc)
            continue
        excerpt, first_line = _excerpt(text, ref.line)
        sources.append(
            SourceExcerpt(
                path=ref.file, text=excerpt, first_line=first_line, focus_line=ref.line
            )
        )
        seen.add(ref.file)
    return sources


def _excerpt(text: str, line: int | None) -> tuple[str, int]:
    """A small file whole, or a window around *line*, plus where it starts.

    The source is sent **unnumbered**. Numbering it reads well but models copy
    the prefix into their anchor text, which then matches nothing -- the
    proposal is rejected for a reason that was the prompt's fault.
    """
    lines = text.splitlines()
    if len(text) <= WHOLE_FILE_CHARS or line is None:
        return text, 1
    start = max(1, line - CONTEXT_LINES // 2)
    window = lines[start - 1 : start - 1 + CONTEXT_LINES]
    return "\n".join(window), start


def build_prompt(bug: BugReport, sources: dict[str, str]) -> str:
    """The staged context for a fix: the bug, its evidence, and the source."""
    lines = [
        f"DEFECT {bug.id}: {bug.title}",
        f"Severity: {bug.severity.value}   "
        f"Confidence in this diagnosis: {bug.confidence.value}",
        "",
        "WHAT WAS OBSERVED IN A REAL BROWSER:",
    ]
    lines += [f"  - {line}" for line in bug.observed[:6]]
    if bug.expected:
        lines += ["", f"WHAT SHOULD HAVE HAPPENED: {bug.expected}"]
    if bug.explanation:
        lines += ["", "ANALYSIS:"]
        lines += [f"  - {line}" for line in bug.explanation if line]
    if bug.network:
        lines += ["", "FAILING REQUESTS:"]
        lines += [f"  {line}" for line in bug.network[:5]]
    if bug.console:
        lines += ["", "CONSOLE:"]
        lines += [f"  {line[:200]}" for line in bug.console[:3]]

    lines += ["", "SOURCE:"]
    for source in sources:
        where = f" (from line {source.first_line})" if source.first_line > 1 else ""
        focus = (
            f"  [the analysis points at line {source.focus_line}]"
            if source.focus_line
            else ""
        )
        lines += ["", f"--- {source.path}{where} ---{focus}", source.text]

    lines += [
        "",
        "Propose the smallest change that fixes this defect.",
        "",
        "For each edit, `old_text` must be copied VERBATIM from the source above "
        "-- same characters, same indentation, no line numbers added -- and must "
        "appear exactly once in that file. Include enough surrounding lines to "
        "make it unique. `new_text` replaces it entirely.",
        "",
        "If the evidence does not show a safe fix, set `cannot_fix` and return "
        "no edits. That is a valid answer and is preferred over a guess.",
    ]
    return "\n".join(lines)


# -- validating -----------------------------------------------------------


def validate(
    proposal: ProposedFix, bug: BugReport, config: WebQAConfig, provider: str = ""
) -> Fix:
    """Check every edit against the files on disk.

    An edit that does not fit is rejected with its reason. A proposal with any
    rejected edit is not applicable: half a fix is worse than none.
    """
    fix = Fix(
        bug_id=bug.id,
        summary=proposal.summary or f"fix for {bug.id}",
        confidence=_confidence(proposal.confidence),
        declined=proposal.cannot_fix.strip(),
        declined_by_model=bool(proposal.cannot_fix.strip()),
        provider=provider,
    )
    if fix.declined:
        return fix

    for index, edit in enumerate(proposal.edits, start=1):
        label = f"edit {index} ({edit.file})"
        try:
            fix.edits.append(_validate_edit(edit, config))
        except FixRefused as exc:
            fix.rejected.append((label, str(exc)))

    if fix.rejected:
        # Applying the edits that happened to fit would leave the source in a
        # state neither the model nor the user asked for.
        fix.edits.clear()
    if not fix.edits and not fix.declined:
        fix.declined = "no usable edit was produced"
    return fix


def _validate_edit(edit: ProposedEdit, config: WebQAConfig) -> Edit:
    relative = (edit.file or "").strip().lstrip("/")
    if not relative:
        raise FixRefused("no file named")

    path = (config.project_root / relative).resolve()
    try:
        path.relative_to(config.project_root.resolve())
    except ValueError as exc:
        raise FixRefused("path is outside the project") from exc

    parts = set(path.relative_to(config.project_root.resolve()).parts)
    if parts & set(FORBIDDEN_DIRS):
        raise FixRefused("path is in a directory fixes may not touch")
    if not path.is_file():
        raise FixRefused("file does not exist")

    old_text = strip_line_numbers(edit.old_text)
    new_text = strip_line_numbers(edit.new_text)
    if not old_text:
        raise FixRefused("no anchor text: WebQA does not append blind")
    if old_text == new_text:
        raise FixRefused("the replacement is identical to the original")

    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FixRefused(f"could not read the file: {exc}") from exc

    occurrences = content.count(old_text)
    if occurrences == 0:
        raise FixRefused(
            "the text to replace is not in the file (the model may have "
            "reformatted it, or included line numbers)"
        )
    if occurrences > 1:
        raise FixRefused(
            f"the text to replace appears {occurrences} times, so the edit is ambiguous"
        )

    line = content[: content.index(old_text)].count("\n") + 1
    return Edit(
        path=path,
        relative=relative_to_root(path, config.project_root),
        old_text=old_text,
        new_text=new_text,
        explanation=redact_text(edit.explanation)[:400],
        line=line,
    )


_LINE_NUMBER_RE = re.compile(r"^\s*\d+\s*\|\s?")


def strip_line_numbers(text: str) -> str:
    """Remove a ``  42 | `` prefix when every line carries one.

    Models add these when they have seen numbered source. Removing them is
    safe only if the whole block is numbered -- otherwise the prefix might be
    real code -- so a mixed block is left exactly as it came.
    """
    if not text:
        return text
    lines = text.splitlines()
    meaningful = [line for line in lines if line.strip()]
    if not meaningful or not all(_LINE_NUMBER_RE.match(line) for line in meaningful):
        return text
    return "\n".join(_LINE_NUMBER_RE.sub("", line) for line in lines)


def _confidence(value: str) -> Confidence:
    try:
        return Confidence(str(value).strip().lower())
    except ValueError:
        return Confidence.POSSIBLE


# -- applying and reverting ----------------------------------------------


def apply(fix: Fix, config: WebQAConfig) -> AppliedFix:
    """Write the fix, after backing up every file it touches.

    Re-validates each anchor immediately before writing: the file may have
    changed between the proposal and the confirmation.
    """
    if not fix.is_applicable:
        raise FixError("this fix has no applicable edits")

    backup_dir = _backup_dir(config, fix.bug_id)
    written: list[Path] = []
    try:
        for edit in fix.edits:
            content = edit.path.read_text(encoding="utf-8")
            if content.count(edit.old_text) != 1:
                raise FixError(
                    f"{edit.relative} changed since the fix was proposed; nothing applied"
                )
            _backup(edit.path, backup_dir, edit.relative, skip_existing=True)
            edit.path.write_text(
                content.replace(edit.old_text, edit.new_text, 1), encoding="utf-8"
            )
            written.append(edit.path)
    except Exception:
        # Put back whatever was already written, so a partial failure leaves
        # the working tree as it was found.
        _restore(backup_dir, config.project_root)
        raise

    return AppliedFix(
        bug_id=fix.bug_id, backup_dir=backup_dir, files=[e.relative for e in fix.edits]
    )


def revert(backup_dir: Path, config: WebQAConfig) -> list[str]:
    """Restore the files a fix overwrote. Returns what was restored."""
    if not backup_dir.is_dir():
        raise FixError(f"no backup at {backup_dir}")
    return _restore(backup_dir, config.project_root)


def latest_backup(config: WebQAConfig, bug_id: str) -> Path | None:
    """The most recent backup taken for *bug_id*, if any."""
    root = config.webqa_dir / BACKUP_DIRNAME / bug_id.lower()
    if not root.is_dir():
        return None
    stamps = sorted((p for p in root.iterdir() if p.is_dir()), reverse=True)
    return stamps[0] if stamps else None


def _backup_dir(config: WebQAConfig, bug_id: str) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    path = config.webqa_dir / BACKUP_DIRNAME / bug_id.lower() / stamp
    path.mkdir(parents=True, exist_ok=True)
    return path


def _backup(path: Path, backup_dir: Path, relative: str, skip_existing: bool) -> None:
    destination = backup_dir / relative
    if skip_existing and destination.exists():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, destination)


def _restore(backup_dir: Path, project_root: Path) -> list[str]:
    restored: list[str] = []
    for path in sorted(backup_dir.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(backup_dir)
        target = project_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        restored.append(relative.as_posix())
    return restored
