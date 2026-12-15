"""Optional breadcrumb sink for crash-reporting integrations (MOR-5640).

The open-core package ships no Sentry dependency. The embedding
application registers its sink once (e.g. ``sentry_sdk.add_breadcrumb``)
and every :func:`add_breadcrumb` call forwards to it; with no sink the
call is a no-op. The nearest existing mechanism,
``diagnostics._error_ring``, captures uncaught EXCEPTIONS for the
diagnostics bundle — it is not an event-breadcrumb channel, so it cannot
carry the scope-health evidence this one does.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Callable

logger = logging.getLogger(__name__)

_sink: Callable[..., Any] | None = None


def set_breadcrumb_sink(sink: Callable[..., Any] | None) -> None:
    """Register the process-wide breadcrumb sink (None disables it)."""
    global _sink
    _sink = sink


def add_breadcrumb(
    *,
    category: str,
    message: str,
    level: str = "info",
    data: Mapping[str, Any] | None = None,
) -> None:
    """Forward one breadcrumb to the registered sink, if any.

    Never raises into the caller: a reporting integration must not break
    the behaviour it observes.
    """
    sink = _sink
    if sink is None:
        return
    try:
        sink(category=category, message=message, level=level, data=dict(data or {}))
    except Exception:
        logger.debug("breadcrumb sink failed", exc_info=True)
