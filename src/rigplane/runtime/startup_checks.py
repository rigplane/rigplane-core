from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from rigplane.startup_abort import StartupAbortReason, startup_abort_reason_token

if TYPE_CHECKING:
    from rigplane.radio_protocol import Radio

__all__ = ["assert_radio_startup_ready", "wait_for_radio_startup_ready"]


def _radio_ready(radio: "Radio | None") -> bool:
    if radio is None:
        return False
    ready: Any = getattr(radio, "radio_ready", None)
    if isinstance(ready, bool):
        return ready
    connected: Any = getattr(radio, "connected", False)
    return connected if isinstance(connected, bool) else False


def _radio_details(radio: "Radio | None") -> tuple[bool, bool, bool | None]:
    if radio is None:
        return False, False, None
    raw_connected: Any = getattr(radio, "connected", False)
    connected = raw_connected if isinstance(raw_connected, bool) else False
    ready = _radio_ready(radio)
    raw_control: Any = getattr(radio, "control_connected", None)
    control_connected = raw_control if isinstance(raw_control, bool) else None
    return connected, ready, control_connected


def _format_error(
    component: str,
    *,
    connected: bool,
    ready: bool,
    control_connected: bool | None,
    timeout: float | None = None,
    reason: StartupAbortReason,
    radio: "Radio | None" = None,
) -> str:
    details = [f"connected={connected}", f"radio_ready={ready}"]
    if control_connected is not None:
        details.append(f"control_connected={control_connected}")
    missing = object()
    last_civ = getattr(radio, "_last_civ_data_received", missing)
    if last_civ is not missing:
        age = (
            f"{time.monotonic() - last_civ:.3f}s"
            if isinstance(last_civ, (int, float)) and not isinstance(last_civ, bool)
            else "unknown"
        )
        details.append(f"civ_data_age={age}")
    recovering = getattr(radio, "_civ_recovering", None)
    if isinstance(recovering, bool):
        details.append(f"civ_recovering={recovering}")
    token = startup_abort_reason_token(reason)
    if timeout is None:
        return (
            f"{component} aborted: radio is not ready "
            f"({', '.join(details)}){token}. Refusing to start a half-working server."
        )
    return (
        f"{component} aborted: radio is not fully ready after "
        f"{timeout:.1f}s ({', '.join(details)}){token}"
        ". Refusing to start a half-working server."
    )


def assert_radio_startup_ready(
    radio: "Radio | None",
    *,
    component: str = "startup",
) -> None:
    """Instantly assert that a radio is ready for server/library use.

    ``radio is None`` is treated as explicit offline/test mode and is allowed.
    """
    if radio is None:
        return
    connected, ready, control_connected = _radio_details(radio)
    if connected and ready and control_connected is not False:
        return
    raise RuntimeError(
        _format_error(
            component,
            connected=connected,
            ready=ready,
            control_connected=control_connected,
            reason=StartupAbortReason.RADIO_NOT_READY,
        )
    )


async def wait_for_radio_startup_ready(
    radio: "Radio | None",
    *,
    timeout: float = 5.0,
    component: str = "startup",
    any_reply: bool = False,
) -> None:
    """Wait until a radio is fully ready for connect/startup flows.

    ``any_reply`` is the reconnect rule for a LAN radio: the CI-V link
    delivers (``_civ_link_ready``) and the radio answered on this CI-V
    generation, a refusal included. Echoes of our own frames are no answer.
    """
    if radio is None:
        return

    timeout = max(float(timeout), 0.0)
    deadline = time.monotonic() + timeout

    while True:
        connected, ready, control_connected = _radio_details(radio)
        if any_reply and getattr(radio, "_civ_link_ready", None) is True:
            ready = getattr(radio, "last_reply_monotonic", None) is not None
        if connected and ready and control_connected is not False:
            return
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.1)

    raise RuntimeError(
        _format_error(
            component,
            connected=connected,
            ready=ready,
            control_connected=control_connected,
            timeout=timeout,
            reason=StartupAbortReason.RADIO_NOT_FULLY_READY,
            radio=radio,
        )
    )
