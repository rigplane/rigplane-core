"""Diagnostic contributor protocol and bundle context."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypedDict, runtime_checkable

from rigplane.scope.stats import ScopePipelineStats


class TxInputFacts(TypedDict):
    """What the browser opened as its TX input (MOR-5829).

    The browser reports it once per TX capture start in the
    ``audio_tx_input`` uplink; the producer is
    ``rigplane.web.handlers.audio.parse_tx_input_facts`` and these are the
    wire names. ``None`` in a field means the browser did not report it.
    """

    label: str
    device_id: str | None
    sample_rate: int | None
    channels: int | None
    context_state: str | None


@runtime_checkable
class DiagnosticContributor(Protocol):
    """A pluggable source of diagnostic data.

    Discovered by the bundle generator via setuptools entry points
    (``rigplane.diagnostics`` group) or runtime ``register()``.

    Implementations should be cheap to instantiate (no heavy work in
    ``__init__``) and idempotent on ``contribute()``.
    """

    name: str

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        """Write diagnostic data files into ``output_dir``.

        May raise on recoverable failure; the bundler logs to
        ``manifest.warnings`` and continues with other contributors.
        """


@dataclass(frozen=True)
class BundleContext:
    """Read-only context handed to every contributor.

    ``radio`` is typed as ``Any | None`` to avoid a circular import
    between ``rigplane.diagnostics`` and ``rigplane.runtime`` /
    ``rigplane.radio_protocol``. Contributors that need radio-specific
    behaviour do ``isinstance(ctx.radio, AudioCapable)`` themselves.
    """

    radio: Any | None
    config_dir: Path
    log_dir: Path
    user_description: str | None
    issue_ref: str | None
    contact_email: str | None
    contact_callsign: str | None
    submission_id: str
    generated_at_unix: int
    scope_pipeline: ScopePipelineStats | None = None
    # The browser input of the last transmission that ended with no frame
    # (MOR-5829), retained by the web server's audio broadcaster. None for
    # the CLI and any embedder without a browser TX client.
    browser_tx_input: TxInputFacts | None = None
