"""IQ source and IQ scope-sink protocols for the SDR panadapter (MOR-3151).

:class:`IqSource` is the backend-neutral contract a SoapySDR adapter (and
the test fake) implements; :class:`IqScopeSink` is the surface the
controller drives and the future ``IqFftScope`` implements.
"""

from __future__ import annotations

from typing import Callable, Protocol, runtime_checkable

from rigplane.scope import ScopeFrame
from rigplane.scope.stats import SourceStats

from .types import IqBlock, IqFailureReason, IqRetune, IqSourceFacts, IqSourceSpec

__all__ = ["IqSource", "IqScopeSink"]


@runtime_checkable
class IqSource(Protocol):
    """A streamable complex-IQ receiver.

    Lifecycle: ``open()`` → configure/setters → blocks stream to the
    single ``on_block`` callback → ``close()``. The callback runs on the
    source's own reader thread; consumers must not block it. Sources that
    observe tuning changes from another program also implement
    :class:`IqRetuneSource`.
    """

    def open(self) -> None:
        """Open the device and prepare streaming; idempotent."""
        ...

    def close(self) -> None:
        """Stop streaming and release the device; idempotent."""
        ...

    @property
    def is_open(self) -> bool:
        """Whether the source is open."""
        ...

    @property
    def facts(self) -> IqSourceFacts:
        """Tuning ownership and usable-window facts for this source."""
        ...

    def set_center_freq(self, hz: int) -> None:
        """Set the source window centre.

        For a slaved source, record the physical centre computed by the
        controller from radio state. Centre ``0`` means the frequency is
        unknown: drop samples and send no radio tune command until a real
        centre is recorded.
        """
        ...

    @property
    def center_freq_hz(self) -> int:
        """Current hardware center frequency in Hz."""
        ...

    def set_sample_rate(self, hz: int) -> None:
        """Set the complex sample rate in Hz."""
        ...

    @property
    def sample_rate_hz(self) -> int:
        """Current complex sample rate in Hz."""
        ...

    def set_gain(self, db: float | None) -> None:
        """Set hardware gain in dB; ``None`` enables device AGC."""
        ...

    def frequency_range_hz(self) -> tuple[int, int]:
        """Return the ``(low, high)`` tunable range in Hz."""
        ...

    def on_block(self, callback: Callable[[IqBlock], None] | None) -> None:
        """Set (or clear with ``None``) the single block callback.

        The callback is invoked on the source's reader thread; it must
        not block.
        """
        ...


@runtime_checkable
class IqResolvedSource(Protocol):
    """Optional acquisition readback, implemented by Soapy, UDP and the fake."""

    @property
    def resolved_spec(self) -> IqSourceSpec | None:
        """Exact selector pinned by acquisition, or None when not established."""
        ...


@runtime_checkable
class IqRetuneSource(Protocol):
    """Optional source events. The source updates its centre and block metadata.

    Report external changes independently of blocks, including mode-only
    changes. Local setter acknowledgements are not external events.
    """

    def on_retune(self, callback: Callable[[IqRetune], None] | None) -> None: ...


@runtime_checkable
class IqStartGuard(Protocol):
    """Optional interlock for providers whose acquisition can tune a radio."""

    def set_start_allowed_until(self, deadline_s: float | None) -> None: ...


@runtime_checkable
class IqStartupTiming(Protocol):
    """Optional reader activation and measured startup timing."""

    @property
    def stream_activated_at(self) -> float | None: ...

    @property
    def startup_high_water_s(self) -> float: ...


@runtime_checkable
class IqSourceStats(Protocol):
    """Optional reader-owned pipeline measurements."""

    def source_stats(self) -> SourceStats: ...


@runtime_checkable
class IqFailureSource(Protocol):
    """Optional reason for an asynchronous provider failure, cleared on recovery."""

    @property
    def failure_reason(self) -> IqFailureReason | None: ...

    @property
    def failure_detail(self) -> str | None: ...


@runtime_checkable
class IqScopeSink(Protocol):
    """Scope surface an IQ source drives; implemented by ``IqFftScope``.

    ``feed`` is called from the source's reader thread and must stay
    cheap — enqueue only; FFT and frame work happen on the sink's own
    thread. Frame consumers register through ``on_frame``.
    """

    def feed(self, block: IqBlock) -> None:
        """Accept one IQ block from the source's reader thread."""
        ...

    def set_view_center(self, hz: int) -> None:
        """Move the display center inside the current IQ window.

        Display-only: no hardware retune happens.
        """
        ...

    def set_span(self, hz: int | None) -> None:
        """Set the displayed span; ``None`` = full sample rate."""
        ...

    def set_tx_active(self, active: bool) -> None:
        """Flag transmit state; frames produced while active are
        marked/frozen."""
        ...

    def on_frame(self, callback: Callable[[ScopeFrame], None] | None) -> None:
        """Set (or clear with ``None``) the single frame callback."""
        ...
