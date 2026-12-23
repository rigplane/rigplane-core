#!/usr/bin/env python3
"""Day report for the quick mapped-test shadow (MOR-5324).

Lists quick.yml pull_request runs in a time window, downloads each run's
shadow artifact (the verdict JSON the shadow-mapped-upload job published),
and reports whether any real failure lay outside the selection.

Every attempt counts: the report unions all attempts' failures, so an
attempt-1 failure stays visible when attempt 2 is green (marked "green
on rerun" when the same job succeeded later). A run with both an
outside failure and an unparsed job reports outside and counts the
unparsed part separately. A superseded run reports "cancelled", a run
that never ran a tier job reports "not run", and a run that has not
completed reports "in progress".

An attempt with no usable artifact (its branch predates this shadow)
is computed locally with --clone: the SAME select and verdict functions
from shadow_mapped_tests.py run against the clone's git objects with
base = merge-base(head, origin/main), and the failed-job logs are judged
the same way, but only when that attempt ran a tier job. When the commit
is missing or the selection fails, the verdicts that exist are kept and
the reason is recorded for the other attempts only. Without --clone, or
when no verdict can be judged for an attempt with failures, the run
counts as unknown.

Usage:
  python3 .github/scripts/shadow_mapped_compare.py \\
      --repo rigplane/rigplane-core \\
      --since 2026-12-23T05:00Z --until 2026-12-24T01:00Z \\
      [--gh PATH] [--clone PATH] [--json FILE]
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path


PAUSE_SECONDS = 0.7


class Gh:
    """Reads through the given `gh` program, pacing calls."""

    def __init__(self, program: str) -> None:
        self.program = program

    def _run(self, *args: str, binary: bool = False) -> bytes:
        time.sleep(PAUSE_SECONDS)
        completed = subprocess.run(
            [self.program, *args],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if completed.returncode != 0:
            raise ValueError(
                f"{self.program} {' '.join(args)} failed: "
                f"{completed.stderr.decode('utf-8', 'replace')[:300]}"
            )
        return completed.stdout

    def api_json(self, endpoint: str) -> object:
        return json.loads(self._run("api", endpoint).decode("utf-8"))

    def api_bytes(self, endpoint: str, destination: Path) -> None:
        # Job logs may carry terminal escapes, which GitHub CLI 2.8x refuses
        # to print unless the flag is passed; older CLIs do not know it.
        try:
            destination.write_bytes(
                self._run("api", endpoint, "--allow-escape-sequences", binary=True)
            )
        except ValueError as exc:
            if "unknown flag" not in str(exc).lower():
                raise
            destination.write_bytes(self._run("api", endpoint, binary=True))


def _load_shadow() -> object:
    path = Path(__file__).resolve().parent / "shadow_mapped_tests.py"
    spec = importlib.util.spec_from_file_location("_shadow_select", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def list_quick_runs(gh: Gh, repo: str, since: str, until: str) -> list[dict]:
    runs: list[dict] = []
    page = 1
    while True:
        data = gh.api_json(
            f"/repos/{repo}/actions/workflows/quick.yml/runs"
            f"?event=pull_request&created={since}..{until}"
            f"&per_page=100&page={page}"
        )
        assert isinstance(data, dict)
        if page == 1:
            total = data.get("total_count", 0)
            assert isinstance(total, int)
            if total > 1000:
                raise ValueError(
                    f"query matches {total} runs, above the 1000-result "
                    "API cap; shorten the --since/--until window"
                )
        batch = data.get("workflow_runs", [])
        assert isinstance(batch, list)
        runs.extend(batch)
        if len(batch) < 100:
            return runs
        page += 1


def list_artifacts(gh: Gh, repo: str, run_id: int) -> list[dict]:
    items: list[dict] = []
    page = 1
    while True:
        data = gh.api_json(
            f"/repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100&page={page}"
        )
        assert isinstance(data, dict)
        batch = data.get("artifacts", [])
        assert isinstance(batch, list)
        items.extend(batch)
        if len(batch) < 100:
            return items
        page += 1


def list_attempt_jobs(gh: Gh, repo: str, run_id: int, attempt: int) -> list[dict]:
    jobs: list[dict] = []
    page = 1
    while True:
        data = gh.api_json(
            f"/repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs"
            f"?per_page=100&page={page}"
        )
        assert isinstance(data, dict)
        batch = data.get("jobs", [])
        assert isinstance(batch, list)
        jobs.extend(batch)
        if len(batch) < 100:
            return jobs
        page += 1


def download_artifact(gh: Gh, repo: str, artifact_id: int, destination: Path) -> None:
    archive = destination / f"artifact-{artifact_id}.zip"
    gh.api_bytes(f"/repos/{repo}/actions/artifacts/{artifact_id}/zip", archive)
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(destination)
    archive.unlink()


def read_verdicts(shadow: object, directory: Path) -> list:
    """Parse every verdict JSON under the directory with the typed contract."""
    verdicts: list = []
    for path in sorted(directory.rglob("*.json")):
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            verdicts.append(shadow.ShadowVerdict.parse(source))
        except (ValueError, AttributeError):
            continue
    return verdicts


def ensure_commit(clone: Path, sha: str) -> bool:
    present = subprocess.run(
        ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
        cwd=clone,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if present.returncode == 0:
        return True
    fetched = subprocess.run(
        ["git", "fetch", "--no-tags", "origin", sha],
        cwd=clone,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return fetched.returncode == 0


def local_report(shadow: object, clone: Path, head: str) -> object:
    base = subprocess.check_output(
        ["git", "merge-base", head, "origin/main"], cwd=clone, text=True
    ).strip()
    return shadow.make_report(clone, base, head, event="pull_request")


def download_log(gh: Gh, repo: str, job_id: int, directory: Path) -> str:
    path = directory / f"job-{job_id}.log"
    gh.api_bytes(f"/repos/{repo}/actions/jobs/{job_id}/logs", path)
    return path.read_text(encoding="utf-8", errors="replace")


def attempt_jobs(
    gh: Gh, repo: str, run_id: int, attempt: int, jobs_cache: dict
) -> list | None:
    """One attempt's jobs, cached; None when the API answer is unusable."""
    if attempt not in jobs_cache:
        try:
            jobs_cache[attempt] = list_attempt_jobs(gh, repo, run_id, attempt)
        except (ValueError, KeyError, TypeError):
            jobs_cache[attempt] = None
    return jobs_cache[attempt]


def failed_tier_jobs(shadow: object, jobs: list) -> list:
    return [
        job
        for job in jobs
        if job.get("conclusion") == "failure"
        and shadow._tier_of(str(job.get("name", ""))) is not None
    ]


def ran_tier_jobs(shadow: object, jobs: list) -> bool:
    return any(
        shadow._tier_of(str(job.get("name", ""))) is not None
        and job.get("conclusion") in ("success", "failure")
        for job in jobs
    )


def judge_attempt(
    gh: Gh,
    shadow: object,
    repo: str,
    run_id: int,
    report: object,
    attempt: int,
    rundir: Path,
    jobs_cache: dict,
) -> object:
    """Judge one attempt locally; the verdict keeps judge()'s own error."""
    jobs = attempt_jobs(gh, repo, run_id, attempt, jobs_cache)
    if jobs is None:
        return shadow.verdict_document(
            report, attempt, [], f"could not list the jobs of attempt {attempt}"
        )
    if not failed_tier_jobs(shadow, jobs):
        return shadow.verdict_document(report, attempt, [], "")

    def fetch_log(job_id: int) -> str:
        return download_log(gh, repo, job_id, rundir)

    records, error = shadow.judge(report, jobs, fetch_log)
    return shadow.verdict_document(report, attempt, records, error)


def analyze_run(
    gh: Gh,
    shadow: object,
    clone: Path | None,
    repo: str,
    run: dict,
    workdir: Path,
) -> dict:
    run_id = int(run["id"])
    head = str(run.get("head_sha", ""))
    head_branch = str(run.get("head_branch", ""))
    prs = run.get("pull_requests") or []
    pr = int(prs[0]["number"]) if prs else 0
    last_attempt = int(run.get("run_attempt", 1))
    conclusion = run.get("conclusion")
    record: dict = {
        "run": run_id,
        "pr": pr,
        "head": head,
        "head_branch": head_branch,
        "attempt": last_attempt,
        "conclusion": conclusion,
        "status": "unknown",
        "reason": "",
        "python": None,
        "frontend_unit": None,
        "journeys": None,
        "visual": None,
        "python_time_share": None,
        "failures_inside": [],
        "failures_outside": [],
        "failures_unparsed": [],
        "green_on_rerun": [],
    }
    if conclusion is None or run.get("status", "completed") != "completed":
        record["status"] = "in progress"
        record["reason"] = "run has not completed yet"
        return record
    rundir = workdir / str(run_id)
    rundir.mkdir(exist_ok=True)
    verdicts: dict = {}
    try:
        for artifact in list_artifacts(gh, repo, run_id):
            name = str(artifact.get("name", ""))
            if name == "shadow-mapped-tests" or name.startswith(
                "shadow-mapped-tests-attempt-"
            ):
                dest = rundir / f"artifact-{artifact['id']}"
                dest.mkdir(exist_ok=True)
                download_artifact(gh, repo, int(artifact["id"]), dest)
        verdicts = {v.attempt: v for v in read_verdicts(shadow, rundir)}
    except (ValueError, KeyError, TypeError, OSError, zipfile.BadZipFile) as exc:
        record["reason"] = f"artifact download failed: {exc}"
        return record

    if verdicts and pr == 0:
        # The API answer carries no pull_requests: take the PR number from
        # the newest verdict that has one.
        for attempt_no in sorted(verdicts, reverse=True):
            if verdicts[attempt_no].report.pr:
                pr = verdicts[attempt_no].report.pr
                record["pr"] = pr
                break
    # Classify the run from its jobs once, before choosing artifact or
    # local compute: a run with no failed tier job is cancelled or never
    # ran, costs no local selection, and never reaches the verdicts below.
    jobs_cache: dict = {}
    failed = False
    ran = False
    for attempt_no in range(1, last_attempt + 1):
        jobs = attempt_jobs(gh, repo, run_id, attempt_no, jobs_cache)
        if jobs is None:
            record["reason"] = f"could not list the jobs of attempt {attempt_no}"
            return record
        failed = failed or bool(failed_tier_jobs(shadow, jobs))
        ran = ran or ran_tier_jobs(shadow, jobs)
    if not failed and conclusion == "cancelled":
        record["status"] = "cancelled"
        record["reason"] = "run superseded before any tier failed"
        return record
    if not failed and not ran:
        record["status"] = "not run"
        record["reason"] = "no tier job ran (draft or docs-only head)"
        return record
    # Judge every attempt with failures and no artifact locally: an
    # attempt-1 failure stays visible when attempt 2 is green.
    missing = [n for n in range(1, last_attempt + 1) if n not in verdicts]
    if (
        clone is not None
        and head
        and any(ran_tier_jobs(shadow, jobs_cache[n]) for n in missing)
    ):
        try:
            if not ensure_commit(clone, head):
                raise ValueError("commit missing from the clone")
            report = local_report(shadow, clone, head)
        except (ValueError, subprocess.CalledProcessError) as exc:
            # Keep the verdicts that exist; the reason below covers only
            # the attempts without one.
            record["reason"] = f"local selection failed: {exc}"
        else:
            for attempt_no in missing:
                verdicts[attempt_no] = judge_attempt(
                    gh, shadow, repo, run_id, report, attempt_no, rundir, jobs_cache
                )
    return finish_record(
        gh, shadow, repo, run_id, record, verdicts, last_attempt, jobs_cache
    )


def job_green_on_rerun(
    gh: Gh,
    repo: str,
    run_id: int,
    job_name: str,
    failed_attempt: int,
    last_attempt: int,
    jobs_cache: dict,
) -> bool:
    """Whether the job succeeded on an attempt after the failing one."""
    for attempt in range(failed_attempt + 1, last_attempt + 1):
        jobs = attempt_jobs(gh, repo, run_id, attempt, jobs_cache)
        if not jobs:
            continue
        if any(
            str(job.get("name", "")) == job_name and job.get("conclusion") == "success"
            for job in jobs
        ):
            return True
    return False


def finish_record(
    gh: Gh,
    shadow: object,
    repo: str,
    run_id: int,
    record: dict,
    verdicts: dict,
    last_attempt: int,
    jobs_cache: dict,
) -> dict:
    """Union every attempt's failures: outside wins, unparsed never hides it.

    A failure of attempt 1 stays listed when attempt 2 is green, marked
    "green on rerun" when the same job succeeded in a later attempt.
    """
    if verdicts:
        latest = verdicts[max(verdicts)]
        for tier in ("python", "frontend_unit", "journeys", "visual"):
            tier_data = getattr(latest.report, tier)
            record[tier] = {
                "mode": tier_data.mode,
                "selected": len(tier_data.selected),
                "total": tier_data.total,
            }
        record["python_time_share"] = latest.report.python_time_share
    union: dict = {}
    for attempt_no in sorted(verdicts):
        for failure in verdicts[attempt_no].failures:
            key = (failure.job, failure.kind, tuple(failure.tests))
            if key not in union:
                union[key] = attempt_no
    unknown_markers: list[str] = []
    for attempt_no in range(1, last_attempt + 1):
        if attempt_no in verdicts:
            continue
        jobs = attempt_jobs(gh, repo, run_id, attempt_no, jobs_cache)
        if jobs is None:
            unknown_markers.append(f"attempt {attempt_no} jobs are unreadable")
        elif failed_tier_jobs(shadow, jobs):
            # No verdict and no local compute for an attempt with failures:
            # that attempt is unknown, not clean.
            unknown_markers.append(
                f"attempt {attempt_no} has failures without a verdict"
            )
    reasons = [v.reason for v in verdicts.values() if v.reason]
    reasons.extend(unknown_markers)
    if record.get("reason"):
        # A local-selection failure when other attempts already have
        # verdicts: it explains only the attempts without one.
        reasons.append(str(record["reason"]))
    for key in sorted(union):
        job, kind, tests = key
        label = ", ".join(tests) if tests else job
        rerun = job_green_on_rerun(
            gh, repo, run_id, job, union[key], last_attempt, jobs_cache
        )
        if kind == "outside":
            record["failures_outside"].append(label)
            if rerun:
                record["green_on_rerun"].append(label)
        elif kind == "inside":
            record["failures_inside"].append(label)
        else:
            record["failures_unparsed"].append(label)
    for name in ("failures_outside", "failures_inside", "failures_unparsed"):
        record[name] = sorted(set(record[name]))
    record["green_on_rerun"] = sorted(set(record["green_on_rerun"]))
    if record["failures_outside"]:
        record["status"] = "outside"
    elif record["failures_unparsed"] or reasons:
        record["status"] = "unknown"
        record["reason"] = "; ".join(reasons) or (
            "unparsed failures: " + ", ".join(record["failures_unparsed"])
        )
    elif record["failures_inside"]:
        record["status"] = "inside"
    elif record.get("conclusion") == "cancelled":
        record["status"] = "cancelled"
        record["reason"] = record["reason"] or "run superseded after its tiers ran"
    else:
        record["status"] = "clean"
    return record


def _quantile(sorted_values: list[float], ratio: float) -> float | None:
    if not sorted_values:
        return None
    index = min(len(sorted_values) - 1, int(ratio * len(sorted_values)))
    return sorted_values[index]


def pr_key(record: dict):
    """One PR's identity: its head branch, else its number, else its run."""
    if record.get("head_branch"):
        return ("branch", record.get("head_branch"))
    if record.get("pr"):
        return ("pr", record.get("pr"))
    return ("run", record.get("run"))


def summarize(records: list[dict]) -> dict:
    shares = sorted(
        r.get("python_time_share")
        for r in records
        if isinstance(r.get("python_time_share"), (int, float))
    )
    journeys = {"none": 0, "part": 0, "all": 0}
    for record in records:
        entry = record.get("journeys")
        if not isinstance(entry, dict):
            continue
        mode = entry.get("mode")
        if mode == "all":
            journeys["all"] += 1
        elif mode == "mapped":
            journeys["part"] += bool(entry.get("selected"))
            journeys["none"] += not entry.get("selected")
        elif mode == "none":
            journeys["none"] += 1
    return {
        # One PR can surface as several runs, some with a PR number and
        # some without (always without once merged): count distinct head
        # branches, falling back to the PR number, then the run id.
        "prs": len({pr_key(r) for r in records}),
        "runs": len(records),
        "unknown": sum(1 for r in records if r.get("status") == "unknown"),
        "in_progress": sum(1 for r in records if r.get("status") == "in progress"),
        "cancelled": sum(1 for r in records if r.get("conclusion") == "cancelled"),
        "not_run": sum(1 for r in records if r.get("status") == "not run"),
        "unparsed": sum(len(r.get("failures_unparsed", [])) for r in records),
        "runs_with_failures": sum(
            1 for r in records if r.get("failures_inside") or r.get("failures_outside")
        ),
        "failures_inside": sum(len(r.get("failures_inside", [])) for r in records),
        "failures_outside": sum(len(r.get("failures_outside", [])) for r in records),
        "green_on_rerun": sum(len(r.get("green_on_rerun", [])) for r in records),
        "python_time_share_median": _quantile(shares, 0.5),
        "python_time_share_p90": _quantile(shares, 0.9),
        "python_time_share_runs": len(shares),
        "journeys_none": journeys["none"],
        "journeys_part": journeys["part"],
        "journeys_all": journeys["all"],
    }


def format_run(record: dict) -> str:
    def tier(name: str) -> str:
        entry = record.get(name)
        if not isinstance(entry, dict):
            return "?"
        mode = entry.get("mode")
        if mode == "all":
            return "all"
        if mode == "mapped":
            return f"{entry.get('selected')}/{entry.get('total')}"
        return str(mode)

    parts = [
        f"{record['run']}",
        f"pr#{record['pr']}" if record.get("pr") else "pr?",
        f"attempt {record.get('attempt')}",
        str(record.get("status")),
        f"python {tier('python')}",
        f"fe {tier('frontend_unit')}",
        f"journeys {tier('journeys')}",
        f"visual {tier('visual')}",
    ]
    if record.get("failures_outside"):
        parts.append(f"outside: {', '.join(sorted(set(record['failures_outside'])))}")
    elif record.get("failures_inside"):
        parts.append("outside: none")
    if record.get("failures_unparsed"):
        parts.append(f"unparsed: {', '.join(sorted(set(record['failures_unparsed'])))}")
    if record.get("green_on_rerun"):
        parts.append(
            f"green on rerun: {', '.join(sorted(set(record['green_on_rerun'])))}"
        )
    if record.get("reason"):
        parts.append(f"({record['reason']})")
    return " | ".join(parts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--since", required=True)
    parser.add_argument("--until", required=True)
    parser.add_argument("--gh", default="gh")
    parser.add_argument("--clone", type=Path, default=None)
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args(argv)

    gh = Gh(args.gh)
    try:
        runs = list_quick_runs(gh, args.repo, args.since, args.until)
    except (ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))

    try:
        shadow = _load_shadow()
    except (OSError, ImportError, AssertionError) as exc:
        parser.error(f"cannot load the selection rule: {exc}")

    records = []
    with tempfile.TemporaryDirectory(prefix="shadow-compare-") as tmp:
        workdir = Path(tmp)
        for run in sorted(runs, key=lambda r: r.get("created_at", "")):
            try:
                record = analyze_run(gh, shadow, args.clone, args.repo, run, workdir)
            except (ValueError, KeyError, TypeError) as exc:
                record = {
                    "run": run.get("id"),
                    "pr": 0,
                    "head_branch": run.get("head_branch", ""),
                    "attempt": run.get("run_attempt", 1),
                    "conclusion": run.get("conclusion"),
                    "status": "unknown",
                    "reason": str(exc),
                    "failures_inside": [],
                    "failures_outside": [],
                    "failures_unparsed": [],
                    "green_on_rerun": [],
                }
            records.append(record)
            print(format_run(record), flush=True)

    totals = summarize(records)
    print(
        f"PRs: {totals['prs']}, runs: {totals['runs']}, "
        f"unknown: {totals['unknown']}, cancelled: {totals['cancelled']}, "
        f"not run: {totals['not_run']}, in progress: {totals['in_progress']}"
    )
    print(
        f"Runs with failures: {totals['runs_with_failures']}, "
        f"failures inside: {totals['failures_inside']}, "
        f"outside: {totals['failures_outside']}, "
        f"unparsed: {totals['unparsed']} "
        f"({totals['green_on_rerun']} green on rerun)"
    )
    median = totals["python_time_share_median"]
    p90 = totals["python_time_share_p90"]
    print(
        f"python_time_share median: {median}, p90: {p90} "
        f"({totals['python_time_share_runs']}/{totals['runs']} runs)"
    )
    print(
        f"journeys none/part/all: {totals['journeys_none']}/"
        f"{totals['journeys_part']}/{totals['journeys_all']}"
    )
    if args.json is not None:
        args.json.write_text(
            json.dumps({"runs": records, "totals": totals}, indent=2, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
