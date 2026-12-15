"""Scope pipeline measurements supplied by the running acquisition."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rigplane.diagnostics.contributor import BundleContext


class ScopePipelineContributor:
    name = "scope_pipeline"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        if ctx.scope_pipeline is not None:
            text = json.dumps(asdict(ctx.scope_pipeline), indent=2, sort_keys=True)
            (output_dir / "stats.json").write_text(text + "\n", encoding="utf-8")
