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


class TxStreamFacts(TypedDict):
    """How the last transmission went on the station (MOR-5849).

    The producer is ``rigplane.web.handlers.audio`` (the audio channel's
    TX-end accounting) and these are the support-report names. The first
    four count the browser's frames as they reached the handler;
    ``seq_gaps`` is the number of frames missing from the 16-bit sequence
    the browser stamps on each frame, and ``seq_reordered_or_duplicate``
    the frames that arrived behind the highest sequence seen (a late frame
    or a repeat). The last two are the underruns of the station's TX
    output ring during the transmission; ``None`` when the radio's TX path
    reports none (no output ring, or TX was never measurable).
    """

    frames_received: int
    frames_pushed: int
    seq_gaps: int
    seq_reordered_or_duplicate: int
    output_underruns: int | None
    output_underrun_audio_ms: float | None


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
    # How the last transmission went (MOR-5849): client sequence gaps and
    # the station's TX output underruns, retained by the same broadcaster.
    # None when no browser transmission ended in this process.
    last_tx_stream: TxStreamFacts | None = None
