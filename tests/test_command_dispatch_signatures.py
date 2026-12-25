"""Every descriptor-backed command must fit the Radio method it calls.

``execute_command_intent`` (``src/rigplane/core/command_dispatch.py``) invokes
the resolved Radio method with exactly the keywords in the descriptor's
``argument_names`` (plus ``before_set`` for the split pair when a currency
check rides along). A renamed parameter on any radio — MOR-4876's ``enabled``
vs ``on`` on the five antenna setters — raises ``TypeError`` and no CI-V
frame is ever sent, so this guard walks the whole descriptor table instead of
pinning five names: for every descriptor it resolves every method name the
parameters can select (including the ``antenna``-dependent resolver) and
checks the dispatched keywords fit the signature of that method on
``CoreRadio``, ``YaesuCatRadio`` and ``RigctldClientRadio``, wherever the
method exists. A backend that does not implement the method is skipped, not
failed: absence refuses earlier, at ``supports_command``.

``KNOWN_MISMATCHES`` names mismatches this guard tolerates, so the list stays
visible. It is empty: the MOR-4876 sweep over all three classes found nothing
besides the five fixed antenna setters. If the guard ever reports a new
mismatch, fix the code — add it here only for a deliberate, documented reason
— and never silently shrink the sweep to make it pass.
"""

from __future__ import annotations

import inspect

from rigplane.backends.rigctld_client.radio import RigctldClientRadio
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.command_dispatch import command_descriptors
from rigplane.runtime.radio import CoreRadio

_RADIO_CLASSES = (CoreRadio, YaesuCatRadio, RigctldClientRadio)

# (class name, method name, dispatched keywords) this guard tolerates.
# Empty: every mismatch found so far was a defect and got fixed.
KNOWN_MISMATCHES: frozenset[tuple[str, str, frozenset[str]]] = frozenset()

# ``set_rx_antenna`` resolves its method from ``params["antenna"]``; probe both
# selectors so each reachable method is checked, not just the resolver.
_PROBE_PARAMS: tuple[dict[str, object], ...] = ({}, {"antenna": 1}, {"antenna": 2})

# ``execute_command_intent`` adds ``before_set`` for exactly this pair when
# ``validate_currency`` is passed; mirror that here so the check covers the
# call the drain actually makes.
_EXTRA_KWARGS_BY_DESCRIPTOR: dict[str, frozenset[str]] = {
    "set_split_freq": frozenset({"before_set"}),
    "set_split_mode": frozenset({"before_set"}),
}


def _resolved_method_names(descriptor) -> list[str]:
    """Every Radio method name this descriptor's parameters can select."""
    names: list[str] = []
    for probe in _PROBE_PARAMS:
        try:
            name = descriptor.resolve_method_name(probe)
        except (KeyError, TypeError, ValueError):
            continue
        if name and name not in names:
            names.append(name)
    return names


def _expected_kwargs(descriptor) -> frozenset[str]:
    """The keywords ``execute_command_intent`` would pass for this descriptor."""
    return frozenset(descriptor.argument_names) | _EXTRA_KWARGS_BY_DESCRIPTOR.get(
        descriptor.name, frozenset()
    )


def _accepts_kwargs(method: object, kwargs: frozenset[str]) -> bool:
    """Whether calling ``method(**kwargs)`` can bind (no unexpected keyword)."""
    try:
        parameters = inspect.signature(method).parameters.values()
    except (TypeError, ValueError):
        return False
    accepted = {
        parameter.name
        for parameter in parameters
        if parameter.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    if any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters
    ):
        return True
    return set(kwargs) <= accepted


def test_every_dispatched_command_fits_its_radio_methods() -> None:
    """The whole descriptor table binds on every radio that has the method."""
    descriptors = command_descriptors()
    assert descriptors, "no command descriptors registered"
    mismatches: set[tuple[str, str, frozenset[str]]] = set()
    covered = 0
    for descriptor in descriptors.values():
        method_names = _resolved_method_names(descriptor)
        assert method_names, f"descriptor {descriptor.name!r} resolves no method"
        kwargs = _expected_kwargs(descriptor)
        for method_name in method_names:
            for radio_cls in _RADIO_CLASSES:
                method = inspect.getattr_static(radio_cls, method_name, None)
                if method is None:
                    continue
                covered += 1
                if not _accepts_kwargs(method, kwargs):
                    mismatches.add(
                        (radio_cls.__name__, method_name, frozenset(kwargs))
                    )
    assert covered, "no descriptor method found on any radio class"
    unexpected = mismatches - KNOWN_MISMATCHES
    assert not unexpected, (
        "descriptor keywords do not fit the Radio method "
        f"(fix the signature, do not narrow this guard): {sorted(unexpected)}"
    )
    stale = KNOWN_MISMATCHES - mismatches
    assert not stale, (
        f"known mismatches no longer mismatch, drop them from KNOWN_MISMATCHES: "
        f"{sorted(stale)}"
    )
