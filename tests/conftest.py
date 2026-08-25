"""Shared fixtures for the WebQA test suite."""

from __future__ import annotations

from pathlib import Path

import pytest

from webqa.analyzer.context import AnalysisContext, SourceIndex, walk_source_files
from webqa.analyzer.tsparse import ParsedFile, parse_text
from webqa.config.models import ScanConfig, WebQAConfig

REPO_ROOT = Path(__file__).resolve().parent.parent
DEMO_APP = REPO_ROOT / "examples" / "demo-react-app"


@pytest.fixture
def scan_config() -> ScanConfig:
    return ScanConfig()


@pytest.fixture
def empty_context(tmp_path: Path, scan_config: ScanConfig) -> AnalysisContext:
    """A context with no files, for analyzers driven by inline source."""
    return AnalysisContext(
        root=tmp_path, index=SourceIndex(root=tmp_path), scan_config=scan_config
    )


@pytest.fixture
def parse():
    """Parse an inline snippet: ``parse(source, "src/App.tsx")``."""

    def _parse(source: str, filename: str = "src/Inline.tsx") -> ParsedFile:
        return parse_text(source, filename)

    return _parse


@pytest.fixture
def project_context(scan_config: ScanConfig):
    """Build an AnalysisContext over a directory of written files."""

    def _build(root: Path) -> AnalysisContext:
        index = walk_source_files(root, scan_config)
        return AnalysisContext(root=root, index=index, scan_config=scan_config)

    return _build


@pytest.fixture
def write_project(tmp_path: Path):
    """Write ``{relative path: contents}`` into a temp directory."""

    def _write(files: dict[str, str]) -> Path:
        for rel_path, contents in files.items():
            path = tmp_path / rel_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents, encoding="utf-8")
        return tmp_path

    return _write


@pytest.fixture
def demo_app_path() -> Path:
    if not DEMO_APP.is_dir():
        pytest.skip("demo app is not present")
    return DEMO_APP


@pytest.fixture
def config_for(tmp_path: Path):
    def _config(root: Path | None = None, **overrides) -> WebQAConfig:
        data = {"project_root": root or tmp_path, **overrides}
        return WebQAConfig.model_validate(data)

    return _config
