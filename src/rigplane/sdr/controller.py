"""SdrScopeController: keep the IQ panorama on the radio VFO (MOR-3156).

Pure decision logic between the :class:`~rigplane.sdr.protocol.IqSource`
and :class:`~rigplane.sdr.protocol.IqScopeSink` contracts: no threads,
no I/O, no DSP. The server feeds radio state through
:meth:`SdrScopeController.on_radio_state` and calls
:meth:`SdrScopeController.tick` when an action is due; time comes from the
injectable ``clock``.
"""

from __future__ import annotations

import math
import time
from typing import Callable

from .protocol import IqScopeSink, IqSource, IqStartGuard
from .types import IqDisplaySettings, IqRetune

__all__ = [
    "DEFAULT_SPAN_DIVISOR",
    "RETUNE_DEBOUNCE_S",
    "SdrScopeController",
    "TX_HOLD_S",
]

RETUNE_DEBOUNCE_S = 0.150
"""Minimum spacing in seconds between two hardware retunes."""

TX_HOLD_S = 0.300
"""Default TX release hold in seconds."""

DEFAULT_SPAN_DIVISOR = 4
"""``sample_rate_hz`` divisor used as display span when ``span_hz`` is
``None`` (a quarter of the sample rate; 600 kHz at the 2.4 MS/s
RTL-SDR default). A span this narrow leaves the guard-band rule room
for view shifts around the +1/4 retune placement."""


class SdrScopeController:
    """Follow the radio VFO with view shifts, debounced retunes and a
    TX freeze (MOR-3156).

    Independent-source frequency decisions run in SDR RF space: radio VFO
    + ``config.freq_offset_hz`` (the frequency the SDR must see; view
    geometry exposed to the scope source uses this space too). Slaved
    sources use the observed VFO for acquisition. ``ppm``
    and ``invert_spectrum`` belong to the source/sink wiring — this
    controller does no DSP.

    Decision rules, evaluated on every :meth:`on_radio_state` and
    :meth:`tick`:

    * The source range is checked first: when the acquisition frequency lies
      outside ``source.frequency_range_hz()`` no retune
      happens, and :attr:`frequency_in_range` reports ``False``.
      A slaved source also records centre ``0`` (frequency unknown).
    * Independent sources use view shift vs retune: when the display
      window (effective span around the VFO) fits inside the current IQ
      window minus a 10 % guard band at each edge, the centre stays
      put. Otherwise the source is
      retuned so the VFO sits at +1/4 of the IQ bandwidth from center
      (keeping the LO DC spike away from the VFO), clamped to the source
      range.
    * Slaved sources record ``radio VFO + facts.center_offset_hz`` at
      once whenever that centre changes, without debounce or placement
      logic.
    * Independent-source hardware retunes are at least
      ``RETUNE_DEBOUNCE_S`` apart. A suppressed retune stays pending
      and is re-evaluated on the next :meth:`on_radio_state` or
      :meth:`tick`; a later state whose window fits supersedes it with
      an unchanged capture centre.
    * TX freeze: a ``tx_active`` rising edge calls
      ``sink.set_tx_active(True)`` immediately; a falling edge
      releases only after ``tx_hold_s`` (the RF-sense switch has
      re-connected the SDR by then), applied from :meth:`tick` or the
      next :meth:`on_radio_state`.

    For independent sources, ``freq_hz=None`` leaves the last known
    frequency tuning untouched. For slaved sources it forgets that
    frequency and records centre ``0``.

    Args:
        source: IQ source to (re)tune; never opened or closed here.
        sink: Scope sink driven with TX decisions.
        config: Display settings. ``span_hz=None`` selects a quarter of
            the sample rate for independent sources. For slaved sources
            it selects the usable bandwidth (falling back to, and clamped
            to, the sample rate) minus twice the distance between the
            capture centre and the display centre.
            Follow demand can override the default fit span.
        clock: Monotonic time source, injectable for determinism.
        tx_hold_s: Seconds to keep the sink TX-frozen after the radio
            leaves TX.
    """

    def __init__(
        self,
        source: IqSource,
        sink: IqScopeSink,
        config: IqDisplaySettings,
        clock: Callable[[], float] = time.monotonic,
        *,
        tx_hold_s: float = TX_HOLD_S,
    ) -> None:
        self._source = source
        self._sink = sink
        self._config = config
        self._clock = clock
        self._tx_hold_s = float(tx_hold_s)
        self._facts = source.facts

        self._span_hz: int
        if self._facts.tuning == "slaved":
            usable_hz = min(
                self._facts.usable_bandwidth_hz or source.sample_rate_hz,
                source.sample_rate_hz,
            )
            display_displacement_hz = (
                self._facts.center_offset_hz - config.freq_offset_hz
            )
            symmetric_span_hz = usable_hz - 2 * abs(display_displacement_hz)
            if config.span_hz is None:
                if symmetric_span_hz <= 0:
                    raise ValueError(
                        "center_offset_hz leaves no positive span inside "
                        "usable_bandwidth_hz for a slaved source"
                    )
                self._span_hz = symmetric_span_hz
            elif config.span_hz > symmetric_span_hz:
                raise ValueError(
                    "span_hz does not fit symmetrically inside the slaved "
                    "source's usable window"
                )
            else:
                self._span_hz = config.span_hz
        elif config.span_hz is not None:
            self._span_hz = config.span_hz
        else:
            self._span_hz = source.sample_rate_hz // DEFAULT_SPAN_DIVISOR

        self._fit_span_hz: float | None = None
        self._freq_hz: int | None = None
        self._last_retune_s = -math.inf
        self._retune_pending = False
        self._frequency_in_range = True

        self._tx_observed = False
        self._tx_sink_active = False
        self._tx_release_at: float | None = None
        self._rx_until_s: float | None = None
        self._external_retune: IqRetune | None = None

    @property
    def span_hz(self) -> float:
        """Span used to decide whether an independent capture still fits."""
        if self._fit_span_hz is None:
            return self._span_hz
        rate = self._source.sample_rate_hz
        # Read the provider's current facts: measured usable bandwidth is
        # published after this controller is constructed (the reader
        # measures it while opening the stream).
        usable = min(self._source.facts.usable_bandwidth_hz or rate, rate)
        return min(self._fit_span_hz, usable / 2)

    def set_fit_span(self, hz: float | None) -> None:
        """Use the widest follow demand, or restore the default without demand."""
        if hz is not None and (
            isinstance(hz, bool)
            or not isinstance(hz, (int, float))
            or not math.isfinite(hz)
            or hz <= 0
        ):
            raise ValueError("fit span must be finite and positive")
        if hz != self._fit_span_hz:
            self._fit_span_hz = hz
            self._apply_frequency(self._clock())

    @property
    def retune_pending(self) -> bool:
        """Whether a needed retune is waiting out the debounce window."""
        return self._retune_pending

    @property
    def target_frequency_hz(self) -> int | None:
        """Latest desired RF frequency, including the configured IF offset."""
        external = self._external_retune
        if external is not None:
            return external.center_freq_hz
        frequency = self._freq_hz
        return None if frequency is None else frequency + self._config.freq_offset_hz

    @property
    def tx_frozen(self) -> bool:
        """Whether the sink is frozen, including the post-TX hold."""
        return self._tx_sink_active

    @property
    def next_action_delay(self) -> float | None:
        """Seconds until a pending retune or TX release, or no pending action."""
        deadlines = []
        if self._retune_pending:
            deadlines.append(self._last_retune_s + RETUNE_DEBOUNCE_S)
        if self._tx_release_at is not None:
            deadlines.append(self._tx_release_at)
        return max(0.0, min(deadlines) - self._clock()) if deadlines else None

    @property
    def frequency_in_range(self) -> bool:
        """Whether the latest evaluated RF frequency is inside the
        source range; ``True`` before any frequency arrives.

        The sink protocol has no out-of-range flag, so the server
        wiring reads this property to mark frames.
        """
        return self._frequency_in_range

    @property
    def external_retune(self) -> IqRetune | None:
        return self._external_retune

    def on_external_retune(self, event: IqRetune) -> None:
        self._external_retune = event
        self._retune_pending = False
        self._frequency_in_range = True

    def on_radio_state(
        self, freq_hz: int | None, tx_active: bool, rx_until_s: float | None = None
    ) -> None:
        """Feed one radio state snapshot (VFO frequency, TX state).

        A rising TX edge freezes the sink immediately; a falling edge
        schedules the release. The frequency decision (and any retune
        whose debounce has elapsed) is applied within this call.
        ``freq_hz=None`` keeps the last known frequency for independent
        sources and records centre ``0`` for slaved sources.
        """
        now = self._clock()
        if isinstance(self._source, IqStartGuard):
            self._source.set_start_allowed_until(None)
        self._rx_until_s = rx_until_s
        rx_confirmed = not isinstance(self._source, IqStartGuard) or (
            rx_until_s is not None and now < rx_until_s
        )

        if tx_active:
            self._tx_release_at = None
            if not self._tx_sink_active:
                self._sink.set_tx_active(True)
                self._tx_sink_active = True
        elif self._tx_observed and rx_confirmed:
            self._tx_release_at = now + self._tx_hold_s
        if tx_active or rx_confirmed:
            self._tx_observed = tx_active

        self._release_tx_if_due(now)

        if freq_hz is not None:
            if freq_hz != self._freq_hz:
                self._external_retune = None
            self._freq_hz = int(freq_hz)
        elif self._facts.tuning == "slaved" and self._external_retune is None:
            self._freq_hz = None
            if self._source.center_freq_hz != 0:
                self._source.set_center_freq(0)
        self._apply_frequency(now)
        self._update_start_guard()

    def tick(self) -> None:
        """Apply due deferred actions at the current clock time.

        The owner calls this when an action is due: it executes a retune still
        pending from the debounce window and releases the TX freeze
        once the hold has elapsed.
        """
        now = self._clock()
        self._release_tx_if_due(now)
        self._apply_frequency(now)
        self._update_start_guard()

    def _update_start_guard(self) -> None:
        if isinstance(self._source, IqStartGuard):
            self._source.set_start_allowed_until(
                None if self._tx_sink_active else self._rx_until_s
            )

    def _release_tx_if_due(self, now: float) -> None:
        release_at = self._tx_release_at
        if release_at is None or now < release_at:
            return
        self._tx_release_at = None
        if self._tx_sink_active and not self._tx_observed:
            self._sink.set_tx_active(False)
            self._tx_sink_active = False

    def _apply_frequency(self, now: float) -> None:
        if self._freq_hz is None or self._external_retune is not None:
            return
        rf_hz = self._freq_hz + self._config.freq_offset_hz

        source = self._source
        low_hz, high_hz = source.frequency_range_hz()
        tuning_hz = self._freq_hz if self._facts.tuning == "slaved" else rf_hz
        if not low_hz <= tuning_hz <= high_hz:
            self._retune_pending = False
            self._frequency_in_range = False
            if self._facts.tuning == "slaved" and source.center_freq_hz != 0:
                source.set_center_freq(0)
            return
        self._frequency_in_range = True

        if self._facts.tuning == "slaved":
            center_hz = self._freq_hz + self._facts.center_offset_hz
            if center_hz != source.center_freq_hz:
                source.set_center_freq(center_hz)
            self._retune_pending = False
            return

        sample_rate_hz = source.sample_rate_hz
        center_hz = source.center_freq_hz
        half_span_hz = self.span_hz // 2
        guard_hz = sample_rate_hz // 10
        window_low_hz = center_hz - sample_rate_hz // 2 + guard_hz
        window_high_hz = center_hz + sample_rate_hz // 2 - guard_hz
        if (
            rf_hz - half_span_hz >= window_low_hz
            and rf_hz + half_span_hz <= window_high_hz
        ):
            self._retune_pending = False
            return

        target_hz = max(low_hz, min(high_hz, rf_hz - sample_rate_hz // 4))
        if target_hz != center_hz:
            if now < self._last_retune_s + RETUNE_DEBOUNCE_S:
                self._retune_pending = True
                return
            source.set_center_freq(target_hz)
            self._last_retune_s = now
        self._retune_pending = False
