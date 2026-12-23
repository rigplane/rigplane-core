"""Contract tests for the quick mapped-test shadow (MOR-5324).

SHADOW ONLY: the selection rule this pins never decides which tests run.
The file also runs with ``--noconftest`` with only pytest and pyyaml
installed, so it imports nothing but stdlib modules (plus pytest, yaml),
builds small temporary git repositories, and drives the selector and the
verdict helpers directly.
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"


def load_script(name: str):
    path = SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


SELECTOR = load_script("shadow_mapped_tests")


def write_tree(repo: Path, files: dict[str, str], env: dict) -> None:
    for path, content in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(
        ["git", "add", "-A"], cwd=repo, check=True, capture_output=True, env=env
    )


def make_repo(
    base_files: dict[str, str], head_changes: dict[str, str] | None = None
) -> tuple[Path, str, str]:
    """A git repo with a base commit and a head commit on top of it.

    The head tree is the base tree overlaid with `head_changes`; every key
    of the overlay counts as changed, everything else counts as context.
    """
    import tempfile

    repo = Path(tempfile.mkdtemp(prefix="shadow-test-"))
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": str(repo),
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=repo,
        check=True,
        capture_output=True,
        env=env,
    )
    write_tree(repo, base_files, env)
    subprocess.run(
        ["git", "commit", "-m", "base"],
        cwd=repo,
        check=True,
        capture_output=True,
        env=env,
    )
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()
    write_tree(repo, head_changes or {}, env)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "head"],
        cwd=repo,
        check=True,
        capture_output=True,
        env=env,
    )
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()
    return repo, base, head


def report_for(
    base_files: dict[str, str],
    head_changes: dict[str, str] | None = None,
    **kwargs,
) -> "SELECTOR.ShadowReport":
    repo, base, head = make_repo(base_files, head_changes)
    return SELECTOR.make_report(repo, base, head, event="pull_request", **kwargs)


def python_mode(
    base: dict[str, str], changes: dict[str, str] | None = None
) -> "SELECTOR.TierSelection":
    return report_for(base, changes).python


# ---------------------------------------------------------------------------
# Python selection
# ---------------------------------------------------------------------------

TWO_STEP = {
    "src/rigplane/core/civ.py": "VALUE = 1\n",
    "src/rigplane/core/middle.py": "from rigplane.core import civ\n",
    "tests/test_direct.py": "from rigplane.core import middle\n",
    "tests/test_two_steps.py": "from rigplane.core import middle\n",
    "tests/test_three_steps.py": "import tests.test_direct\n",
    "tests/test_unrelated.py": "VALUE = 2\n",
}


CIV_BUMP = {"src/rigplane/core/civ.py": "VALUE = 2\n"}


def test_two_import_steps_selected_three_not() -> None:
    report = report_for(TWO_STEP, CIV_BUMP)
    assert report.python.mode == "mapped"
    assert report.python.selected == ["tests/test_direct.py", "tests/test_two_steps.py"]


def test_type_checking_imports_are_not_edges() -> None:
    base = {
        **TWO_STEP,
        "tests/test_guarded.py": (
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from rigplane.core import civ\n"
        ),
    }
    assert report_for(base, CIV_BUMP).python.selected == [
        "tests/test_direct.py",
        "tests/test_two_steps.py",
    ]


def test_lazy_map_and_reexport_resolve() -> None:
    base = {
        "src/rigplane/__init__.py": (
            "from rigplane.core import middle\n"
            "_LAZY_MAP: dict[str, tuple[str, str]] = {\n"
            '    "civ": ("rigplane.core.civ", "VALUE"),\n'
            "}\n"
        ),
        "src/rigplane/core/civ.py": "VALUE = 1\n",
        "src/rigplane/core/middle.py": "MIDDLE = 1\n",
        "tests/test_lazy.py": "from rigplane import civ\n",
        "tests/test_reexport.py": "from rigplane import middle\n",
    }
    # A `from rigplane import civ` resolves through the _LAZY_MAP table to
    # the defining module, not to the package __init__.
    selected = report_for(base, CIV_BUMP).python.selected
    assert "tests/test_lazy.py" in selected
    assert "tests/test_reexport.py" not in selected
    # A `from rigplane import middle` resolves through the __init__
    # re-export to the defining module, so its importers are found.
    selected = report_for(base, {"src/rigplane/core/middle.py": "MIDDLE = 2\n"})
    assert selected.python.selected == ["tests/test_reexport.py"]


def test_conftest_fixture_edge() -> None:
    base = {
        "src/rigplane/core/civ.py": "VALUE = 1\n",
        "tests/sub/conftest.py": (
            "import pytest\n@pytest.fixture\ndef radio():\n    return 1\n"
        ),
        "tests/sub/test_uses_fixture.py": "def test_x(radio):\n    assert radio\n",
        "tests/sub/test_other.py": "VALUE = 1\n",
    }
    repo, _base, head = make_repo(base)
    tree = SELECTOR.GitTree(repo, head)
    try:
        graph = SELECTOR.PyGraph(tree)
        graph.finish()
        assert "tests/sub/conftest.py" in graph.edges["tests/sub/test_uses_fixture.py"]
        assert "tests/sub/conftest.py" not in graph.edges["tests/sub/test_other.py"]
    finally:
        tree.close()


def test_dotted_string_edge() -> None:
    base = {
        "src/rigplane/core/civ.py": "VALUE = 1\n",
        "tests/test_patched.py": 'TARGET = "rigplane.core.civ"\n',
        "tests/test_other.py": "VALUE = 1\n",
    }
    assert report_for(base, CIV_BUMP).python.selected == ["tests/test_patched.py"]


def test_tests_helper_importers_at_any_depth() -> None:
    base = {
        "tests/helper.py": "HELP = 1\n",
        "tests/test_level1.py": "from tests.helper import HELP\n",
        "tests/test_level2.py": "import tests.test_level1\n",
        "tests/test_level3.py": "import tests.test_level2\n",
        "tests/test_other.py": "VALUE = 1\n",
    }
    assert report_for(base, {"tests/helper.py": "HELP = 2\n"}).python.selected == [
        "tests/test_level1.py",
        "tests/test_level2.py",
        "tests/test_level3.py",
    ]


def test_tests_helper_full_and_relative_imports() -> None:
    base = {
        "tests/helper.py": "HELP = 1\n",
        "tests/test_from_full.py": "from tests.helper import HELP\n",
        "tests/test_from_relative.py": "from .helper import HELP\n",
        "tests/test_import_relative.py": "from . import helper\n",
        "tests/test_other.py": "VALUE = 1\n",
    }
    assert report_for(base, {"tests/helper.py": "HELP = 2\n"}).python.selected == [
        "tests/test_from_full.py",
        "tests/test_from_relative.py",
        "tests/test_import_relative.py",
    ]


def test_rigplane_testkit_import_edge() -> None:
    base = {
        "rigplane_testkit/fake.py": "FAKE = 1\n",
        "tests/test_fake_user.py": "from rigplane_testkit.fake import FAKE\n",
        "tests/test_other.py": "VALUE = 1\n",
    }
    repo, _base, head = make_repo(base)
    tree = SELECTOR.GitTree(repo, head)
    try:
        graph = SELECTOR.PyGraph(tree)
        graph.finish()
        assert "rigplane_testkit/fake.py" in graph.edges["tests/test_fake_user.py"]
        assert "rigplane_testkit/fake.py" not in graph.edges["tests/test_other.py"]
    finally:
        tree.close()


def test_fixture_directory_name_mention() -> None:
    base = {
        "tests/fixtures/kenwood/mode.txt": "FM\n",
        # The path keeps the changed file mapped; the bare directory name
        # is what selects this test.
        "tests/test_path.py": "P = 'tests/fixtures/kenwood/mode.txt'\n",
        "tests/test_kenwood.py": "MODEL = 'kenwood'\n",
        "tests/test_other.py": "VALUE = 1\n",
    }
    selected = report_for(
        base, {"tests/fixtures/kenwood/mode.txt": "AM\n"}
    ).python.selected
    assert "tests/test_kenwood.py" in selected
    assert "tests/test_other.py" not in selected


def test_scanner_tests_selected_on_src_change() -> None:
    base = {
        "src/rigplane/core/civ.py": "VALUE = 1\n",
        "tests/test_scanner.py": "import os\nFILES = list(os.walk('.'))\n",
        "tests/test_other.py": "VALUE = 1\n",
    }
    selected = report_for(base, CIV_BUMP).python.selected
    assert "tests/test_scanner.py" in selected
    assert "tests/test_other.py" not in selected


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        "uv.lock",
        ".importlinter",
        "tests/conftest.py",
        "tests/sub/conftest.py",
        "rigs/ic705.toml",
        "contracts/schema.json",
        "rigplane_testkit/fake.py",
        "src/rigplane/__init__.py",
        "src/rigplane/core/data.json",
    ],
)
def test_every_all_trigger(path: str) -> None:
    base = {**TWO_STEP, path: "x = 1\n"}
    changes = {path: "x = 2\n"}
    if path == "rigplane_testkit/fake.py":
        # rigplane_testkit/ alone is not a core path, so the Python tier
        # is "none"; with a core file alongside, the trigger fires.
        changes["src/rigplane/core/civ.py"] = "VALUE = 2\n"
    tier = python_mode(base, changes)
    assert tier.mode == "all", path
    assert tier.selected == []


def test_version_only_selects_pyproject_mentions() -> None:
    base = {
        "pyproject.toml": 'version = "3.6.8"\n',
        "uv.lock": 'version = "3.6.8"\n',
        "tests/test_version.py": "TOML = 'pyproject'\n",
        "tests/test_other.py": "VALUE = 1\n",
    }
    changes = {
        "pyproject.toml": 'version = "3.6.9"\n',
        "uv.lock": 'version = "3.6.9"\n',
    }
    tier = python_mode(base, changes)
    assert tier.mode == "version"
    assert tier.selected == ["tests/test_version.py"]


def test_version_only_ignores_non_version_lines() -> None:
    base = {
        "pyproject.toml": 'version = "3.6.8"\n',
        "tests/test_version.py": "TOML = 'pyproject'\n",
    }
    changes = {"pyproject.toml": 'version = "3.6.9"\nrequires-python = ">=3.11"\n'}
    assert python_mode(base, changes).mode == "all"


def test_python_time_share_uses_durations() -> None:
    durations = {
        "tests/test_direct.py::test_a": 3.0,
        "tests/test_two_steps.py::test_a": 1.0,
        "tests/test_three_steps.py::test_a": 6.0,
    }
    base = {
        **TWO_STEP,
        "tests/fixtures/pytest_durations.json": json.dumps(durations),
    }
    report = report_for(base, CIV_BUMP)
    assert report.python_time_share == pytest.approx((3.0 + 1.0) / 10.0)


def test_python_time_share_missing_durations_is_none() -> None:
    assert report_for(TWO_STEP, CIV_BUMP).python_time_share is None


# ---------------------------------------------------------------------------
# Frontend selection
# ---------------------------------------------------------------------------

FE_BASE = {
    "frontend/src/lib/store.ts": "export const store = 1;\n",
    "frontend/src/lib/other.ts": "export const other = 1;\n",
    "frontend/src/lib/disk.test.ts": (
        "import { readFileSync } from 'node:fs';\n"
        "export const data = readFileSync('./golden.json', 'utf8');\n"
    ),
    "frontend/src/lib/plain.test.ts": "export const plain = 1;\n",
    "frontend/src/lib/uses-store.test.ts": "import { store } from '$lib/store';\n",
    "frontend/tests/e2e/journey/operator-journey.spec.ts": "export const spec = 1;\n",
    "frontend/tests/e2e/journey/panorama-settle.spec.ts": "export const spec = 1;\n",
}


def test_frontend_reach_selects_importers() -> None:
    report = report_for(
        FE_BASE, {"frontend/src/lib/store.ts": "export const store = 2;\n"}
    )
    assert report.frontend_unit.mode == "mapped"
    # The importer through $lib, plus the disk-reading test: a shipped
    # (non-test) file changed, so every test that reads files from disk runs.
    assert report.frontend_unit.selected == [
        "frontend/src/lib/disk.test.ts",
        "frontend/src/lib/uses-store.test.ts",
    ]


def test_frontend_all_triggers() -> None:
    for path in ("frontend/package.json", "frontend/vite.config.ts"):
        base = {**FE_BASE, path: "{}\n"}
        tier = report_for(base, {path: '{"x": 1}\n'}).frontend_unit
        assert tier.mode == "all", path
        assert tier.selected == []


def test_frontend_basename_mention() -> None:
    base = {
        **FE_BASE,
        "frontend/src/lib/named.ts": "export const named = 1;\n",
        "frontend/src/lib/named.test.ts": "export const x = 'named.ts';\n",
    }
    report = report_for(
        base, {"frontend/src/lib/named.ts": "export const named = 2;\n"}
    )
    assert "frontend/src/lib/named.test.ts" in report.frontend_unit.selected
    assert "frontend/src/lib/plain.test.ts" not in report.frontend_unit.selected


def test_disk_reading_tests_on_e2e_only_change() -> None:
    # The journey-waits case: only an e2e helper changed, so the unit test
    # that reads files from disk still runs even though nothing imports it.
    base = {
        **FE_BASE,
        "frontend/src/lib/journey-waits.test.ts": (
            "import { readdirSync } from 'node:fs';\n"
            "import { waitFor } from '../../tests/e2e/waits';\n"
            "export const entries = readdirSync('./cases');\n"
        ),
        "frontend/tests/e2e/waits.ts": "export const waitFor = 1;\n",
    }
    changes = {"frontend/tests/e2e/waits.ts": "export const waitFor = 2;\n"}
    report = report_for(base, changes)
    assert "frontend/src/lib/journey-waits.test.ts" in report.frontend_unit.selected
    assert "frontend/src/lib/plain.test.ts" not in report.frontend_unit.selected


def test_journey_spec_change_selects_lintfiles_test_not_path_only() -> None:
    # A changed journey spec counts as a shipped change, so every
    # disk-reading unit test runs: the ESLint `lintFiles` test is one,
    # while a test that only imports `node:path` is not.
    base = {
        **FE_BASE,
        "frontend/src/__tests__/journey-lint.test.ts": (
            "import { ESLint } from 'eslint';\n"
            "const eslint = new ESLint();\n"
            "const results = await eslint.lintFiles(['tests/e2e/journey/**/*.ts']);\n"
        ),
        "frontend/src/lib/path-only.test.ts": (
            "import path from 'node:path';\n"
            "export const joined = path.join('a', 'b');\n"
        ),
    }
    changes = {
        "frontend/tests/e2e/journey/operator-journey.spec.ts": "export const spec = 2;\n"
    }
    report = report_for(base, changes)
    assert (
        "frontend/src/__tests__/journey-lint.test.ts" in report.frontend_unit.selected
    )
    assert "frontend/src/lib/path-only.test.ts" not in report.frontend_unit.selected


# ---------------------------------------------------------------------------
# Journey selection
# ---------------------------------------------------------------------------


def test_journey_config_change_selects_all_and_visual() -> None:
    report = report_for(FE_BASE, {".github/workflows/quick.yml": "# bump\n"})
    assert report.journeys.mode == "all"
    assert report.journeys.selected == []
    assert report.journeys.total == 2
    assert report.visual.mode == "all"


def test_journey_web_server_change_selects_all_and_visual() -> None:
    base = {**FE_BASE, "tests/e2e/journey_web_server.py": "PORT = 1\n"}
    report = report_for(base, {"tests/e2e/journey_web_server.py": "PORT = 2\n"})
    assert report.journeys.mode == "all"
    assert report.visual.mode == "all"


def test_journey_wide_area_selects_all_and_visual() -> None:
    base = {**FE_BASE, "frontend/src/lib/stores/ui.ts": "export const ui = 1;\n"}
    report = report_for(
        base, {"frontend/src/lib/stores/ui.ts": "export const ui = 2;\n"}
    )
    assert report.journeys.mode == "all"
    assert report.journeys.selected == []
    assert report.visual.mode == "all"


def test_journey_other_shipped_file_selects_narrow_and_visual() -> None:
    base = {**FE_BASE, "frontend/src/lib/about.ts": "export const about = 1;\n"}
    report = report_for(
        base, {"frontend/src/lib/about.ts": "export const about = 2;\n"}
    )
    assert report.journeys.mode == "mapped"
    assert report.journeys.selected == [
        "frontend/tests/e2e/journey/operator-journey.spec.ts"
    ]
    assert report.visual.mode == "all"


def test_journey_spec_only_change_selects_spec_without_visual() -> None:
    changes = {
        "frontend/tests/e2e/journey/operator-journey.spec.ts": "export const spec = 2;\n"
    }
    report = report_for(FE_BASE, changes)
    assert report.journeys.mode == "mapped"
    assert report.journeys.selected == [
        "frontend/tests/e2e/journey/operator-journey.spec.ts"
    ]
    assert report.visual.mode == "none"


def test_wide_area_constant_lists_the_panorama_family() -> None:
    # The wide area is one named constant: an import-graph walk from a
    # changed file would select almost everything through it.
    import inspect

    pattern = SELECTOR.JOURNEY_WIDE_AREA.pattern
    for fragment in ("panorama", "waterfall", "scope", "App\\.svelte"):
        assert fragment in pattern
    assert "487 of the 577" in inspect.getsource(SELECTOR)


# ---------------------------------------------------------------------------
# Report shape
# ---------------------------------------------------------------------------


def test_report_round_trip_pins_artifact_fields_and_types() -> None:
    report = report_for(TWO_STEP, CIV_BUMP, pr=17, run_id=47193983508)
    source = report.to_json()
    assert "\n" not in source  # The workflow writes it as a job-output value.
    found = json.loads(source)
    assert {name: type(value) for name, value in found.items()} == {
        "schema_version": int,
        "event": str,
        "pr": int,
        "run_id": int,
        "base": str,
        "head": str,
        "changed": list,
        "python": dict,
        "frontend_unit": dict,
        "journeys": dict,
        "visual": dict,
        "python_time_share": type(None),
    }
    assert SELECTOR.ShadowReport.parse(source) == report
    for invalid in (
        {"pr": "17"},
        {"python": {"mode": "all", "reason": "", "selected": ["x"], "total": 1}},
        {"python": {"mode": "other", "reason": "", "selected": [], "total": 0}},
        {"python_time_share": "half"},
    ):
        with pytest.raises(ValueError):
            SELECTOR.ShadowReport.parse(json.dumps({**found, **invalid}))
    bad_keys = dict(found)
    del bad_keys["visual"]
    with pytest.raises(ValueError):
        SELECTOR.ShadowReport.parse(json.dumps(bad_keys))


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------

PYTEST_LOG = """\
2026-12-23T05:00:01.0000000Z \x1b[31mFAILED tests/test_direct.py::test_a - assert\x1b[0m
2026-12-23T05:00:02.0000000Z FAILED tests/test_other.py::test_b - assert
2026-12-23T05:00:03.0000000Z ERROR tests/test_broken.py - collection error
"""

VITEST_LOG = """\
2026-12-23T05:00:01.0000000Z  \u276f frontend/src/lib/uses-store.test.ts (3 tests | 1 failed)
2026-12-23T05:00:02.0000000Z FAIL  isolated  frontend/src/lib/uses-store.test.ts > works
2026-12-23T05:00:03.0000000Z FAIL  frontend/src/lib/plain.test.ts > renders
"""

PLAYWRIGHT_LOG = (
    "2026-12-23T05:00:01.0000000Z   \u2718  12 [journey] \u203a "
    "tests/e2e/journey/operator-journey.spec.ts:10:5 \u203a loads the page\n"
    "2026-12-23T05:00:02.0000000Z   \u2718  13 [journey] \u203a "
    "frontend/tests/e2e/journey/panorama-settle.spec.ts:10:5 \u203a settles\n"
)


def judge_with(report, jobs):
    logs = {job["id"]: job.pop("log") for job in jobs}
    records, error = SELECTOR.judge(report, jobs, lambda job_id: logs[job_id])
    assert error == ""
    return records


def test_verdict_python_inside_and_outside() -> None:
    report = report_for(TWO_STEP, CIV_BUMP)
    jobs = [
        {
            "id": 1,
            "name": "quick-python-tests (1)",
            "conclusion": "failure",
            "steps": [{"name": "Run tests", "conclusion": "failure"}],
            "log": PYTEST_LOG,
        }
    ]
    records = judge_with(report, jobs)
    by_test = {tuple(r.tests): r.kind for r in records}
    assert by_test[("tests/test_direct.py::test_a",)] == "inside"
    assert by_test[("tests/test_broken.py", "tests/test_other.py::test_b")] == "outside"


def test_verdict_static_checks_always_covered() -> None:
    report = report_for(TWO_STEP, CIV_BUMP)
    jobs = [
        {
            "id": 2,
            "name": "quick-python",
            "conclusion": "failure",
            "steps": [{"name": "Ruff", "conclusion": "failure"}],
            "log": "error: unused import\n",
        },
        {
            "id": 3,
            "name": "quick-frontend",
            "conclusion": "failure",
            "steps": [
                {
                    "name": "Frontend install + check + tests + build",
                    "conclusion": "failure",
                }
            ],
            "log": "error TS2322: Type 'string' is not assignable\n",
        },
    ]
    records = judge_with(report, jobs)
    assert all(r.kind == "inside" for r in records)
    assert {r.tier for r in records} == {"python", "frontend_unit"}


def test_verdict_frontend_inside_and_outside() -> None:
    base = {
        **FE_BASE,
        "frontend/src/lib/other.ts": "export const other = 1;\n",
    }
    report = report_for(
        base, {"frontend/src/lib/store.ts": "export const store = 2;\n"}
    )
    jobs = [
        {
            "id": 4,
            "name": "quick-frontend",
            "conclusion": "failure",
            "steps": [
                {
                    "name": "Frontend install + check + tests + build",
                    "conclusion": "failure",
                }
            ],
            "log": VITEST_LOG,
        }
    ]
    records = judge_with(report, jobs)
    by_test = {tuple(r.tests): r.kind for r in records}
    assert by_test[("frontend/src/lib/uses-store.test.ts",)] == "inside"
    assert by_test[("frontend/src/lib/plain.test.ts",)] == "outside"


def test_verdict_journey_inside_and_outside() -> None:
    changes = {
        "frontend/tests/e2e/journey/operator-journey.spec.ts": "export const spec = 2;\n"
    }
    report = report_for(FE_BASE, changes)
    jobs = [
        {
            "id": 5,
            "name": "quick-frontend-e2e (journey-2)",
            "conclusion": "failure",
            "steps": [
                {
                    "name": "Frontend operator-journey fake-server E2E",
                    "conclusion": "failure",
                }
            ],
            "log": PLAYWRIGHT_LOG,
        },
        {
            "id": 6,
            "name": "quick-frontend-e2e (visual)",
            "conclusion": "failure",
            "steps": [{"name": "Visual", "conclusion": "failure"}],
            "log": "some visual diff output\n",
        },
    ]
    records = judge_with(report, jobs)
    by_test = {tuple(r.tests) or (r.job,): r.kind for r in records}
    assert (
        by_test[
            ("frontend/tests/e2e/journey/operator-journey.spec.ts::loads the page",)
        ]
        == "inside"
    )
    assert (
        by_test[("frontend/tests/e2e/journey/panorama-settle.spec.ts::settles",)]
        == "outside"
    )
    assert by_test[("quick-frontend-e2e (visual)",)] == "outside"


def test_verdict_unparsed_and_unknown() -> None:
    report = report_for(TWO_STEP, CIV_BUMP)
    jobs = [
        {
            "id": 7,
            "name": "quick-python-tests (2)",
            "conclusion": "failure",
            "steps": [{"name": "Set up Python 3.11", "conclusion": "failure"}],
            "log": "python 3.11 is not installed\n",
        }
    ]
    logs = {7: jobs[0].pop("log")}
    records, error = SELECTOR.judge(report, jobs, lambda job_id: logs[job_id])
    assert error == ""
    assert [r.kind for r in records] == ["unparsed"]
    assert SELECTOR.verdict_status(records, "") == "unknown"
    summary = SELECTOR.verdict_summary(
        SELECTOR.verdict_document(report, 1, records, "")
    )
    assert "Outside the selection: none" in summary

    def failing(job_id: int) -> str:
        raise OSError("connection reset")

    records, error = SELECTOR.judge(report, jobs, failing)
    assert error != "" and records == []
    document = SELECTOR.verdict_document(report, 2, records, error)
    assert document.status == "unknown"
    assert document.attempt == 2


def test_verdict_summary_lists_outside_failures() -> None:
    report = report_for(TWO_STEP, CIV_BUMP)
    jobs = [
        {
            "id": 8,
            "name": "quick-python-tests (1)",
            "conclusion": "failure",
            "steps": [{"name": "Run tests", "conclusion": "failure"}],
            "log": PYTEST_LOG,
        }
    ]
    records = judge_with(report, jobs)
    summary = SELECTOR.verdict_summary(
        SELECTOR.verdict_document(report, 1, records, "")
    )
    assert (
        "Outside the selection: tests/test_broken.py, tests/test_other.py::test_b"
        in summary
    )


def test_verdict_contract_round_trip_and_strict_parse() -> None:
    report = report_for(TWO_STEP, CIV_BUMP, pr=17, run_id=47193983508)
    failure = SELECTOR.FailureRecord("quick-python", "python", "inside", (), "Ruff")
    document = SELECTOR.verdict_document(report, 3, [failure], "")
    source = document.to_json()
    assert "\n" not in source
    assert set(json.loads(source)) == {
        "schema_version",
        "event",
        "pr",
        "run_id",
        "attempt",
        "base",
        "head",
        "changed",
        "python",
        "frontend_unit",
        "journeys",
        "visual",
        "python_time_share",
        "verdict",
    }
    assert SELECTOR.ShadowVerdict.parse(source) == document
    for invalid in (
        {**json.loads(source), "attempt": True},
        {**json.loads(source), "pr": "17"},
        {
            **json.loads(source),
            "verdict": {
                "status": "outside",
                "reason": "",
                "failures": [
                    {
                        "job": "j",
                        "tier": "python",
                        "kind": "sideways",
                        "tests": [],
                        "step": "s",
                    }
                ],
            },
        },
        {
            **json.loads(source),
            "verdict": {
                "status": "clean",
                "reason": "",
                "failures": [
                    {
                        "job": "j",
                        "tier": "python",
                        "kind": "inside",
                        "tests": "tests/test_x.py",
                        "step": "s",
                    }
                ],
            },
        },
        {k: v for k, v in json.loads(source).items() if k != "visual"},
    ):
        with pytest.raises(ValueError):
            SELECTOR.ShadowVerdict.parse(json.dumps(invalid))


def test_verdict_outside_wins_over_error_and_unparsed() -> None:
    report = report_for(TWO_STEP, CIV_BUMP)
    outside = SELECTOR.FailureRecord(
        "quick-python-tests (1)",
        "python",
        "outside",
        ("tests/test_other.py::test_b",),
        "Run tests",
    )
    unparsed = SELECTOR.FailureRecord(
        "quick-python-tests (2)", "python", "unparsed", (), "Set up Python"
    )
    assert SELECTOR.verdict_status([unparsed], "") == "unknown"
    assert SELECTOR.verdict_status([outside, unparsed], "") == "outside"
    document = SELECTOR.verdict_document(report, 1, [outside, unparsed], "boom")
    assert document.status == "outside"
    assert document.reason == "boom"
    assert SELECTOR.ShadowVerdict.parse(document.to_json()) == document
    clean = SELECTOR.verdict_document(report, 1, [], "boom")
    assert clean.status == "unknown"


def test_verdict_static_job_needs_no_log() -> None:
    report = report_for(TWO_STEP, CIV_BUMP)
    jobs = [
        {
            "id": 9,
            "name": "quick-python",
            "conclusion": "failure",
            "steps": [{"name": "Ruff", "conclusion": "failure"}],
        }
    ]

    def failing(job_id: int) -> str:
        raise AssertionError("static jobs must not download logs")

    records, error = SELECTOR.judge(report, jobs, failing)
    assert error == ""
    assert records == [
        SELECTOR.FailureRecord("quick-python", "python", "inside", (), "Ruff")
    ]


def test_verdict_summary_lists_selection_per_tier() -> None:
    report = report_for(TWO_STEP, CIV_BUMP)
    summary = SELECTOR.verdict_summary(SELECTOR.verdict_document(report, 1, [], ""))
    assert "- Status: `clean`" in summary
    assert "- Python: `mapped` (2 of 4)" in summary
    assert "- Outside the selection: none" in summary


def test_unmentioned_non_python_core_file_selects_all() -> None:
    base = {
        **TWO_STEP,
        "src/rigplane/core/data.json": '{"a": 1}\n',
        "src/rigplane/core/other.txt": "hello\n",
        "tests/test_other_file.py": "X = 'other.txt'\n",
    }
    # other.txt is mentioned by a test, data.json by none: the
    # unmentioned file must still select everything.
    changes = {
        "src/rigplane/core/data.json": '{"a": 2}\n',
        "src/rigplane/core/other.txt": "hello!\n",
    }
    tier = report_for(base, changes).python
    assert tier.mode == "all"
    assert tier.selected == []


def test_mentioned_non_python_core_files_stay_mapped() -> None:
    base = {
        **TWO_STEP,
        "src/rigplane/core/data.json": '{"a": 1}\n',
        "tests/test_data.py": "X = 'data.json'\n",
    }
    tier = report_for(base, {"src/rigplane/core/data.json": '{"a": 2}\n'}).python
    assert tier.mode == "mapped"


class _RecordingHandler(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def do_GET(self):  # noqa: N802
        _RecordingHandler.seen.append((self.path, self.headers.get("Authorization")))
        if self.path == "/api":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.port}/raw")
            self.end_headers()
        else:
            body = b"log"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def log_message(self, *args) -> None:  # noqa: ANN002, ANN020
        pass


def test_authorization_header_not_sent_to_redirect_target() -> None:
    server = http.server.HTTPServer(("127.0.0.1", 0), _RecordingHandler)
    server.port = server.server_address[1]
    _RecordingHandler.seen = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.port}/api"
        status, _headers, _body = SELECTOR.authorized_get(url, "test-token-1")
        assert status == 302
        SELECTOR.anonymous_get(f"http://127.0.0.1:{server.port}/raw")
    finally:
        server.shutdown()
        thread.join()
    by_path = dict(_RecordingHandler.seen)
    assert by_path["/api"] == "Bearer test-token-1"
    assert by_path["/raw"] is None


# ---------------------------------------------------------------------------
# Workflow contract
# ---------------------------------------------------------------------------


def test_quick_shadow_is_bounded_and_does_not_gate_other_jobs() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/quick.yml").read_text())["jobs"]
    classify = jobs["classify"]
    # The classify step no longer reports: no extra step, no extra output,
    # no ~10 s on the critical path of every PR.
    assert "shadow_report" not in classify.get("outputs", {})
    assert not any(step.get("id") == "shadow-mapped" for step in classify["steps"])
    assert not any(
        "shadow_mapped_tests" in str(step.get("run", "")) for step in classify["steps"]
    )

    upload_job = jobs["shadow-mapped-upload"]
    assert (
        upload_job["if"].strip()
        == "!cancelled() && github.event_name == 'pull_request'"
    )
    assert upload_job["continue-on-error"] is True
    assert upload_job["timeout-minutes"] == 10
    assert upload_job["runs-on"] == ["self-hosted", "Linux", "light"]
    assert upload_job["needs"] == [
        "classify",
        "quick-frontend",
        "quick-frontend-e2e",
        "quick-python",
        "quick-python-tests",
    ]
    steps = upload_job["steps"]
    # The upload job computes the selection and the verdict: it resolves
    # the merge-checkout pair through the PR head SHA from the event.
    verdict = next(s for s in steps if s.get("name", "").startswith("Judge"))
    script = ".github/scripts/shadow_mapped_tests.py"
    assert f"python3 {script} verdict" in verdict["run"]
    assert '--expect-head "$PR_HEAD_SHA"' in verdict["run"]
    assert "${{ github.event.pull_request.head.sha }}" not in verdict["run"]
    assert verdict["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert verdict["env"]["PR_HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
    upload = steps[-1]
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert upload["with"]["name"].startswith("shadow-mapped-tests")
    assert upload["with"]["path"] == "${{ runner.temp }}/shadow-verdict.json"

    other_names = jobs.keys() - {"classify", "shadow-mapped-upload"}
    other_jobs = yaml.safe_dump({name: jobs[name] for name in other_names})
    assert "shadow-mapped" not in other_jobs and "shadow_report" not in other_jobs
    assert "actions/upload-artifact" not in yaml.safe_dump(classify["steps"])
    assert "shadow-mapped-upload" not in jobs["quick"]["needs"]

    assert any(
        step.get("if") == "needs.classify.outputs.ci == 'true'"
        and "pytest --noconftest" in step.get("run", "")
        and "tests/test_shadow_mapped_tests.py" in step["run"]
        for step in jobs["quick-python"]["steps"]
    )
