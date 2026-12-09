"""Profile projection for TCI's plain CW, AM and FM modulations."""

from . import RadioProfile

PROFILE_MODULATIONS = frozenset({"CW", "AM", "FM"})

_MODE_ALIASES = {
    "CWR": "CW",
    "FM-N": "FM",
    "FMN": "FM",
    "AM-N": "AM",
    "AMN": "AM",
}


def project_mode(profile: RadioProfile, native: str) -> str:
    """Project a plain native mode through its family or Hamlib alias."""
    name = native.upper()
    if name not in profile.modes:
        name = name.replace("_", "-")
    entry = profile.mode_entries.get(name)
    if entry is not None and entry.data_partner is not None:
        return name
    for family, members in profile.mode_families.items():
        generic = family.upper()
        if generic in PROFILE_MODULATIONS and name in members:
            return generic
    alias = (entry.hamlib if entry is not None else None) or name
    return _MODE_ALIASES.get(alias, alias)


def mode_targets(profile: RadioProfile, generic: str) -> tuple[str, ...]:
    """Prefer the native spelling, then the profile's family order."""
    if generic not in PROFILE_MODULATIONS:
        return ()
    ordered = (generic, *profile.mode_families.get(generic.lower(), ()), *profile.modes)
    return tuple(
        native
        for native in dict.fromkeys(ordered)
        if native in profile.modes and project_mode(profile, native) == generic
    )
