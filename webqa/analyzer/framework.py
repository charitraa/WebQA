"""Framework, build-tool and language detection.

Detection is manifest-driven wherever possible (``package.json``,
``pyproject.toml``, ``composer.json``) because dependency declarations are far
more reliable than scanning source. Every detection records the evidence that
produced it.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from webqa.analyzer.models import AnalysisWarning, Confidence, FrameworkInfo

#: npm package name -> (display name, category)
NPM_FRAMEWORKS: dict[str, tuple[str, str]] = {
    "react": ("React", "frontend"),
    "react-dom": ("React DOM", "frontend-runtime"),
    "vue": ("Vue", "frontend"),
    "svelte": ("Svelte", "frontend"),
    "@angular/core": ("Angular", "frontend"),
    "solid-js": ("SolidJS", "frontend"),
    "preact": ("Preact", "frontend"),
    "next": ("Next.js", "meta-framework"),
    "nuxt": ("Nuxt", "meta-framework"),
    "@sveltejs/kit": ("SvelteKit", "meta-framework"),
    "@nuxt/kit": ("Nuxt", "meta-framework"),
    "@remix-run/react": ("Remix", "meta-framework"),
    "gatsby": ("Gatsby", "meta-framework"),
    "vite": ("Vite", "build"),
    "webpack": ("Webpack", "build"),
    "parcel": ("Parcel", "build"),
    "@rsbuild/core": ("Rsbuild", "build"),
    "esbuild": ("esbuild", "build"),
    "typescript": ("TypeScript", "language"),
    "@vue/compiler-sfc": ("Vue", "frontend"),
    "pinia": ("Pinia", "state"),
    "vuex": ("Vuex", "state"),
    "svelte-routing": ("Svelte Routing", "router"),
    "@sveltejs/adapter-auto": ("SvelteKit", "meta-framework"),
    "vee-validate": ("VeeValidate", "forms"),
    "@vueuse/core": ("VueUse", "utility"),
    "vuetify": ("Vuetify", "ui-library"),
    "element-plus": ("Element Plus", "ui-library"),
    "primevue": ("PrimeVue", "ui-library"),
    "react-router-dom": ("React Router", "router"),
    "react-router": ("React Router", "router"),
    "@tanstack/react-router": ("TanStack Router", "router"),
    "wouter": ("Wouter", "router"),
    "vue-router": ("Vue Router", "router"),
    "express": ("Express", "backend"),
    "fastify": ("Fastify", "backend"),
    "koa": ("Koa", "backend"),
    "@nestjs/core": ("NestJS", "backend"),
    "axios": ("Axios", "http-client"),
    "ky": ("ky", "http-client"),
    "swr": ("SWR", "data-fetching"),
    "@tanstack/react-query": ("TanStack Query", "data-fetching"),
    "redux": ("Redux", "state"),
    "@reduxjs/toolkit": ("Redux Toolkit", "state"),
    "zustand": ("Zustand", "state"),
    "jotai": ("Jotai", "state"),
    "mobx": ("MobX", "state"),
    "react-hook-form": ("React Hook Form", "forms"),
    "formik": ("Formik", "forms"),
    "zod": ("Zod", "validation"),
    "yup": ("Yup", "validation"),
    "joi": ("Joi", "validation"),
    "tailwindcss": ("Tailwind CSS", "styling"),
    "styled-components": ("styled-components", "styling"),
    "@mui/material": ("MUI", "ui-library"),
    "antd": ("Ant Design", "ui-library"),
    "@chakra-ui/react": ("Chakra UI", "ui-library"),
    "bootstrap": ("Bootstrap", "ui-library"),
    "vitest": ("Vitest", "testing"),
    "jest": ("Jest", "testing"),
    "@playwright/test": ("Playwright Test", "testing"),
    "cypress": ("Cypress", "testing"),
}

#: python distribution name -> (display name, category)
PY_FRAMEWORKS: dict[str, tuple[str, str]] = {
    "django": ("Django", "backend"),
    "djangorestframework": ("Django REST Framework", "backend-api"),
    "fastapi": ("FastAPI", "backend"),
    "flask": ("Flask", "backend"),
    "starlette": ("Starlette", "backend"),
    "sanic": ("Sanic", "backend"),
    "tornado": ("Tornado", "backend"),
    "pydantic": ("Pydantic", "validation"),
    "sqlalchemy": ("SQLAlchemy", "orm"),
    "uvicorn": ("Uvicorn", "server"),
    "gunicorn": ("Gunicorn", "server"),
    "celery": ("Celery", "queue"),
}

_REQ_LINE_RE = re.compile(r"^\s*([A-Za-z0-9_.\-]+)\s*(?:[<>=!~\[].*)?$")


class FrameworkDetector:
    """Detects the stack from manifests plus a few signature files."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.warnings: list[AnalysisWarning] = []
        self._package_json: dict | None = None
        self._package_json_loaded = False

    # -- manifests ---------------------------------------------------------

    def package_json(self) -> dict | None:
        if self._package_json_loaded:
            return self._package_json
        self._package_json_loaded = True
        path = self.root / "package.json"
        if not path.is_file():
            return None
        try:
            self._package_json = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            self.warnings.append(
                AnalysisWarning(
                    scope="framework",
                    message=f"package.json could not be parsed: {exc}",
                    file="package.json",
                )
            )
            self._package_json = None
        return self._package_json

    def npm_dependencies(self) -> dict[str, str]:
        """Merged dependencies + devDependencies + peerDependencies."""
        pkg = self.package_json()
        if not pkg:
            return {}
        merged: dict[str, str] = {}
        for key in ("dependencies", "devDependencies", "peerDependencies"):
            section = pkg.get(key)
            if isinstance(section, dict):
                for name, version in section.items():
                    if isinstance(version, str):
                        merged.setdefault(name, version)
        return merged

    def python_dependencies(self) -> dict[str, str]:
        """Distribution names from pyproject/requirements files."""
        found: dict[str, str] = {}

        pyproject = self.root / "pyproject.toml"
        if pyproject.is_file():
            try:
                data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            except (tomllib.TOMLDecodeError, OSError) as exc:
                self.warnings.append(
                    AnalysisWarning(
                        scope="framework",
                        message=f"pyproject.toml could not be parsed: {exc}",
                        file="pyproject.toml",
                    )
                )
            else:
                deps = data.get("project", {}).get("dependencies", []) or []
                poetry = (
                    data.get("tool", {}).get("poetry", {}).get("dependencies", {}) or {}
                )
                for spec in deps:
                    if isinstance(spec, str):
                        name = re.split(r"[<>=!~\[; ]", spec.strip(), maxsplit=1)[0]
                        if name:
                            found.setdefault(name.lower(), "")
                for name, version in poetry.items():
                    found.setdefault(
                        name.lower(), version if isinstance(version, str) else ""
                    )

        for candidate in self.root.glob("requirements*.txt"):
            try:
                lines = candidate.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in lines:
                line = line.split("#", 1)[0].strip()
                if not line or line.startswith("-"):
                    continue
                match = _REQ_LINE_RE.match(line)
                if match:
                    found.setdefault(match.group(1).lower(), "")
        return found

    def composer_json(self) -> dict | None:
        path = self.root / "composer.json"
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None

    # -- detection ---------------------------------------------------------

    def detect(self) -> list[FrameworkInfo]:
        results: list[FrameworkInfo] = []
        seen: set[tuple[str, str]] = set()

        def add(info: FrameworkInfo) -> None:
            key = (info.name, info.category)
            if key in seen:
                return
            seen.add(key)
            results.append(info)

        for name, version in self.npm_dependencies().items():
            mapping = NPM_FRAMEWORKS.get(name)
            if mapping is None:
                continue
            display, category = mapping
            add(
                FrameworkInfo(
                    name=display,
                    category=category,
                    version=version.lstrip("^~>=< ") or None,
                    confidence=Confidence.CONFIRMED,
                    evidence=[f"package.json declares {name}@{version}"],
                )
            )

        for name, version in self.python_dependencies().items():
            mapping = PY_FRAMEWORKS.get(name)
            if mapping is None:
                continue
            display, category = mapping
            add(
                FrameworkInfo(
                    name=display,
                    category=category,
                    version=version or None,
                    confidence=Confidence.CONFIRMED,
                    evidence=[f"python dependency {name}"],
                )
            )

        for info in self._detect_from_files():
            add(info)

        results.sort(key=lambda f: (_CATEGORY_ORDER.get(f.category, 50), f.name))
        return results

    def _detect_from_files(self) -> list[FrameworkInfo]:
        """Signature files that prove a framework even without a manifest."""
        found: list[FrameworkInfo] = []

        if (self.root / "manage.py").is_file():
            found.append(
                FrameworkInfo(
                    name="Django",
                    category="backend",
                    confidence=Confidence.CONFIRMED,
                    evidence=["manage.py present"],
                )
            )
        if any((self.root / n).is_file() for n in ("artisan",)):
            found.append(
                FrameworkInfo(
                    name="Laravel",
                    category="backend",
                    confidence=Confidence.CONFIRMED,
                    evidence=["artisan present"],
                )
            )
        composer = self.composer_json()
        if composer:
            require = {**composer.get("require", {}), **composer.get("require-dev", {})}
            if "laravel/framework" in require:
                found.append(
                    FrameworkInfo(
                        name="Laravel",
                        category="backend",
                        version=str(require["laravel/framework"]).lstrip("^~>=< "),
                        confidence=Confidence.CONFIRMED,
                        evidence=["composer.json requires laravel/framework"],
                    )
                )

        # SvelteKit is a directory convention as much as a dependency: a
        # `src/routes` tree next to a svelte.config is what makes filenames
        # into URLs, and it is worth recognising even in a project whose
        # manifest could not be read.
        if list(self.root.glob("svelte.config.*")) and (self.root / "src" / "routes").is_dir():
            found.append(
                FrameworkInfo(
                    name="SvelteKit",
                    category="meta-framework",
                    confidence=Confidence.CONFIRMED,
                    evidence=["svelte.config present alongside src/routes/"],
                )
            )

        for pattern, info in (
            ("vite.config.*", ("Vite", "build")),
            ("next.config.*", ("Next.js", "meta-framework")),
            ("tsconfig.json", ("TypeScript", "language")),
            ("svelte.config.*", ("Svelte", "frontend")),
            ("nuxt.config.*", ("Nuxt", "meta-framework")),
            ("vue.config.*", ("Vue", "frontend")),
            ("playwright.config.*", ("Playwright Test", "testing")),
        ):
            matches = list(self.root.glob(pattern))
            if matches:
                name, category = info
                found.append(
                    FrameworkInfo(
                        name=name,
                        category=category,
                        confidence=Confidence.CONFIRMED,
                        evidence=[f"{matches[0].name} present"],
                    )
                )

        if not (self.root / "tsconfig.json").is_file() and (self.root / "package.json").is_file():
            found.append(
                FrameworkInfo(
                    name="JavaScript",
                    category="language",
                    confidence=Confidence.LIKELY,
                    evidence=["package.json present, no tsconfig.json"],
                )
            )
        return found


_CATEGORY_ORDER = {
    "frontend": 0,
    "meta-framework": 1,
    "build": 2,
    "language": 3,
    "router": 4,
    "backend": 5,
    "backend-api": 6,
    "http-client": 7,
    "data-fetching": 8,
    "state": 9,
    "forms": 10,
    "validation": 11,
    "styling": 12,
    "ui-library": 13,
    "orm": 14,
    "server": 15,
    "testing": 16,
    "utility": 17,
}


def detect_frameworks(root: Path) -> tuple[list[FrameworkInfo], list[AnalysisWarning]]:
    detector = FrameworkDetector(root)
    return detector.detect(), detector.warnings
