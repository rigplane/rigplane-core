# mypy: disable-error-code=untyped-decorator
"""MOR-5433 round 2, item 4: the profile-declared TX-readback capability.

``tx_readback`` is derived by ``rig_loader`` from the profile's own
``[state_acquisition.capabilities]`` fact — never hand-listed, never a
per-model branch. A radio without it (no PTT observation declared, e.g.
X6100 or TX-500) never reports TX state, so every TX surface renders its
key as unconfirmed, never as a bare "TX". The managed-transmit document
carries the capability as ``managedTransmit.txReadback`` from the one
producer (``web/managed_tx_view.py``) — round 4: ``txObservation`` keeps
exactly its pre-feature shape, because a browser tab opened before a
server upgrade validates that block with an exact key set.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from rigplane.core.capabilities import CAP_TX_READBACK
from rigplane.core.tx_observation import ObservedPtt
from rigplane.rig_loader import RigLoadError, load_rig
from rigplane.web.managed_tx_view import build_managed_tx_view

ROOT = Path(__file__).resolve().parents[1]
RIGS = ROOT / "rigs"

_SAMPLED_AT = datetime(2026, 9, 4, 12, 34, 56, 789000, tzinfo=UTC)


@pytest.mark.parametrize(
    "profile",
    ["ic7300.toml", "ft991a.toml", "ic705.toml", "g7250.toml"],
)
def test_profiles_with_ptt_observation_declare_tx_readback(profile: str) -> None:
    """Icom CI-V and Yaesu CAT profiles poll TX state: the tag is present."""
    assert CAP_TX_READBACK in load_rig(RIGS / profile).capabilities


@pytest.mark.parametrize("profile", ["x6100.toml", "tx500.toml"])
def test_profiles_without_ptt_observation_lack_tx_readback(profile: str) -> None:
    """No PTT observation declared, no TX command readback: no tag, no TX."""
    assert CAP_TX_READBACK not in load_rig(RIGS / profile).capabilities


def test_tx_readback_must_not_be_hand_listed(tmp_path: Path) -> None:
    """The tag is derived; a profile that lists it is rejected at load."""
    source = RIGS / "ic7300.toml"
    text = source.read_text()
    assert "[capabilities]" in text
    patched = text.replace(
        '"tx",',
        '"tx",\n    "tx_readback",',
        1,
    )
    assert patched != text
    candidate = tmp_path / "hand_listed.toml"
    candidate.write_text(patched)
    with pytest.raises(RigLoadError, match="tx_readback"):
        load_rig(candidate)


@pytest.mark.parametrize("supported", [True, False])
def test_document_carries_the_declared_readback_support(
    supported: bool,
) -> None:
    """The document's ``txReadback`` mirrors the capability, both values."""
    view = build_managed_tx_view(
        None,
        ObservedPtt.UNKNOWN,
        sampled_at=_SAMPLED_AT,
        tx_readback_supported=supported,
    )
    assert view["managedTransmit"]["txReadback"] == (
        "supported" if supported else "unsupported"
    )
    # The strict pre-feature shape: exactly one key, so an old tab's
    # exact-key validator accepts this producer's document.
    assert view["txObservation"] == {"observedPtt": "unknown"}


def test_document_defaults_to_supported_readback() -> None:
    """Callers that predate the capability keep the previous behaviour."""
    view = build_managed_tx_view(None, ObservedPtt.OFF, sampled_at=_SAMPLED_AT)
    assert view["managedTransmit"]["txReadback"] == "supported"
    assert view["txObservation"] == {"observedPtt": "off"}
