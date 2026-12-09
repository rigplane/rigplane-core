"""Resolve public mode names against a radio's profile."""

from typing import Any

from ..core.exceptions import CommandError
from ..core.hamlib_modes import CIV_TO_HAMLIB_MODE
from ..core.types import Mode
from . import RadioProfile


def native_mode_name(profile: RadioProfile | None, mode: object) -> str | None:
    """Match a native name, a Core enum name, or an explicit Hamlib alias."""
    name = mode.name if isinstance(mode, Mode) else mode
    if not isinstance(name, str):
        return None
    name = name.strip().upper()
    if not name or profile is None:
        return name or None
    if name in profile.modes:
        return name
    native = name.replace("_", "-")
    if native in profile.modes:
        return native
    narrow = {"AMN": "AM-N", "FMN": "FM-N"}.get(name)
    if narrow in profile.modes:
        return narrow
    core = Mode.__members__.get(native.replace("-", "_"))
    if core is not None:
        name = CIV_TO_HAMLIB_MODE.get(core.value, name)
    return next(
        (
            native
            for native, entry in profile.mode_entries.items()
            if entry.hamlib == name
        ),
        None,
    )


def fallback_mode_family(
    profile: RadioProfile | None, requested: str
) -> tuple[str, ...]:
    """Return the family only when the profile has no matching native name."""
    name = requested.strip().upper()
    if profile is None or name.replace("_", "-") in profile.modes:
        return ()
    return profile.mode_families.get(name.lower(), ())


def _family_member(
    profile: RadioProfile | None, members: tuple[str, ...], current: object
) -> str:
    native = native_mode_name(profile, current)
    return native if native is not None and native in members else members[0]


def resolve_mode(
    profile: RadioProfile | None, requested: str, *, current: object = None
) -> str | None:
    """Match native names before applying the profile's family fallback."""
    members = fallback_mode_family(profile, requested)
    if members:
        return _family_member(profile, members, current)
    return native_mode_name(profile, requested)


async def resolve_radio_mode(
    radio: Any, requested: str, *, receiver: int = 0, current: object = None
) -> str:
    """Resolve a mode, reading the addressed receiver only for family fallback."""
    profile = getattr(radio, "profile", None)
    if not isinstance(profile, RadioProfile):
        return requested
    members = fallback_mode_family(profile, requested)
    if members:
        reader = getattr(radio, "get_mode", None)
        if len(members) > 1 and callable(reader):
            current, _ = await (
                reader() if receiver == 0 else reader(receiver=receiver)
            )
        return _family_member(profile, members, current)
    native = native_mode_name(profile, requested)
    if native is None:
        raise CommandError(f"Mode {requested!r} is unavailable on {profile.model}")
    return native


def relative_mode(profile: RadioProfile | None, mode: object) -> Mode | None:
    """Encode a native mode in the relative-VFO API's Core Mode vocabulary."""
    native = native_mode_name(profile, mode)
    if native is None:
        return None
    if profile is not None:
        entry = profile.mode_entries.get(native)
        if entry is not None and entry.data_partner is not None:
            native = entry.data_partner
        entry = profile.mode_entries.get(native)
        if entry is not None and entry.hamlib is not None:
            for code, name in CIV_TO_HAMLIB_MODE.items():
                if name == entry.hamlib:
                    return Mode(code)
    return Mode.__members__.get(native.replace("-", "_"))
