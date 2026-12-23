"""Contract tests for the shadow day report (MOR-5324).

Runs with ``--noconftest`` with only pytest installed: stdlib only,
small temporary git repositories, and a fake `gh` that serves API
answers from memory. No network, no builds.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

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
COMPARE = load_script("shadow_mapped_compare")

REPO = "rigplane/rigplane-core"

TWO_STEP = {
    "src/rigplane/core/civ.py": "VALUE = 1\n",
    "src/rigplane/core/middle.py": "from rigplane.core import civ\n",
    "tests/test_direct.py": "from rigplane.core import middle\n",
    "tests/test_two_steps.py": "from rigplane.core import middle\n",
    "tests/test_three_steps.py": "import tests.test_direct\n",
    "tests/test_unrelated.py": "VALUE = 2\n",
}

CIV_BUMP = {"src/rigplane/core/civ.py": "VALUE = 2\n"}

FE_FILES = {
    "frontend/src/lib/store.ts": "export const store = 1;\n",
    "frontend/src/lib/plain.test.ts": "export const plain = 1;\n",
    "frontend/src/lib/uses-store.test.ts": "import { store } from '$lib/store';\n",
}

PYTEST_OUTSIDE_LOG = (
    "2026-12-23T05:00:01.0000000Z FAILED tests/test_other.py::test_b - assert\n"
)

VITEST_OUTSIDE_LOG = (
    "2026-12-23T05:00:01.0000000Z FAIL frontend/src/lib/plain.test.ts > renders\n"
)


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
    repo = Path(tempfile.mkdtemp(prefix="shadow-compare-test-"))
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
    # The day report resolves base = merge-base(head, origin/main).
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", base],
        cwd=repo,
        check=True,
        capture_output=True,
        env=env,
    )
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


def make_report(repo: Path, base: str, head: str):
    return SELECTOR.make_report(
        repo, base, head, event="pull_request", pr=77, run_id=11
    )


class FakeGh:
    """Serves canned API answers; records the escapes-flag negotiation."""

    def __init__(self) -> None:
        self.artifacts: dict[int, list[dict]] = {}
        self.verdicts: dict[int, str] = {}
        self.jobs: dict[tuple[int, int], list[dict]] = {}
        self.logs: dict[int, str] = {}

    def api_json(self, endpoint: str):
        if "/artifacts?" in endpoint:
            run_id = int(endpoint.split("/runs/")[1].split("/")[0])
            return {"artifacts": self.artifacts.get(run_id, [])}
        if "/attempts/" in endpoint and "/jobs?" in endpoint:
            tail = endpoint.split("/runs/")[1]
            run_id = int(tail.split("/")[0])
            attempt = int(tail.split("/attempts/")[1].split("/")[0])
            return {"jobs": self.jobs.get((run_id, attempt), [])}
        raise AssertionError(f"unexpected endpoint: {endpoint}")

    def api_bytes(self, endpoint: str, destination: Path) -> None:
        if endpoint.endswith("/zip"):
            artifact_id = int(endpoint.split("/artifacts/")[1].split("/")[0])
            with zipfile.ZipFile(destination, "w") as bundle:
                bundle.writestr("shadow-verdict.json", self.verdicts[artifact_id])
        elif endpoint.endswith("/logs"):
            job_id = int(endpoint.split("/jobs/")[1].split("/")[0])
            destination.write_bytes(self.logs[job_id].encode("utf-8"))
        else:  # pragma: no cover
            raise AssertionError(f"unexpected endpoint: {endpoint}")


def download_verdicts(gh: FakeGh, run_id: int, verdicts: list) -> None:
    """Store verdict JSONs as downloadable artifacts for one run."""
    gh.artifacts[run_id] = []
    for index, verdict in enumerate(verdicts):
        artifact_id = 100 + index
        attempt = verdict.attempt
        name = (
            "shadow-mapped-tests"
            if attempt == 1 and index == 0
            else f"shadow-mapped-tests-attempt-{attempt}"
        )
        gh.artifacts[run_id].append({"id": artifact_id, "name": name})
        gh.verdicts[artifact_id] = verdict.to_json()


def make_run(
    run_id: int = 11,
    head: str = "h",
    branch: str = "feat",
    pr: int | None = 77,
    attempts: int = 1,
    conclusion: str = "success",
) -> dict:
    run: dict = {
        "id": run_id,
        "head_sha": head,
        "head_branch": branch,
        "run_attempt": attempts,
        "conclusion": conclusion,
        "created_at": "2026-12-23T00:00:00Z",
    }
    if pr is not None:
        run["pull_requests"] = [{"number": pr}]
    return run


def failed_job(job_id: int, name: str) -> dict:
    return {
        "id": job_id,
        "name": name,
        "conclusion": "failure",
        "steps": [{"name": "Run tests", "conclusion": "failure"}],
    }


def passed_job(job_id: int, name: str) -> dict:
    return {
        "id": job_id,
        "name": name,
        "conclusion": "success",
        "steps": [{"name": "Run tests", "conclusion": "success"}],
    }


def skipped_job(job_id: int, name: str) -> dict:
    return {
        "id": job_id,
        "name": name,
        "conclusion": "skipped",
        "steps": [],
    }


def cancelled_job(job_id: int, name: str) -> dict:
    return {
        "id": job_id,
        "name": name,
        "conclusion": "cancelled",
        "steps": [],
    }


def outside_record(job: str) -> object:
    return SELECTOR.FailureRecord(
        job, "python", "outside", ("tests/test_other.py::test_b",), "Run tests"
    )


# ---------------------------------------------------------------------------
# Collector behaviour
# ---------------------------------------------------------------------------


def test_attempt1_outside_stays_visible_when_attempt2_is_green() -> None:
    repo, base, head = make_repo(TWO_STEP, CIV_BUMP)
    report = make_report(repo, base, head)
    verdict1 = SELECTOR.verdict_document(
        report, 1, [outside_record("quick-python-tests (1)")], ""
    )
    verdict2 = SELECTOR.verdict_document(report, 2, [], "")
    gh = FakeGh()
    download_verdicts(gh, 11, [verdict1, verdict2])
    gh.jobs[(11, 1)] = [failed_job(1, "quick-python-tests (1)")]
    gh.jobs[(11, 2)] = [passed_job(2, "quick-python-tests (1)")]
    with tempfile.TemporaryDirectory(prefix="shadow-day-") as tmp:
        record = COMPARE.analyze_run(
            gh, SELECTOR, None, REPO, make_run(head=head, attempts=2), Path(tmp)
        )
    assert record["status"] == "outside"
    assert record["failures_outside"] == ["tests/test_other.py::test_b"]
    assert record["green_on_rerun"] == ["tests/test_other.py::test_b"]
    assert record["pr"] == 77
    assert record["attempt"] == 2


def test_attempt_union_from_the_local_path() -> None:
    repo, base, head = make_repo(TWO_STEP, CIV_BUMP)
    gh = FakeGh()
    gh.jobs[(11, 1)] = [failed_job(1, "quick-python-tests (1)")]
    gh.jobs[(11, 2)] = [passed_job(2, "quick-python-tests (1)")]
    gh.logs[1] = PYTEST_OUTSIDE_LOG
    with tempfile.TemporaryDirectory(prefix="shadow-day-") as tmp:
        record = COMPARE.analyze_run(
            gh, SELECTOR, repo, REPO, make_run(head=head, attempts=2), Path(tmp)
        )
    assert record["status"] == "outside"
    assert record["failures_outside"] == ["tests/test_other.py::test_b"]
    assert record["green_on_rerun"] == ["tests/test_other.py::test_b"]


def test_two_attempts_keep_both_failures() -> None:
    repo, base, head = make_repo({**TWO_STEP, **FE_FILES}, CIV_BUMP)
    report = make_report(repo, base, head)
    assert "frontend/src/lib/plain.test.ts" not in report.frontend_unit.selected
    gh = FakeGh()
    gh.jobs[(11, 1)] = [
        failed_job(1, "quick-python-tests (1)"),
        passed_job(7, "quick-frontend"),
    ]
    gh.jobs[(11, 2)] = [
        passed_job(2, "quick-python-tests (1)"),
        failed_job(8, "quick-frontend"),
    ]
    gh.logs[1] = PYTEST_OUTSIDE_LOG
    gh.logs[8] = VITEST_OUTSIDE_LOG
    with tempfile.TemporaryDirectory(prefix="shadow-day-") as tmp:
        record = COMPARE.analyze_run(
            gh, SELECTOR, repo, REPO, make_run(head=head, attempts=2), Path(tmp)
        )
    assert record["status"] == "outside"
    assert record["failures_outside"] == [
        "frontend/src/lib/plain.test.ts",
        "tests/test_other.py::test_b",
    ]
    assert record["green_on_rerun"] == ["tests/test_other.py::test_b"]


def test_outside_wins_over_unparsed_and_counts_it() -> None:
    repo, base, head = make_repo(TWO_STEP, CIV_BUMP)
    report = make_report(repo, base, head)
    unparsed = SELECTOR.FailureRecord(
        "quick-python-tests (2)", "python", "unparsed", (), "Set up Python"
    )
    verdict = SELECTOR.verdict_document(
        report, 1, [outside_record("quick-python-tests (1)"), unparsed], ""
    )
    gh = FakeGh()
    download_verdicts(gh, 11, [verdict])
    gh.jobs[(11, 1)] = [failed_job(1, "quick-python-tests (1)")]
    with tempfile.TemporaryDirectory(prefix="shadow-day-") as tmp:
        record = COMPARE.analyze_run(
            gh, SELECTOR, None, REPO, make_run(head=head), Path(tmp)
        )
    assert record["status"] == "outside"
    assert record["failures_outside"] == ["tests/test_other.py::test_b"]
    assert record["failures_unparsed"] == ["quick-python-tests (2)"]
    totals = COMPARE.summarize([record])
    assert totals["unparsed"] == 1


def test_local_judge_error_is_unknown_unless_outside_known() -> None:
    repo, base, head = make_repo(TWO_STEP, CIV_BUMP)
    gh = FakeGh()
    gh.jobs[(11, 1)] = [failed_job(1, "quick-python-tests (1)")]
    with tempfile.TemporaryDirectory(prefix="shadow-day-") as tmp:
        record = COMPARE.analyze_run(
            gh, SELECTOR, repo, REPO, make_run(head=head), Path(tmp)
        )
    assert record["status"] == "unknown"
    assert "could not download the log" in record["reason"]


def test_pr_number_comes_from_the_verdict() -> None:
    repo, base, head = make_repo(TWO_STEP, CIV_BUMP)
    report = make_report(repo, base, head)
    verdict = SELECTOR.verdict_document(report, 1, [], "")
    gh = FakeGh()
    download_verdicts(gh, 11, [verdict])
    gh.jobs[(11, 1)] = [passed_job(1, "quick-python-tests (1)")]
    run = make_run(head=head, pr=None)
    with tempfile.TemporaryDirectory(prefix="shadow-day-") as tmp:
        record = COMPARE.analyze_run(gh, SELECTOR, None, REPO, run, Path(tmp))
    assert record["status"] == "clean"
    assert record["pr"] == 77


def test_cancelled_and_not_run_statuses() -> None:
    cancelled = make_run(run_id=21, pr=1, conclusion="cancelled")
    not_run = make_run(run_id=22, pr=2, conclusion="success")
    gh = FakeGh()
    gh.jobs[(21, 1)] = [cancelled_job(5, "quick-python-tests (1)")]
    gh.jobs[(22, 1)] = [skipped_job(6, "quick-python-tests (1)")]
    with tempfile.TemporaryDirectory(prefix="shadow-day-") as tmp:
        workdir = Path(tmp)
        cancelled_record = COMPARE.analyze_run(
            gh, SELECTOR, None, REPO, cancelled, workdir
        )
        not_run_record = COMPARE.analyze_run(gh, SELECTOR, None, REPO, not_run, workdir)
    assert cancelled_record["status"] == "cancelled"
    assert not_run_record["status"] == "not run"
    totals = COMPARE.summarize([cancelled_record, not_run_record])
    assert totals["cancelled"] == 1
    assert totals["not_run"] == 1
    assert totals["unknown"] == 0


def test_cancelled_run_with_failures_is_still_judged() -> None:
    repo, base, head = make_repo(TWO_STEP, CIV_BUMP)
    report = make_report(repo, base, head)
    verdict = SELECTOR.verdict_document(
        report, 1, [outside_record("quick-python-tests (1)")], ""
    )
    gh = FakeGh()
    download_verdicts(gh, 11, [verdict])
    gh.jobs[(11, 1)] = [failed_job(1, "quick-python-tests (1)")]
    with tempfile.TemporaryDirectory(prefix="shadow-day-") as tmp:
        record = COMPARE.analyze_run(
            gh,
            SELECTOR,
            None,
            REPO,
            make_run(head=head, conclusion="cancelled"),
            Path(tmp),
        )
    assert record["status"] == "outside"
    assert COMPARE.summarize([record])["cancelled"] == 1


def test_prs_count_branches_when_the_number_is_missing() -> None:
    totals = COMPARE.summarize(
        [
            {
                "run": 1,
                "pr": 5,
                "head_branch": "a",
                "status": "clean",
                "conclusion": "success",
            },
            {
                "run": 2,
                "pr": 0,
                "head_branch": "b",
                "status": "clean",
                "conclusion": "success",
            },
            {
                "run": 3,
                "pr": 0,
                "head_branch": "b",
                "status": "clean",
                "conclusion": "success",
            },
            {
                "run": 4,
                "pr": 0,
                "head_branch": "",
                "status": "unknown",
                "conclusion": "success",
            },
        ]
    )
    assert totals["prs"] == 3
    assert totals["runs"] == 4


def test_two_runs_of_one_branch_with_and_without_pr_number_are_one_pr() -> None:
    totals = COMPARE.summarize(
        [
            {
                "run": 11,
                "pr": 77,
                "head_branch": "feat",
                "status": "clean",
                "conclusion": "success",
            },
            {
                "run": 12,
                "pr": 0,
                "head_branch": "feat",
                "status": "clean",
                "conclusion": "success",
            },
        ]
    )
    assert totals["prs"] == 1
    assert totals["runs"] == 2


def test_missing_attempt_without_clone_is_unknown() -> None:
    repo, base, head = make_repo(TWO_STEP, CIV_BUMP)
    report = make_report(repo, base, head)
    verdict2 = SELECTOR.verdict_document(report, 2, [], "")
    gh = FakeGh()
    download_verdicts(gh, 11, [verdict2])
    gh.jobs[(11, 1)] = [failed_job(1, "quick-python-tests (1)")]
    gh.jobs[(11, 2)] = [passed_job(2, "quick-python-tests (1)")]
    with tempfile.TemporaryDirectory(prefix="shadow-day-") as tmp:
        record = COMPARE.analyze_run(
            gh, SELECTOR, None, REPO, make_run(head=head, attempts=2), Path(tmp)
        )
    assert record["status"] == "unknown"
    assert "attempt 1 has failures without a verdict" in record["reason"]


def test_missing_attempt_without_failures_stays_clean() -> None:
    repo, base, head = make_repo(TWO_STEP, CIV_BUMP)
    report = make_report(repo, base, head)
    verdict2 = SELECTOR.verdict_document(report, 2, [], "")
    gh = FakeGh()
    download_verdicts(gh, 11, [verdict2])
    gh.jobs[(11, 1)] = [passed_job(1, "quick-python-tests (1)")]
    gh.jobs[(11, 2)] = [passed_job(2, "quick-python-tests (1)")]
    with tempfile.TemporaryDirectory(prefix="shadow-day-") as tmp:
        record = COMPARE.analyze_run(
            gh, SELECTOR, None, REPO, make_run(head=head, attempts=2), Path(tmp)
        )
    assert record["status"] == "clean"
    assert record["reason"] == ""


def test_api_bytes_retries_without_the_escapes_flag() -> None:
    gh = COMPARE.Gh("gh")
    calls: list[tuple] = []

    def fake_run(*args: str, binary: bool = False) -> bytes:
        calls.append(args)
        if "--allow-escape-sequences" in args:
            raise ValueError(
                "gh api ... failed: unknown flag: --allow-escape-sequences"
            )
        return b"log-bytes"

    gh._run = fake_run  # type: ignore[method-assign]
    with tempfile.TemporaryDirectory(prefix="shadow-bytes-") as tmp:
        destination = Path(tmp) / "job-1.log"
        gh.api_bytes("/repos/r/actions/jobs/1/logs", destination)
        assert destination.read_bytes() == b"log-bytes"
    assert calls[0][1].endswith("/logs")
    assert "--allow-escape-sequences" in calls[0]
    assert "--allow-escape-sequences" not in calls[1]


def test_format_run_lists_unparsed() -> None:
    line = COMPARE.format_run(
        {
            "run": 11,
            "pr": 77,
            "attempt": 1,
            "status": "outside",
            "python": {"mode": "mapped", "selected": 1, "total": 4},
            "frontend_unit": None,
            "journeys": None,
            "visual": None,
            "failures_inside": [],
            "failures_outside": ["tests/test_other.py::test_b"],
            "failures_unparsed": ["quick-python-tests (2)"],
            "green_on_rerun": [],
            "reason": "",
        }
    )
    assert "outside: tests/test_other.py::test_b" in line
    assert "unparsed: quick-python-tests (2)" in line


def test_verdict_json_from_ci_still_parses() -> None:
    repo, base, head = make_repo(TWO_STEP, CIV_BUMP)
    report = make_report(repo, base, head)
    verdict = SELECTOR.verdict_document(report, 1, [outside_record("py")], "")
    parsed = SELECTOR.ShadowVerdict.parse(verdict.to_json())
    assert parsed == verdict
    assert parsed.report == report


def test_strict_verdict_rejects_wrong_types() -> None:
    with pytest.raises(ValueError):
        SELECTOR.ShadowVerdict.parse("{}")


def test_all_artifacts_present_and_commit_missing_keeps_verdicts(
    monkeypatch,
) -> None:
    repo, base, head = make_repo(TWO_STEP, CIV_BUMP)
    report = make_report(repo, base, head)
    verdict = SELECTOR.verdict_document(report, 1, [], "")
    gh = FakeGh()
    download_verdicts(gh, 11, [verdict])
    gh.jobs[(11, 1)] = [passed_job(1, "quick-python-tests (1)")]

    def _boom(*args, **kwargs):
        raise AssertionError("no local selection when every attempt parsed")

    monkeypatch.setattr(COMPARE, "ensure_commit", _boom)
    monkeypatch.setattr(COMPARE, "local_report", _boom)
    with tempfile.TemporaryDirectory(prefix="shadow-day-") as tmp:
        record = COMPARE.analyze_run(
            gh, SELECTOR, repo, REPO, make_run(head="0" * 40), Path(tmp)
        )
    assert record["status"] == "clean"
    assert record["reason"] == ""


def test_draft_and_cancelled_with_clone_cost_no_local_selection(
    monkeypatch,
) -> None:
    repo, _base, head = make_repo(TWO_STEP, CIV_BUMP)

    def _boom(*args, **kwargs):
        raise AssertionError("no local selection without failed tier jobs")

    monkeypatch.setattr(COMPARE, "ensure_commit", _boom)
    monkeypatch.setattr(COMPARE, "local_report", _boom)
    gh = FakeGh()
    gh.jobs[(21, 1)] = [skipped_job(5, "quick-python-tests (1)")]
    gh.jobs[(22, 1)] = [cancelled_job(6, "quick-python-tests (1)")]
    with tempfile.TemporaryDirectory(prefix="shadow-day-") as tmp:
        workdir = Path(tmp)
        draft = COMPARE.analyze_run(
            gh, SELECTOR, repo, REPO, make_run(run_id=21, head=head), workdir
        )
        cancelled = COMPARE.analyze_run(
            gh,
            SELECTOR,
            repo,
            REPO,
            make_run(run_id=22, head=head, conclusion="cancelled"),
            workdir,
        )
    assert draft["status"] == "not run"
    assert cancelled["status"] == "cancelled"
    assert draft["python"] is None and draft["journeys"] is None
    assert cancelled["python"] is None and cancelled["journeys"] is None
    totals = COMPARE.summarize([draft, cancelled])
    assert totals["not_run"] == 1
    assert totals["cancelled"] == 1
    assert totals["unknown"] == 0
    assert totals["python_time_share_runs"] == 0
    assert totals["journeys_none"] == 0
    assert totals["journeys_part"] == 0
    assert totals["journeys_all"] == 0


def test_in_progress_runs_are_counted_separately() -> None:
    gh = FakeGh()
    running = make_run(head="h")
    running["conclusion"] = None
    running["status"] = "in_progress"
    queued = make_run(run_id=12, head="h")
    queued["conclusion"] = None
    queued["status"] = "queued"
    with tempfile.TemporaryDirectory(prefix="shadow-day-") as tmp:
        workdir = Path(tmp)
        running_record = COMPARE.analyze_run(gh, SELECTOR, None, REPO, running, workdir)
        queued_record = COMPARE.analyze_run(gh, SELECTOR, None, REPO, queued, workdir)
    assert running_record["status"] == "in progress"
    assert queued_record["status"] == "in progress"
    totals = COMPARE.summarize([running_record, queued_record])
    assert totals["in_progress"] == 2
    assert totals["unknown"] == 0
    assert totals["not_run"] == 0


def test_run_list_above_api_cap_asks_for_shorter_window() -> None:
    class CappedGh:
        def api_json(self, endpoint: str) -> dict:
            return {"total_count": 1001, "workflow_runs": []}

    with pytest.raises(ValueError, match="shorten"):
        COMPARE.list_quick_runs(
            CappedGh(), REPO, "2026-12-23T05:00Z", "2026-12-24T01:00Z"
        )
