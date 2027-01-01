"""``webqa init`` -- create the ``.webqa/`` project workspace."""

from __future__ import annotations

import json
import re
from pathlib import Path

import typer

from webqa.config.loader import CONFIG_DIRNAME, find_project_root, save_config
from webqa.config.models import (
    AIConfig,
    ApplicationConfig,
    AuthConfig,
    ProjectConfig,
    TestAccount,
    WebQAConfig,
)
from webqa.providers import available_providers
from webqa.util.console import banner, console, info, ok, warn

#: Written into ``.webqa/.gitignore`` so run artefacts never reach a commit.
GITIGNORE_CONTENTS = """\
# WebQA run artefacts -- generated, never commit these.
database.sqlite
database.sqlite-journal
database.sqlite-wal
database.sqlite-shm
screenshots/
traces/
evidence/
reports/
memory/
fixes/
*.log
"""

README_CONTENTS = """\
# .webqa

This directory holds WebQA's project workspace.

- `config.yaml`   -- project configuration (safe to commit; contains no secrets)
- `database.sqlite` -- test history (generated)
- `tests/`        -- generated test plans
- `reports/`      -- generated reports
- `screenshots/`  -- captured evidence
- `traces/`       -- Playwright traces
- `evidence/`     -- per-run failure evidence bundles
- `fixes/`        -- backups of files a fix overwrote (used by --revert)
- `memory/`       -- cached project analysis

Credentials are never stored here. Test accounts are referenced by environment
variable name in `config.yaml` and read from the environment at run time.
"""

DEFAULT_VITE_PORT = 5173


def register(app: typer.Typer) -> None:
    app.command("init")(init_command)


def init_command(
    directory: Path = typer.Argument(
        Path("."), help="Project directory to initialise.", show_default=False
    ),
    name: str = typer.Option(None, "--name", help="Project name. Defaults to the folder name."),
    frontend_url: str = typer.Option(
        None, "--frontend-url", help="URL where the app under test is served."
    ),
    backend_url: str = typer.Option(None, "--backend-url", help="Backend API base URL."),
    provider: str = typer.Option(
        None,
        "--ai-provider",
        hidden=True,
        help="Provider for the optional planning step.",
    ),
    force: bool = typer.Option(
        False, "--force", help="Overwrite an existing .webqa/config.yaml."
    ),
) -> None:
    """Create a `.webqa/` workspace in the given directory."""
    banner()
    root = directory.resolve()
    if not root.is_dir():
        console.print(f"[webqa.error]Not a directory:[/webqa.error] {root}")
        raise typer.Exit(code=2)

    existing = find_project_root(root)
    if existing is not None and existing == root and not force:
        warn(f"A WebQA project already exists at {existing / CONFIG_DIRNAME}")
        console.print("Use [bold]--force[/bold] to overwrite its config.yaml.")
        raise typer.Exit(code=1)
    if existing is not None and existing != root:
        info(f"Note: a parent project exists at {existing}. Creating a separate one here.")

    detected = _detect_defaults(root)
    config = WebQAConfig(
        project=ProjectConfig(name=name or detected["name"], root="."),
        application=ApplicationConfig(
            frontend_url=frontend_url or detected["frontend_url"],
            backend_url=backend_url or detected["backend_url"],
        ),
        auth=AuthConfig(
            test_user=TestAccount(
                email_env="WEBQA_TEST_EMAIL", password_env="WEBQA_TEST_PASSWORD"
            ),
            admin_user=TestAccount(
                email_env="WEBQA_ADMIN_EMAIL", password_env="WEBQA_ADMIN_PASSWORD"
            ),
        ),
        ai=AIConfig(provider=_valid_provider(provider)),
        project_root=root,
    )

    created: list[Path] = []
    for path in config.all_dirs():
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)
            created.append(path)

    (config.webqa_dir / ".gitignore").write_text(GITIGNORE_CONTENTS, encoding="utf-8")
    (config.webqa_dir / "README.md").write_text(README_CONTENTS, encoding="utf-8")
    config_path = save_config(config)

    console.print()
    workspace = (
        config.webqa_dir.relative_to(root)
        if config.webqa_dir.is_relative_to(root)
        else config.webqa_dir
    )
    ok(f"Created {workspace}/")
    for path in sorted(created):
        console.print(f"    [webqa.dim]{path.relative_to(root)}/[/webqa.dim]")
    ok(f"Wrote {config_path.relative_to(root)}")

    console.print()
    if detected["evidence"]:
        console.print("[webqa.title]Detected[/webqa.title]")
        for line in detected["evidence"]:
            info(line)
        console.print()

    console.print("[webqa.title]Next[/webqa.title]")
    console.print("  [bold]webqa scan[/bold]    analyse the source code")
    console.print("  [bold]webqa plan[/bold]    generate a test plan")
    console.print("  [bold]webqa test[/bold]    run the tests in a real browser")


def _detect_defaults(root: Path) -> dict:
    """Derive sensible config defaults from the project itself."""
    evidence: list[str] = []
    name = root.name
    frontend_url: str | None = None
    backend_url: str | None = None

    package_json = root / "package.json"
    if package_json.is_file():
        try:
            data = json.loads(package_json.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            data = {}
        if isinstance(data.get("name"), str) and data["name"]:
            name = data["name"]
            evidence.append(f"project name from package.json: {name}")

    served_by, served_port = _detect_page_server(root)
    port = served_port or _detect_dev_port(root)
    if port is not None:
        frontend_url = f"http://localhost:{port}"
        evidence.append(
            f"{served_by} serves the pages, on port {port} by default"
            if served_by else f"frontend dev server port: {port}"
        )

    proxy_target = _detect_proxy_target(root)
    if proxy_target is not None:
        backend_url = proxy_target
        evidence.append(f"backend URL from the dev-server proxy: {proxy_target}")
    else:
        backend_port = _detect_backend_port(root)
        if backend_port is not None:
            backend_url = f"http://localhost:{backend_port}"
            evidence.append(f"backend server port: {backend_port}")

    return {
        "name": name,
        "frontend_url": frontend_url,
        "backend_url": backend_url,
        "evidence": evidence,
    }


#: Frameworks that serve the pages themselves: the file that gives them away,
#: words it must contain, and the port their own dev server uses.
PAGE_SERVERS = (
    ("Laravel", "artisan", "", 8000),
    ("Rails", "bin/rails", "", 3000),
    ("Django", "manage.py", "django", 8000),
    ("Angular", "angular.json", "", 4200),
    ("Next.js", "package.json", '"next"', 3000),
    ("Nuxt", "package.json", '"nuxt"', 3000),
    ("Create React App", "package.json", '"react-scripts"', 3000),
    ("Flask", "app.py", "flask", 5000),
    ("Flask", "wsgi.py", "flask", 5000),
)


def _detect_page_server(root: Path) -> tuple[str, int | None]:
    """The framework that serves the pages, unless a config names another port.

    Checked before Vite: Laravel and Rails use Vite for their assets only.
    """
    for name, filename, words, port in PAGE_SERVERS:
        try:
            text = (root / filename).read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        if words not in text:
            continue
        if filename == "package.json":
            return ("", None) if re.search(r"(--port|-p)[= ]\d", text) else (name, port)
        if name == "Django" and _detect_dev_port(root):
            return "", None  # a separate frontend shows the pages
        set_port = re.search(r"\bport\s*=\s*(\d{4,5})", text) if name == "Flask" else None
        return name, int(set_port.group(1)) if set_port else port
    return "", None


def _detect_dev_port(root: Path) -> int | None:
    """Read the dev-server port from a Vite/Next config, if it declares one."""
    for pattern in ("vite.config.*", "vitest.config.*", "next.config.*"):
        for path in sorted(root.glob(pattern)):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            match = re.search(r"server\s*:\s*\{[^}]*?port\s*:\s*(\d{2,5})", text, re.DOTALL)
            if match:
                return int(match.group(1))
            match = re.search(r"\bport\s*:\s*(\d{2,5})", text)
            if match:
                return int(match.group(1))
    if (root / "vite.config.ts").exists() or (root / "vite.config.js").exists():
        return DEFAULT_VITE_PORT
    package_json = root / "package.json"
    if package_json.is_file():
        try:
            data = json.loads(package_json.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        scripts = data.get("scripts", {})
        if isinstance(scripts, dict):
            for command in scripts.values():
                if not isinstance(command, str):
                    continue
                match = re.search(r"(?:--port|-p)[= ](\d{2,5})", command)
                if match:
                    return int(match.group(1))
                if "vite" in command:
                    return DEFAULT_VITE_PORT
    return None


def _detect_proxy_target(root: Path) -> str | None:
    """Read the API proxy target from a Vite config.

    A dev-server proxy is the most reliable statement of where the backend
    actually lives, because the running app depends on it being correct.
    """
    for pattern in ("vite.config.*", "vitest.config.*"):
        for path in sorted(root.glob(pattern)):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            match = re.search(
                r"proxy\s*:\s*\{.*?target\s*:\s*[\"'`]([^\"'`]+)[\"'`]",
                text,
                re.DOTALL,
            )
            if match:
                return match.group(1).rstrip("/")
    return None


def _detect_backend_port(root: Path) -> int | None:
    """Look for an obvious backend port in common server entry points."""
    candidates = [
        root / "manage.py",
        root / "server.js",
        root / "server.mjs",
        root / "app.js",
        root / "index.js",
        root / "main.py",
        root / "app.py",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        if path.name == "manage.py":
            return 8000  # Django's documented default for `runserver`
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = re.search(r"(?:listen|port|PORT)\s*[=(:]\s*(\d{4,5})", text)
        if match:
            return int(match.group(1))
    if (root / "manage.py").is_file():
        return 8000
    return None


def _valid_provider(provider: str | None) -> str:
    """Reject an unknown ``--ai-provider`` with the list, not a traceback.

    The name is a Literal on :class:`AIConfig`, so an unrecognised value would
    otherwise surface as a pydantic validation error.
    """
    if not provider:
        return "null"
    name = provider.strip().lower()
    if name in available_providers() or name == "null":
        return name
    console.print(f"[webqa.error]Unknown provider '{provider}'.[/webqa.error]")
    console.print(
        f"[webqa.dim]Choose one of: {', '.join(available_providers())}.[/webqa.dim]"
    )
    raise typer.Exit(code=2)
