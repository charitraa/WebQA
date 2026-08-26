"""AI fixes: validation, application and reverting.

The tests that matter here are the refusals. This is the only part of WebQA
that writes to a user's source, so every way an edit can be wrong is checked
against a real file on disk.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from webqa.agent.fixer import (
    Fix,
    FixError,
    ProposedEdit,
    ProposedFix,
    apply,
    collect_sources,
    latest_backup,
    propose,
    revert,
    strip_line_numbers,
    validate,
)
from webqa.analyzer.models import Confidence, SourceRef
from webqa.config.models import WebQAConfig
from webqa.providers.base import AIProvider, ProviderError
from webqa.reports.models import BugReport, Severity

SOURCE = """export function requestPasswordReset(email: string) {
  return request("/auth/forgot-password", {
    method: "POST",
    body: JSON.stringify({ userEmail: email }),
  });
}
"""


@pytest.fixture
def project(tmp_path: Path) -> WebQAConfig:
    config = WebQAConfig(project_root=tmp_path)
    for directory in config.all_dirs():
        directory.mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "api").mkdir(parents=True)
    (tmp_path / "src" / "api" / "client.ts").write_text(SOURCE, encoding="utf-8")
    return config


def make_bug(**overrides) -> BugReport:
    data = {
        "id": "BUG-005",
        "fingerprint": "abc123",
        "title": "The request body does not match the handler",
        "severity": Severity.HIGH,
        "category": "contract_mismatch",
        "confidence": Confidence.LIKELY,
        "test_ids": ["TEST-009"],
        "observed": ["POST /api/auth/forgot-password -> 500"],
        "explanation": ["the handler reads {email}"],
        "sources": [SourceRef(file="src/api/client.ts", line=4)],
    }
    data.update(overrides)
    return BugReport(**data)


def proposal(**overrides) -> ProposedFix:
    data = {
        "summary": "send the field the handler reads",
        "confidence": "likely",
        "edits": [
            ProposedEdit(
                file="src/api/client.ts",
                old_text="JSON.stringify({ userEmail: email })",
                new_text="JSON.stringify({ email })",
                explanation="the handler reads `email`",
            )
        ],
    }
    data.update(overrides)
    return ProposedFix(**data)


class FakeProvider(AIProvider):
    """A provider that returns a scripted proposal."""

    name = "fake"

    def __init__(self, *proposals, error: str | None = None):
        self.proposals = list(proposals)
        self.error = error
        self.prompts: list[str] = []

    def is_available(self) -> bool:
        return True

    def describe(self) -> str:
        return "fake:test"

    def _complete(self, system, prompt):  # pragma: no cover - unused
        raise NotImplementedError

    def structured_output(self, schema, prompt, context=None, system=None):
        self.prompts.append(prompt)
        if self.error:
            raise ProviderError(self.error)
        return self.proposals.pop(0) if self.proposals else ProposedFix()


# -- validation: the refusals --------------------------------------------


def test_a_well_formed_edit_validates(project) -> None:
    fix = validate(proposal(), make_bug(), project, "fake:test")

    assert fix.is_applicable
    assert len(fix.edits) == 1
    assert fix.edits[0].relative == "src/api/client.ts"
    assert fix.edits[0].line == 4
    assert "userEmail" in fix.diff() and "+" in fix.diff()


def test_an_anchor_that_is_not_in_the_file_is_refused(project) -> None:
    """The model's most common failure: quoting the source inexactly."""
    fix = validate(
        proposal(edits=[ProposedEdit(
            file="src/api/client.ts",
            old_text='return request<{ ok: boolean }>=("/auth/forgot-password", {',
            new_text="something else",
        )]),
        make_bug(),
        project,
    )

    assert not fix.is_applicable
    assert "not in the file" in fix.rejected[0][1]


def test_an_ambiguous_anchor_is_refused(project) -> None:
    fix = validate(
        proposal(edits=[ProposedEdit(
            file="src/api/client.ts", old_text="  ", new_text="    "
        )]),
        make_bug(),
        project,
    )

    assert not fix.is_applicable
    assert "appears" in fix.rejected[0][1] and "ambiguous" in fix.rejected[0][1]


def test_a_path_outside_the_project_is_refused(project) -> None:
    fix = validate(
        proposal(edits=[ProposedEdit(
            file="../../../etc/passwd", old_text="root", new_text="hacked"
        )]),
        make_bug(),
        project,
    )

    assert not fix.is_applicable
    assert "outside the project" in fix.rejected[0][1]


def test_webqas_own_directory_may_not_be_touched(project) -> None:
    (project.webqa_dir / "config.yaml").write_text("project:\n  name: demo\n")

    fix = validate(
        proposal(edits=[ProposedEdit(
            file=".webqa/config.yaml", old_text="demo", new_text="pwned"
        )]),
        make_bug(),
        project,
    )

    assert not fix.is_applicable
    assert "may not touch" in fix.rejected[0][1]


def test_an_empty_anchor_is_refused(project) -> None:
    """Without an anchor there is no way to know where the text would go."""
    fix = validate(
        proposal(edits=[ProposedEdit(
            file="src/api/client.ts", old_text="", new_text="// appended"
        )]),
        make_bug(),
        project,
    )

    assert "does not append blind" in fix.rejected[0][1]


def test_a_no_op_edit_is_refused(project) -> None:
    fix = validate(
        proposal(edits=[ProposedEdit(
            file="src/api/client.ts",
            old_text="JSON.stringify({ userEmail: email })",
            new_text="JSON.stringify({ userEmail: email })",
        )]),
        make_bug(),
        project,
    )

    assert "identical" in fix.rejected[0][1]


def test_a_missing_file_is_refused(project) -> None:
    fix = validate(
        proposal(edits=[ProposedEdit(
            file="src/api/nope.ts", old_text="x", new_text="y"
        )]),
        make_bug(),
        project,
    )

    assert "does not exist" in fix.rejected[0][1]


def test_one_bad_edit_rejects_the_whole_proposal(project) -> None:
    """Half a fix leaves the source in a state nobody asked for."""
    fix = validate(
        proposal(edits=[
            ProposedEdit(
                file="src/api/client.ts",
                old_text="JSON.stringify({ userEmail: email })",
                new_text="JSON.stringify({ email })",
            ),
            ProposedEdit(file="src/api/nope.ts", old_text="x", new_text="y"),
        ]),
        make_bug(),
        project,
    )

    assert not fix.is_applicable
    assert fix.edits == []
    assert len(fix.rejected) == 1


def test_a_model_that_declines_is_recorded_as_declining(project) -> None:
    """"I cannot fix this safely" is a valid answer."""
    fix = validate(
        proposal(edits=[], cannot_fix="the evidence does not show which field is right"),
        make_bug(),
        project,
    )

    assert not fix.is_applicable
    assert fix.declined_by_model
    assert "does not show" in fix.declined


def test_line_number_prefixes_are_stripped_but_only_when_universal() -> None:
    assert strip_line_numbers("  59 | const a = 1;") == "const a = 1;"
    # A block that is not uniformly numbered is left alone: the prefix might be
    # real code.
    mixed = "  59 | const a = 1;\nconst b = 2;"
    assert strip_line_numbers(mixed) == mixed


# -- proposing ------------------------------------------------------------


def test_propose_validates_what_the_provider_returned(project) -> None:
    provider = FakeProvider(proposal())

    fix = propose(make_bug(), project, provider)

    assert fix.is_applicable
    assert fix.provider == "fake:test"
    assert "POST /api/auth/forgot-password -> 500" in provider.prompts[0]
    # The source is sent unnumbered, or the model copies the prefix.
    assert "  1 |" not in provider.prompts[0]


def test_a_rejected_proposal_is_retried_once_with_the_reason(project) -> None:
    bad = proposal(edits=[ProposedEdit(
        file="src/api/client.ts", old_text="not in the file at all", new_text="x"
    )])
    provider = FakeProvider(bad, proposal())

    fix = propose(make_bug(), project, provider)

    assert fix.is_applicable
    assert fix.attempts == 2
    assert "could not be applied" in provider.prompts[1]


def test_a_provider_error_surfaces_as_a_fix_error(project) -> None:
    provider = FakeProvider(error="model is unreachable")

    with pytest.raises(FixError, match="unreachable"):
        propose(make_bug(), project, provider)


def test_a_bug_with_no_readable_source_cannot_be_fixed(project) -> None:
    bug = make_bug(sources=[SourceRef(file="does/not/exist.ts", line=1)])

    with pytest.raises(FixError, match="names no source file"):
        propose(bug, project, FakeProvider(proposal()))


def test_sources_are_read_from_the_bugs_own_references(project) -> None:
    sources = collect_sources(make_bug(), project)

    assert [s.path for s in sources] == ["src/api/client.ts"]
    assert "userEmail" in sources[0].text


# -- applying and reverting ----------------------------------------------


def test_applying_writes_the_change_and_backs_up_the_original(project) -> None:
    fix = validate(proposal(), make_bug(), project)

    applied = apply(fix, project)

    updated = (project.project_root / "src/api/client.ts").read_text()
    assert "JSON.stringify({ email })" in updated
    assert "userEmail" not in updated
    assert applied.files == ["src/api/client.ts"]
    backup = applied.backup_dir / "src/api/client.ts"
    assert backup.is_file() and "userEmail" in backup.read_text()


def test_reverting_restores_exactly_what_was_there(project) -> None:
    fix = validate(proposal(), make_bug(), project)
    applied = apply(fix, project)

    restored = revert(applied.backup_dir, project)

    assert restored == ["src/api/client.ts"]
    assert (project.project_root / "src/api/client.ts").read_text() == SOURCE


def test_the_latest_backup_is_found_by_bug_id(project) -> None:
    fix = validate(proposal(), make_bug(), project)
    applied = apply(fix, project)

    assert latest_backup(project, "BUG-005") == applied.backup_dir
    assert latest_backup(project, "BUG-999") is None


def test_a_file_that_changed_since_the_proposal_is_not_written(project) -> None:
    """Between proposing and confirming, the file may have moved on."""
    fix = validate(proposal(), make_bug(), project)
    path = project.project_root / "src/api/client.ts"
    path.write_text(SOURCE.replace("userEmail", "emailAddress"), encoding="utf-8")

    with pytest.raises(FixError, match="changed since the fix was proposed"):
        apply(fix, project)

    assert "emailAddress" in path.read_text()


def test_a_partial_failure_restores_everything_it_had_written(project) -> None:
    """A fix is applied whole or not at all, even when writing breaks midway."""
    other = project.project_root / "src" / "api" / "other.ts"
    other.write_text("export const value = 1;\n", encoding="utf-8")

    fix = validate(
        proposal(edits=[
            ProposedEdit(
                file="src/api/client.ts",
                old_text="JSON.stringify({ userEmail: email })",
                new_text="JSON.stringify({ email })",
            ),
            ProposedEdit(
                file="src/api/other.ts",
                old_text="export const value = 1;",
                new_text="export const value = 2;",
            ),
        ]),
        make_bug(),
        project,
    )
    assert len(fix.edits) == 2
    # The second file changes underneath us after validation.
    other.write_text("export const value = 99;\n", encoding="utf-8")

    with pytest.raises(FixError):
        apply(fix, project)

    assert (project.project_root / "src/api/client.ts").read_text() == SOURCE


def test_an_unapplicable_fix_cannot_be_applied(project) -> None:
    with pytest.raises(FixError, match="no applicable edits"):
        apply(Fix(bug_id="BUG-001", summary="", confidence=Confidence.UNKNOWN), project)
