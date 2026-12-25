"""Every descriptor-backed command must fit the Radio method it calls.

``execute_command_intent`` invokes the resolved Radio method with exactly
the keywords in the descriptor's ``argument_names`` (plus ``before_set``
for the split pair). This guard walks the whole descriptor table and
checks the dispatched keywords bind on ``CoreRadio``,
``YaesuCatRadio`` and ``RigctldClientRadio`` wherever the method exists.
A backend without the method is skipped: absence refuses earlier.
"""

from __future__ import annotations

import inspect

from rigplane.backends.rigctld_client.radio import RigctldClientRadio
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.command_dispatch import command_descriptors
from rigplane.runtime.radio import CoreRadio

_RADIO_CLASSES = (CoreRadio, YaesuCatRadio, RigctldClientRadio)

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


def _bind_error(method: object, kwargs: frozenset[str]) -> str | None:
    """None when the dispatched keywords bind; else the ``TypeError`` text."""
    try:
        signature = inspect.signature(method)
    except (TypeError, ValueError) as exc:
        return str(exc)
    try:
        signature.bind(object(), **{name: None for name in kwargs})
    except TypeError as exc:
        return str(exc)
    return None


def test_every_dispatched_command_fits_its_radio_methods() -> None:
    """The whole descriptor table binds on every radio that has the method."""
    descriptors = command_descriptors()
    assert descriptors, "no command descriptors registered"
    mismatches: dict[tuple[str, str, frozenset[str]], str] = {}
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
                error = _bind_error(method, kwargs)
                if error is not None:
                    key = (radio_cls.__name__, method_name, frozenset(kwargs))
                    mismatches[key] = error
    assert covered, "no descriptor method found on any radio class"
    details = sorted(
        f"{cls}.{name}{sorted(kw)}: {err}"
        for (cls, name, kw), err in mismatches.items()
    )
    assert not mismatches, (
        "descriptor keywords do not fit the Radio method "
        f"(fix the signature, do not narrow this guard): {details}"
    )
