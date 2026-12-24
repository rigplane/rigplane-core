#!/usr/bin/env python3
"""Validate and run narrow development checks without shell interpolation."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import time
from typing import Callable, Sequence


REVISION_RE = re.compile(r"[0-9a-f]{40}")
PATH_RE = re.compile(r"[A-Za-z0-9_./-]+")
NODEID_RE = re.compile(r"[A-Za-z0-9_./:\[\],=+@-]+")
MAX_TARGETS_PER_KIND = 64

PLAYWRIGHT_E2E_PREFIX = "frontend/tests/e2e/"
PLAYWRIGHT_SPEC_SUFFIX = ".spec.ts"

# Spec directory -> (config, needs_python_servers, project, pixel_baselines).
# The config mirrors the npm script / quick.yml leg that already runs those
# specs: visual and i18n pixel suites, the placeholder-guard and harness-reach
# guard scans, the journey fake-server scenarios, and the remote matrix
# (Chromium project only: the focused run installs Chromium, never WebKit).
# needs_python_servers mirrors the journey legs (uv + Python 3.11 +
# `uv sync --all-extras` before the run, because the config starts its fake
# web servers through `uv run`).
PLAYWRIGHT_ROUTES: tuple[tuple[str, str, bool, str | None, bool], ...] = (
    ("frontend/tests/e2e/visual/", "playwright.visual.config.ts", False, None, True),
    ("frontend/tests/e2e/i18n/", "playwright.i18n.config.ts", False, None, True),
    (
        "frontend/tests/e2e/placeholder-guard/",
        "playwright.placeholder-guard.config.ts",
        False,
        None,
        False,
    ),
    (
        "frontend/tests/e2e/harness-reach/",
        "playwright.harness-reach.config.ts",
        False,
        None,
        False,
    ),
    (
        "frontend/tests/e2e/journey/",
        "playwright.journey.config.ts",
        True,
        None,
        False,
    ),
    (
        "frontend/tests/e2e/remote/",
        "playwright.remote.config.ts",
        True,
        "chromium",
        False,
    ),
)

# Spec directories whose only config drives WebKit (no CI leg runs them):
# the focused run is Chromium-only, so these are rejected at plan time.
PLAYWRIGHT_WEBKIT_ONLY = (
    "frontend/tests/e2e/held-key/",
    "frontend/tests/e2e/slow-link/",
)

# Spec directories whose only config launches Chromium with a macOS-only
# backend (`--use-angle=metal --enable-gpu` in playwright.renderer.config.ts):
# the focused run installs Chromium on Linux only, so these are rejected at
# plan time like the WebKit-only folders.
PLAYWRIGHT_MACOS_ONLY = (
    "frontend/tests/e2e/renderers/",
)

# Artifact root for the Playwright configs of one dispatch, relative to the
# checkout root. Playwright empties outputDir at the start of every
# `playwright test` invocation, so a mixed dispatch that runs several configs
# serially would let each later config clear the earlier one's artifacts
# (frontend/test-results, journey's ../.playwright-output, the i18n .output
# dir, the shared frontend/playwright-report). Every config therefore gets its
# own --output directory and HTML report folder under this root, which the
# focused workflow uploads as one artifact.
FOCUSED_PLAYWRIGHT_ROOT = ".playwright-focused-output"


class InputError(ValueError):
    """Raised when a workflow input is outside the focused-check contract."""


def _load_array(name: str, raw: str) -> list[str]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise InputError(f"{name} must be a JSON array: {exc.msg}") from exc
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise InputError(f"{name} must be a JSON array of strings")
    if len(value) > MAX_TARGETS_PER_KIND:
        raise InputError(f"{name} has more than {MAX_TARGETS_PER_KIND} targets")
    return value


def _validate_path(
    value: str,
    *,
    roots: tuple[str, ...],
    repo: Path,
    must_be_file: bool = False,
) -> str:
    if not value or value.startswith("-") or not PATH_RE.fullmatch(value):
        raise InputError(f"unsafe target: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or path.parts[0] not in roots:
        raise InputError(f"target is outside allowed roots {roots}: {value!r}")

    candidate = repo.joinpath(*path.parts)
    try:
        candidate.resolve(strict=True).relative_to(repo.resolve(strict=True))
    except (FileNotFoundError, ValueError) as exc:
        raise InputError(
            f"target does not resolve inside the checkout: {value!r}"
        ) from exc
    if must_be_file and not candidate.is_file():
        raise InputError(f"target must be a file: {value!r}")
    return value


def _playwright_route(value: str) -> tuple[str, bool, str | None, bool]:
    """Return the (config, needs_python_servers, project, pixel) for a spec."""
    for prefix in PLAYWRIGHT_WEBKIT_ONLY:
        if value.startswith(prefix):
            raise InputError(
                f"Playwright spec needs WebKit but the focused run is "
                f"Chromium-only: {value!r}"
            )
    for prefix in PLAYWRIGHT_MACOS_ONLY:
        if value.startswith(prefix):
            raise InputError(
                f"Playwright spec needs a macOS-only Chromium backend but the "
                f"focused run is Linux-only: {value!r}"
            )
    for prefix, config, needs_python, project, pixel in PLAYWRIGHT_ROUTES:
        if value.startswith(prefix):
            return config, needs_python, project, pixel
    raise InputError(f"Playwright spec belongs to no known config: {value!r}")


def build_plan(
    *,
    revision: str,
    pytest_raw: str,
    ruff_raw: str,
    vitest_raw: str,
    playwright_raw: str,
    repo: Path,
    diagnostics_raw: str = "false",
) -> dict[str, object]:
    if diagnostics_raw not in ("true", "false"):
        raise InputError("diagnostics must be true or false")
    if not REVISION_RE.fullmatch(revision):
        raise InputError("revision must be an exact 40-character lowercase commit SHA")

    pytest_targets: list[str] = []
    for nodeid in _load_array("pytest_targets", pytest_raw):
        if not nodeid or nodeid.startswith("-") or not NODEID_RE.fullmatch(nodeid):
            raise InputError(f"unsafe pytest nodeid: {nodeid!r}")
        path_part = nodeid.split("::", 1)[0]
        _validate_path(path_part, roots=("tests",), repo=repo, must_be_file=True)
        if not path_part.endswith(".py"):
            raise InputError(f"pytest target must name a Python test file: {nodeid!r}")
        pytest_targets.append(nodeid)

    ruff_targets = [
        _validate_path(value, roots=("src", "tests"), repo=repo)
        for value in _load_array("ruff_targets", ruff_raw)
    ]

    vitest_targets: list[str] = []
    for value in _load_array("vitest_targets", vitest_raw):
        _validate_path(value, roots=("frontend",), repo=repo, must_be_file=True)
        if not value.endswith((".js", ".jsx", ".ts", ".tsx")):
            raise InputError(f"Vitest target must name a JS/TS test file: {value!r}")
        vitest_targets.append(value)

    playwright_targets: list[str] = []
    for value in _load_array("playwright_targets", playwright_raw):
        _validate_path(value, roots=("frontend",), repo=repo, must_be_file=True)
        if not (
            value.startswith(PLAYWRIGHT_E2E_PREFIX)
            and value.endswith(PLAYWRIGHT_SPEC_SUFFIX)
        ):
            raise InputError(
                f"Playwright target must be a .spec.ts file under "
                f"{PLAYWRIGHT_E2E_PREFIX}: {value!r}"
            )
        _playwright_route(value)
        playwright_targets.append(value)

    if (
        not pytest_targets
        and not ruff_targets
        and not vitest_targets
        and not playwright_targets
    ):
        raise InputError("at least one focused target is required")

    if diagnostics_raw == "true" and not pytest_targets:
        raise InputError("diagnostics requires pytest targets")

    plan = {
        "revision": revision,
        "pytest_targets": pytest_targets,
        "ruff_targets": ruff_targets,
        "vitest_targets": vitest_targets,
        "playwright_targets": playwright_targets,
    }
    if diagnostics_raw == "true":
        plan["diagnostics"] = True
    return plan


def _playwright_needs_python(plan: dict[str, object]) -> bool:
    return any(
        _playwright_route(str(value))[1]
        for value in plan["playwright_targets"]  # type: ignore[union-attr]
    )


def _playwright_needs_pixel_fonts(plan: dict[str, object]) -> bool:
    return any(
        _playwright_route(str(value))[3]
        for value in plan["playwright_targets"]  # type: ignore[union-attr]
    )


def _record_outputs(plan: dict[str, object]) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    has_python = bool(
        plan["pytest_targets"]
        or plan["ruff_targets"]
        or _playwright_needs_python(plan)
    )
    has_frontend = bool(plan["vitest_targets"] or plan["playwright_targets"])
    has_playwright = bool(plan["playwright_targets"])
    with Path(output_path).open("a", encoding="utf-8") as output:
        output.write(f"has_python={str(has_python).lower()}\n")
        output.write(f"has_frontend={str(has_frontend).lower()}\n")
        output.write(f"has_playwright={str(has_playwright).lower()}\n")
        output.write(
            "playwright_pixel="
            f"{str(has_playwright and _playwright_needs_pixel_fonts(plan)).lower()}\n"
        )


Runner = Callable[..., subprocess.CompletedProcess[bytes]]


def execute_plan(
    plan: dict[str, object],
    *,
    repo: Path,
    runner: Runner = subprocess.run,
    diagnostics_dir: Path | None = None,
) -> list[dict[str, object]]:
    diagnostic = plan.get("diagnostics", False)
    if diagnostic and diagnostics_dir is None:
        raise InputError("diagnostics requires an output directory")
    commands: list[tuple[str, list[str], Path, dict[str, str] | None]] = []
    pytest_targets = list(plan["pytest_targets"])  # type: ignore[union-attr]
    ruff_targets = list(plan["ruff_targets"])  # type: ignore[union-attr]
    vitest_targets = list(plan["vitest_targets"])  # type: ignore[union-attr]
    playwright_targets = list(plan["playwright_targets"])  # type: ignore[union-attr]

    if pytest_targets:
        options = (
            [
                "-n",
                "4",
                "--timeout=300",
                "--timeout-method=thread",
                "--max-worker-restart=0",
                "--tb=long",
                "-ra",
                "-p",
                "pytest_worker_diagnostics",
            ]
            if diagnostic
            else []
        )
        commands.append(
            (
                "pytest",
                ["uv", "run", "pytest", *pytest_targets, *options],
                repo,
                None,
            )
        )
    if ruff_targets:
        commands.extend(
            (
                (
                    "ruff-check",
                    ["uv", "run", "ruff", "check", *ruff_targets],
                    repo,
                    None,
                ),
                (
                    "ruff-format",
                    ["uv", "run", "ruff", "format", "--check", *ruff_targets],
                    repo,
                    None,
                ),
            )
        )
    if vitest_targets:
        relative_targets = [
            str(PurePosixPath(value).relative_to("frontend"))
            for value in vitest_targets
        ]
        commands.append(
            (
                "vitest",
                ["npm", "exec", "--", "vitest", "run", *relative_targets],
                repo / "frontend",
                None,
            )
        )
    if playwright_targets:
        # One `playwright test -c <config>` per config, mirroring the npm
        # script / quick.yml leg that already runs those specs; the specs
        # are passed as positional filters, the way test:e2e:chrome-top-inset
        # passes chrome-top-inset.spec.ts. Ports come from the configs
        # themselves, shifted by the journey offset below and the focused
        # job's RP_*_PORT step env when this job shares a host with the quick legs
        # (MOR-2830); CI=1 selects the CI reporters and refuses reused
        # servers, the same as the ambient CI=true on the runner.
        grouped: dict[str, list[str]] = {}
        for value in playwright_targets:
            config = _playwright_route(str(value))[0]
            grouped.setdefault(config, []).append(str(value))
        # Absolute: Playwright runs from frontend/, the upload step reads the
        # root under the checkout.
        pw_root = repo.resolve() / FOCUSED_PLAYWRIGHT_ROOT
        for config, specs in grouped.items():
            project = _playwright_route(specs[0])[2]
            short = Path(config).name.removeprefix("playwright.").removesuffix(
                ".config.ts"
            )
            # Each config writes its own --output directory and HTML report
            # folder under one root (FOCUSED_PLAYWRIGHT_ROOT), so a mixed
            # dispatch cannot clear an earlier config's artifacts. Both HTML
            # directory variables point at the same folder: OUTPUT_DIR is the
            # current name, REPORT the legacy one, and unknown variables are
            # ignored, so exactly one of them takes effect on any version.
            output_dir = pw_root / short / "output"
            report_dir = pw_root / short / "report"
            argv = ["npx", "playwright", "test", "-c", f"./{config}"]
            if project is not None:
                argv += ["--project", project]
            argv += ["--output", str(output_dir)]
            argv += [
                str(PurePosixPath(spec).relative_to("frontend")) for spec in specs
            ]
            commands.append(
                (
                    f"playwright-{short}",
                    argv,
                    repo / "frontend",
                    {
                        **os.environ,
                        "CI": "1",
                        "PLAYWRIGHT_HTML_OUTPUT_DIR": str(report_dir),
                        "PLAYWRIGHT_HTML_REPORT": str(report_dir),
                        # Journey only: the remote specs read the same variable
                        # while their web server has a fixed port.
                        **({"JOURNEY_PORT_OFFSET": "6800"} if short == "journey" else {}),
                    },
                )
            )

    results: list[dict[str, object]] = []
    for name, command, cwd, command_env in commands:
        started = time.monotonic()
        if diagnostic and name == "pytest":
            env = os.environ.copy()
            env.update(
                UV_PYTHON="3.11.17",
                PYTHONPATH=str(Path(__file__).resolve().parent),
                RIGPLANE_WORKER_DIAG_DIR=str(diagnostics_dir.resolve()),
            )
            completed = runner(command, cwd=cwd, check=False, env=env)
        elif command_env is not None:
            completed = runner(command, cwd=cwd, check=False, env=command_env)
        else:
            completed = runner(command, cwd=cwd, check=False)
        results.append(
            {
                "name": name,
                "argv": command,
                "returncode": completed.returncode,
                "duration_seconds": round(time.monotonic() - started, 3),
            }
        )
    return results


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--results", type=Path)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--diagnostics-dir", type=Path)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv or sys.argv[1:])
    try:
        plan = build_plan(
            revision=os.environ.get("FOCUSED_REVISION", ""),
            pytest_raw=os.environ.get("FOCUSED_PYTEST_TARGETS", "[]"),
            ruff_raw=os.environ.get("FOCUSED_RUFF_TARGETS", "[]"),
            vitest_raw=os.environ.get("FOCUSED_VITEST_TARGETS", "[]"),
            playwright_raw=os.environ.get("FOCUSED_PLAYWRIGHT_TARGETS", "[]"),
            repo=args.repo,
            diagnostics_raw=os.environ.get("FOCUSED_DIAGNOSTICS", "false"),
        )
    except InputError as exc:
        print(f"focused-check input rejected: {exc}", file=sys.stderr)
        return 2

    args.plan.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    _record_outputs(plan)
    if not args.execute:
        return 0

    if args.results is None:
        print("--results is required with --execute", file=sys.stderr)
        return 2
    if plan.get("diagnostics") and args.diagnostics_dir is None:
        print("--diagnostics-dir is required for diagnostics", file=sys.stderr)
        return 2
    results = execute_plan(plan, repo=args.repo, diagnostics_dir=args.diagnostics_dir)
    args.results.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return 0 if all(result["returncode"] == 0 for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
