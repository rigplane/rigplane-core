"""Bench only: run Core with the old report code, or the new one with given pacing."""
from pathlib import Path


def apply(how: str) -> None:
    import rigplane.diagnostics.bundle as bundle
    import rigplane.diagnostics.contributors.logs as logs
    import rigplane.diagnostics.redaction as redaction

    if how == "new":
        return
    if how != "old":
        lines, work, pause = how.split(":")
        redaction._SCRUB_LINES_PER_PIECE = int(lines)
        redaction.SCRUB_WORK_BUDGET_S = float(work)
        redaction.SCRUB_YIELD_PAUSE_S = float(pause)
        return
    here = Path(__file__).parent
    for module, name in ((redaction, "redaction"), (bundle, "bundle")):
        exec(compile((here / f"{name}.txt").read_text(), name, "exec"), module.__dict__)
    kept = logs.LogsContributor
    exec(compile((here / "logs.txt").read_text(), "logs", "exec"), logs.__dict__)
    kept.contribute = logs.LogsContributor.contribute
    import rigplane.diagnostics as package

    package.build_bundle = bundle.build_bundle
