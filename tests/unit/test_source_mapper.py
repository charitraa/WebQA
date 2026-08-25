"""Mapping browser locations back to project files."""

from __future__ import annotations

import json
from pathlib import Path

from webqa.analyzer.models import Component, ProjectAnalysis, SourceRef
from webqa.debugger import sourcemaps
from webqa.debugger.source_mapper import SourceMapper


def make_project(tmp_path: Path) -> Path:
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "Dashboard.tsx").write_text(
        "export function Dashboard() {\n"
        "  const { user } = useAuth();\n"
        "  const theme = user.preferences.theme;\n"
        "  return <main>{theme}</main>;\n"
        "}\n",
        encoding="utf-8",
    )
    return tmp_path


def make_analysis() -> ProjectAnalysis:
    return ProjectAnalysis(
        components=[
            Component(
                name="Dashboard",
                source=SourceRef(file="src/pages/Dashboard.tsx", line=1, symbol="Dashboard"),
            )
        ]
    )


# -- frame parsing --------------------------------------------------------


def test_a_dev_server_frame_becomes_a_project_file(tmp_path: Path) -> None:
    mapper = SourceMapper(make_project(tmp_path), make_analysis())

    frame = mapper.map_frame(
        "at Dashboard (http://localhost:5173/src/pages/Dashboard.tsx:3:23)"
    )

    assert frame.is_project
    assert frame.file == "src/pages/Dashboard.tsx"
    assert frame.line == 3 and frame.column == 23
    assert frame.symbol == "Dashboard"
    # The claim can quote the code it is about.
    assert frame.line_text == "const theme = user.preferences.theme;"


def test_a_bare_url_frame_is_mapped_too(tmp_path: Path) -> None:
    mapper = SourceMapper(make_project(tmp_path))

    frame = mapper.map_frame("http://localhost:5173/src/pages/Dashboard.tsx:2:9")

    assert frame.is_project and frame.line == 2
    assert frame.symbol is None


def test_a_query_string_does_not_defeat_mapping(tmp_path: Path) -> None:
    """Vite appends cache-busting queries to the modules it serves."""
    mapper = SourceMapper(make_project(tmp_path))

    frame = mapper.map_frame(
        "at x (http://localhost:5173/src/pages/Dashboard.tsx?t=1724577600000:3:1)"
    )

    assert frame.file == "src/pages/Dashboard.tsx"


def test_library_frames_are_labelled_not_resolved(tmp_path: Path) -> None:
    mapper = SourceMapper(make_project(tmp_path))

    frame = mapper.map_frame(
        "at beginWork (http://localhost:5173/node_modules/.vite/deps/chunk-XPR.js?v=b4:15912:22)"
    )

    assert frame.kind == "dependency"
    assert not frame.is_project
    assert frame.to_source_ref() is None


def test_an_unknown_file_is_reported_unmapped(tmp_path: Path) -> None:
    mapper = SourceMapper(make_project(tmp_path))

    frame = mapper.map_frame("at f (http://localhost:5173/src/pages/Nope.tsx:1:1)")

    assert frame.kind == "unmapped"
    assert "no file in the project matches" in frame.note
    assert frame.to_source_ref() is None


def test_unparseable_text_is_not_forced_into_a_frame(tmp_path: Path) -> None:
    mapper = SourceMapper(make_project(tmp_path))

    frame = mapper.map_frame("TypeError: something went wrong")

    assert frame.kind == "unmapped"
    assert frame.file is None


def test_the_first_project_frame_skips_framework_frames(tmp_path: Path) -> None:
    mapper = SourceMapper(make_project(tmp_path), make_analysis())
    stack = (
        "TypeError: Cannot read properties of undefined\n"
        "    at renderWithHooks (http://localhost:5173/node_modules/.vite/deps/chunk.js?v=1:11546:26)\n"
        "    at Dashboard (http://localhost:5173/src/pages/Dashboard.tsx:3:23)\n"
        "    at beginWork (http://localhost:5173/node_modules/.vite/deps/chunk.js?v=1:15912:22)\n"
    )

    frame = mapper.first_project_frame(stack)

    assert frame is not None
    assert frame.file == "src/pages/Dashboard.tsx" and frame.line == 3


def test_enclosing_symbol_comes_from_the_analysis(tmp_path: Path) -> None:
    mapper = SourceMapper(make_project(tmp_path), make_analysis())

    assert mapper.enclosing_symbol("src/pages/Dashboard.tsx", 4) == "Dashboard"
    # Nothing is declared above line 1 of an unknown file.
    assert mapper.enclosing_symbol("src/other.tsx", 10) is None


def test_reading_a_line_that_does_not_exist_returns_nothing(tmp_path: Path) -> None:
    mapper = SourceMapper(make_project(tmp_path))

    assert mapper.read_line("src/pages/Dashboard.tsx", 999) is None
    assert mapper.read_line("src/missing.tsx", 1) is None
    assert mapper.read_line(None, None) is None


# -- source maps ----------------------------------------------------------


def test_vlq_decoding_matches_the_specification() -> None:
    assert sourcemaps._decode_vlq("AAAA") == [0, 0, 0, 0]
    assert sourcemaps._decode_vlq("C") == [1]
    assert sourcemaps._decode_vlq("D") == [-1]
    # Multi-character values continue while the sixth bit is set.
    assert sourcemaps._decode_vlq("gB") == [16]


def test_a_bundled_frame_is_translated_through_its_source_map(tmp_path: Path) -> None:
    """A frame in generated code should point at the original file."""
    project = make_project(tmp_path)
    (project / "dist").mkdir()
    bundle = project / "dist" / "app.js"
    bundle.write_text(
        "function Dashboard(){}\n//# sourceMappingURL=app.js.map\n", encoding="utf-8"
    )
    # One segment on generated line 1: column 0 -> Dashboard.tsx line 3, col 16.
    (project / "dist" / "app.js.map").write_text(
        json.dumps(
            {
                "version": 3,
                "file": "app.js",
                "sources": ["../src/pages/Dashboard.tsx"],
                "names": ["Dashboard"],
                "mappings": "AAEgBA",
            }
        ),
        encoding="utf-8",
    )

    frame = SourceMapper(project).map_frame("at f (http://localhost:5173/dist/app.js:1:0)")

    assert frame.via_source_map
    assert frame.file == "src/pages/Dashboard.tsx"
    assert frame.line == 3
    assert frame.symbol == "Dashboard"


def test_a_missing_or_broken_map_leaves_the_frame_alone(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    (project / "dist").mkdir()
    (project / "dist" / "app.js").write_text("x\n//# sourceMappingURL=app.js.map\n")
    (project / "dist" / "app.js.map").write_text("{not json")

    frame = SourceMapper(project).map_frame("http://localhost:5173/dist/app.js:1:0")

    assert frame.is_project
    assert frame.file == "dist/app.js"
    assert not frame.via_source_map


def test_an_indexed_map_is_declined_rather_than_misread() -> None:
    assert sourcemaps.parse({"version": 3, "sections": [], "mappings": ""}) is None
    assert sourcemaps.parse({"no": "mappings"}) is None
