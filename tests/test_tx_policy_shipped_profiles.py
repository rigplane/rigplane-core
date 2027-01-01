"""Golden values for the [tx_policy] data shipped in rigs/*.toml.

MOR-1912 (ADR row 3a) landed the section for the two bench-measured rigs.
MOR-1947 settles what the remaining six declare, so each shipped rig carries
a written ruling instead of an absence.

Current consumption is narrow. Only the Yaesu backend reads ``tx_state_map`` today
(``yaesu_cat/radio.py: YaesuCatRadio._interpret_ptt_token``); the Icom read
decodes its ``1C 00`` reply natively into the canonical
``core.tx_observation.TxStateReading`` contract
(``runtime/radio.py: CoreRadio.read_transmit_state``). ``refused_during_tx``
currently remains profile metadata. This test pins values, not consumers.

The owner ruling, per radio:

* The Icom siblings that the factory routes onto the *same* Icom
  transmit-state read primitive as the measured IC-7300 **inherit** its
  one-entry map. The justification is the shared CI-V decode, not a new
  bench measurement, and the profiles say so. X6100 is the explicit
  exception: no receiving byte has been verified on its hardware, and its
  native ``1C 00`` decode does not consume the map.
* The TX-500, with no serial backend, declares an explicitly **empty** map.
  It is reachable only through the rigctld client, whose read is permanently
  ``verified_readback=False``, so it is fail-closed by provenance regardless
  of what the map says.
* The FT-991A (MOR-4433) carries the FTX-1 map shape: the same Yaesu
  three-valued ``TX;`` readback (``0`` receiving, ``1`` CAT-keyed, ``2``
  self-keyed — FT-991A CAT manual p.18) with the FTX-1 bench-measured
  ``refused_during_tx`` set (``mode``, ``vfo-topology``) copied over. The
  map decodes from the manual, but transmit behaviour stays **unverified
  on hardware** until the customer capture pass; the refusal copy is
  marked UNVERIFIED in the profile.

Nothing here may be left implicit: an absent ``[tx_policy]`` section loads to
the same empty policy as a deliberately empty one, so
:func:`test_every_shipped_profile_declares_a_tx_policy_section` parses the raw
TOML and requires a ``tx_policy`` table to be present in the document.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from rigplane.backends.config import SerialBackendConfig
from rigplane.backends.factory import create_radio
from rigplane.profiles import TxPolicy
from rigplane.profiles.rig_loader import discover_rigs
from rigplane.runtime.radio import CoreRadio

RIGS_DIR = Path(__file__).resolve().parent.parent / "rigs"

# Measured on the live bench (MOR-1912). Everything else is decided here.
MEASURED = {"FTX-1", "IC-7300"}

# The Icom transmit-state byte: 0x00 means receiving, and nothing else goes
# in the map, because that wire carries no keying attribution (§3.7).
ICOM_CIV_MAP = {"0": "rx"}


def _routes_onto_the_shared_icom_read(model: str) -> bool:
    """True if the serial factory hands ``model`` the shared Icom primitive.

    Construction is deliberate rather than a hard-coded model list: the
    point of the inherit ruling is that these radios decode transmit state
    through the *same* code as the measured IC-7300, so the test asks the
    factory instead of restating the answer. ``create_radio`` opens nothing
    — it assembles the object — so this is safe with no hardware present.

    Method identity, not class kinship: a subclass that overrode
    ``read_transmit_state`` would no longer share the decode the inherit
    ruling rests on, and must stop being treated as an inheritor.
    """
    try:
        radio = create_radio(SerialBackendConfig(device="/dev/null", model=model))
    except ValueError:
        return False  # no serial backend for this model at all
    return type(radio).read_transmit_state is CoreRadio.read_transmit_state


def test_ftx1_tx_policy_matches_the_bench_measurement():
    rigs = discover_rigs(RIGS_DIR)
    profile = rigs["FTX-1"].to_profile()

    assert profile.tx_policy == TxPolicy(
        refused_during_tx=frozenset({"mode", "vfo-topology"}),
        tx_state_map={"0": "rx", "1": "tx_cat", "2": "tx_other"},
    )


def test_ft991a_tx_policy_declares_the_manual_map_with_unverified_refusals():
    """FT-991A carries the Yaesu three-valued TX map; TX stays unverified.

    The ``tx_state_map`` decodes the manual's ``TX;`` readback (CAT manual
    p.18: ``0`` RX, ``1`` CAT-keyed TX, ``2`` self-keyed TX) — the same
    shape the Yaesu backend interprets. ``refused_during_tx`` is copied
    from the FTX-1 bench measurement (MOR-1912) and marked UNVERIFIED in
    the profile until the customer capture pass exercises transmit on
    this radio.
    """
    rigs = discover_rigs(RIGS_DIR)
    profile = rigs["FT-991A"].to_profile()

    assert profile.tx_policy == TxPolicy(
        refused_during_tx=frozenset({"mode", "vfo-topology"}),
        tx_state_map={"0": "rx", "1": "tx_cat", "2": "tx_other"},
    )


def test_ic7300_tx_policy_matches_the_bench_measurement():
    rigs = discover_rigs(RIGS_DIR)
    profile = rigs["IC-7300"].to_profile()

    assert profile.tx_policy == TxPolicy(
        refused_during_tx=frozenset(),
        tx_state_map=dict(ICOM_CIV_MAP),
    )


def test_every_shipped_profile_declares_a_tx_policy_section():
    """No shipped rig may leave the transmit policy to an absent section.

    An absent section and an empty one load to the same :class:`TxPolicy`,
    so no assertion on the loaded profile can separate them. This pin parses
    the raw TOML document instead and requires a ``tx_policy`` *table* to be
    in it. That, and only that, is what it guarantees: a mention of the
    section in a comment or a TODO does not satisfy it. Whether the declared
    contents are right is the business of the per-rig pins below.
    """
    rigs = discover_rigs(RIGS_DIR)
    assert len(rigs) == 13, "shipped rig count changed; re-run the TX policy ruling"

    undeclared = [
        path.name
        for path in sorted(RIGS_DIR.glob("*.toml"))
        if not path.name.startswith("_")
        and not isinstance(
            tomllib.loads(path.read_text(encoding="utf-8")).get("tx_policy"), dict
        )
    ]

    assert undeclared == [], (
        f"{undeclared}: every shipped rig must declare a [tx_policy] table "
        "(MOR-1947) — once loaded, an absent section is indistinguishable "
        "from a deliberately empty one"
    )


def test_icom_siblings_inherit_the_measured_civ_receiving_byte():
    """The unmeasured Icom siblings carry the IC-7300's one-entry map.

    Derived from factory routing rather than a literal model list: an Icom
    model added later that decodes transmit state through the same
    primitive is caught here if it ships without the inherited map. The
    X6100 exception is pinned separately below (MOR-4801).
    """
    rigs = discover_rigs(RIGS_DIR)

    inheritors = (
        {model for model in rigs if _routes_onto_the_shared_icom_read(model)}
        - MEASURED
        - {"X6100", "IC-7110"}
    )

    assert inheritors == {
        "G7250",
        "IC-705",
        "IC-7300MK2",
        "IC-7610",
        "IC-905",
        "IC-9700",
        "X6200",
    }

    for model in sorted(inheritors):
        assert rigs[model].to_profile().tx_policy == TxPolicy(
            refused_during_tx=frozenset(),
            tx_state_map=dict(ICOM_CIV_MAP),
        ), f"{model}: must inherit the shared-decode receiving byte (MOR-1947)"


def test_x6100_declares_an_empty_map_with_an_explicit_hardware_ruling():
    """MOR-4801 keeps X6100's map empty despite its shared serial decode."""
    rigs = discover_rigs(RIGS_DIR)

    assert _routes_onto_the_shared_icom_read("X6100")
    assert rigs["X6100"].to_profile().tx_policy == TxPolicy()
    profile_text = (RIGS_DIR / "x6100.toml").read_text(encoding="utf-8")
    assert "no receiving byte verified on X6100 hardware (we have no X6100)" in (
        profile_text
    )
    assert "its TX state is read through the native 1C 00 decode" in profile_text
    assert "which does not consume tx_state_map" in profile_text


def test_ic7110_declares_an_empty_map_with_an_explicit_hardware_ruling():
    """MOR-7003 keeps IC-7110's map empty despite its shared serial decode."""
    rigs = discover_rigs(RIGS_DIR)

    assert _routes_onto_the_shared_icom_read("IC-7110")
    assert rigs["IC-7110"].to_profile().tx_policy == TxPolicy()
    profile_text = (RIGS_DIR / "ic7110.toml").read_text(encoding="utf-8")
    assert "No receiving byte verified on IC-7110 hardware" in profile_text
    assert "TX state reads through" in profile_text
    assert "the native 1C 00 decode" in profile_text
    assert "which does not consume tx_state_map" in profile_text


def test_rigs_without_a_serial_backend_declare_an_empty_map():
    """TX-500 stays fail-closed, and says so in the profile.

    It has no serial backend — the factory refuses it — so the only
    path to it is the rigctld client, whose transmit-state read is
    permanently unverified. Inheriting a receiving byte would claim a
    freshness that path can never deliver.
    """
    rigs = discover_rigs(RIGS_DIR)

    for model in ("TX-500",):
        assert not _routes_onto_the_shared_icom_read(model), (
            f"{model} gained a serial backend; its tx_policy ruling must be redone"
        )
        assert rigs[model].to_profile().tx_policy == TxPolicy(), (
            f"{model}: must declare an explicitly empty tx_policy (MOR-1947)"
        )
