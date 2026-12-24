"""Shared, pure USB containment and endpoint-ownership pairing rule."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from typing import Literal

from rigplane.audio._portaudio_enum import (
    HostApiRecord,
    PortAudioDeviceRecord,
)
from rigplane.audio._usb_names import endpoint_name_key, mme_listed_matches
from rigplane.audio._usb_snapshot import AudioEndpoint, Flow, UsbNode, UsbSnapshot
from rigplane.core.usb_identity import UsbAudioIdentity

RefusalReason = Literal[
    "unavailable",
    "serial_not_found",
    "topology_incomplete",
    "containment_unproven",
    "serial_ambiguous",
    "no_codec",
    "codec_ambiguous",
    "codec_identity_mismatch",
    "contested",
    "endpoint_names",
]

_ALL_HOSTAPI_REFUSAL_REASONS: frozenset[RefusalReason] = frozenset(
    {
        "no_codec",
        "unavailable",
        "serial_not_found",
        "topology_incomplete",
        "containment_unproven",
    }
)


def _list_all_hostapis(snapshot: UsbSnapshot, reason: RefusalReason) -> bool:
    return snapshot.os != "windows" and reason in _ALL_HOSTAPI_REFUSAL_REASONS


# Safe to publish alongside RefusalReason. The private evidence can include
# device instance IDs and raw reader errors.
PairingCheckFailure = Literal[
    "device_tree_unavailable",
    "device_tree_empty",
    "device_tree_read_failed",
    "device_tree_read_budget_exceeded",
    "device_tree_read_skipped",
    "serial_inventory_unavailable",
    "portaudio_inventory_unavailable",
    "endpoint_inventory_unavailable",
    "serial_port_missing",
    "serial_port_multiple_matches",
    "serial_usb_owner_missing",
    "serial_usb_node_missing",
    "duplicate_node_ids",
    "parent_link_missing",
    "parent_cycle",
    "serial_node_not_usb_device",
    "serial_parent_is_root_hub",
    "serial_parent_is_not_hub",
    "no_usb_owner_for_both_flows_in_hub",
    "portaudio_record_has_multiple_owners",
    "no_unique_same_host_api_pair",
]

_AVAILABILITY_CHECKS: dict[str, PairingCheckFailure] = {
    "usb": "device_tree_unavailable",
    "windows": "device_tree_unavailable",
    "device_tree": "device_tree_unavailable",
    "serial_ports": "serial_inventory_unavailable",
    "portaudio": "portaudio_inventory_unavailable",
    "endpoints": "endpoint_inventory_unavailable",
}


@dataclass(frozen=True, slots=True)
class AudioCandidate:
    stable_id: str
    display_name: str
    direction: Flow
    hostapi: str
    portaudio_index: int
    near_radio: bool


AudioCandidateSource = Literal["usb_topology", "name_heuristic"]


@dataclass(frozen=True, slots=True)
class AudioCandidateList:
    """On-demand candidate devices plus the path that produced them (MOR-3883).

    ``source`` is ``"usb_topology"`` when USB topology ranked the list (the
    codec under the serial radio's hub first) and ``"name_heuristic"`` when
    the English-substring fallback produced it because the topology was
    missing or late — then every candidate is far.
    """

    source: AudioCandidateSource
    candidates: tuple[AudioCandidate, ...]


def candidate_stable_id(
    snapshot: UsbSnapshot, record: PortAudioDeviceRecord, api: HostApiRecord, flow: Flow
) -> str:
    matches = _matches(snapshot, record, api, flow)
    identity = matches[0].os_id if len(matches) == 1 else "name:" + record.name
    return api.name + "|" + identity


@dataclass(frozen=True, slots=True)
class PairOk:
    """The radio's codec and the PortAudio records that list its directions.

    A side is ``None`` when the OS lists only the other direction of a codec
    proven to be the radio's (MOR-6241): that direction then has no device.
    """

    rx_index: int | None
    tx_index: int | None
    rx_id: str | None
    tx_id: str | None
    codec_node: str
    hostapi: str
    evidence: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PairRefused:
    reason: RefusalReason
    wire_reason: Literal[
        "usb_topology_unavailable", "usb_ambiguous", "usb_topology_names"
    ]
    candidates: tuple[AudioCandidate, ...]
    evidence: tuple[str, ...]
    pairing_check: PairingCheckFailure | None = None
    unlisted_card: str | None = None
    # MOR-6256: on ``no_codec``, the one proven card PortAudio did not list.


class WindowsAudioTopologyError(RuntimeError):
    """A shared pairing refusal, including candidates for explicit selection."""

    def __init__(self, refusal: PairRefused) -> None:
        self.refusal = refusal
        self.reason = refusal.reason
        self.evidence = refusal.evidence
        self.candidates = refusal.candidates
        super().__init__(
            "USB audio parents do not match the serial radio or "
            "cannot establish a unique same-host-API pair "
            f"({refusal.reason}); select explicit RX/TX devices."
        )


class WindowsAudioAmbiguityError(WindowsAudioTopologyError):
    pass


class WindowsAudioEndpointNameError(WindowsAudioTopologyError):
    pass


def pairing_refusal_error(refusal: PairRefused) -> WindowsAudioTopologyError:
    if refusal.wire_reason == "usb_ambiguous":
        return WindowsAudioAmbiguityError(refusal)
    if refusal.wire_reason == "usb_topology_names":
        return WindowsAudioEndpointNameError(refusal)
    return WindowsAudioTopologyError(refusal)


def _matches(
    snapshot: UsbSnapshot, record: PortAudioDeviceRecord, api: HostApiRecord, flow: Flow
) -> tuple[AudioEndpoint, ...]:
    """Endpoints a PortAudio record stands for, per flow.

    An endpoint the OS adapter bound to a PortAudio record
    (``portaudio_index``) matches only that record, and a record with bound
    endpoints for the flow matches only those; bound endpoints never fall
    back to names. Unbound endpoints keep the name tiers below, so host
    APIs without the binding behave exactly as before.
    """
    bound = tuple(
        endpoint
        for endpoint in snapshot.endpoints
        if endpoint.flow == flow and endpoint.portaudio_index == record.index
    )
    if bound:
        return bound
    unbound = [
        endpoint
        for endpoint in snapshot.endpoints
        if endpoint.flow == flow and endpoint.portaudio_index is None
    ]
    exact = tuple(
        endpoint
        for endpoint in unbound
        if endpoint_name_key(record.name, strip_instance=False)
        == endpoint_name_key(endpoint.name, strip_instance=False)
    )
    if exact:
        return exact
    return tuple(
        endpoint
        for endpoint in unbound
        if (
            mme_listed_matches(record.name, endpoint.name, strip_instance=True)
            if api.name == "MME"
            else endpoint_name_key(record.name, strip_instance=True)
            == endpoint_name_key(endpoint.name, strip_instance=True)
        )
    )


def _hostapis(snapshot: UsbSnapshot, prefer: str | None) -> tuple[HostApiRecord, ...]:
    """Host APIs in PortAudio order, the *prefer* one first when it is present."""
    hostapis = snapshot.portaudio.hostapis
    if prefer is None:
        return hostapis
    return tuple(sorted(hostapis, key=lambda api: api.name != prefer))


def same_endpoint_records(
    snapshot: UsbSnapshot, selector: str, flow: Flow
) -> tuple[tuple[PortAudioDeviceRecord, HostApiRecord], ...]:
    """PortAudio devices, on any host API, for the endpoint a stable *selector* names.

    A saved selector is ``<host API>|<endpoint id>`` or ``<host API>|name:<name>``
    (see :func:`candidate_stable_id`). Windows lists one endpoint once per host
    API, so a selector saved under one host API (MME before the exclusive
    capture mode) still names the same endpoint under another. An endpoint id
    follows the snapshot's endpoint rows; a name compares across host APIs,
    allowing MME's 31-character truncation in either direction.
    """
    identity = selector.partition("|")[2]
    apis = {api.index: api for api in snapshot.portaudio.hostapis}
    found = []
    for record in snapshot.portaudio.devices:
        api = apis.get(record.hostapi)
        channels = (
            record.max_input_channels
            if flow == "capture"
            else record.max_output_channels
        )
        if api is None or channels <= 0:
            continue
        if identity.casefold().startswith("name:"):
            name = identity[len("name:") :]
            same = mme_listed_matches(name, record.name) or mme_listed_matches(
                record.name, name
            )
        else:
            same = any(
                endpoint.os_id.casefold() == identity.casefold()
                for endpoint in _matches(snapshot, record, api, flow)
            )
        if same:
            found.append((record, api))
    return tuple(found)


def _under_hub(owner: str, hub: UsbNode | None, nodes: dict[str, UsbNode]) -> bool:
    node = nodes.get(owner.casefold())
    if hub is None or node is None or node.kind != "device":
        return False
    seen = set()
    while node.parent is not None and node.id.casefold() not in seen:
        seen.add(node.id.casefold())
        if node.parent.casefold() == hub.id.casefold():
            return True
        parent = nodes.get(node.parent.casefold())
        if parent is None:
            return False
        node = parent
    return False


def _candidates(
    snapshot: UsbSnapshot,
    hub: UsbNode | None,
    nodes: dict[str, UsbNode],
    prefer: str | None = None,
    include_unmatched: bool = False,
    all_hostapis: bool = False,
) -> tuple[AudioCandidate, ...]:
    fallback: tuple[AudioCandidate, ...] = ()
    all_candidates: list[AudioCandidate] = []
    for api in _hostapis(snapshot, prefer):
        candidates = []
        matched = False
        for record in snapshot.portaudio.devices:
            if record.hostapi != api.index:
                continue
            directions: tuple[tuple[Flow, int], ...] = (
                ("capture", record.max_input_channels),
                ("render", record.max_output_channels),
            )
            for flow, channels in directions:
                if channels <= 0:
                    continue
                matches = _matches(snapshot, record, api, flow)
                if not matches and not include_unmatched:
                    continue
                matched |= bool(matches)
                candidates.append(
                    AudioCandidate(
                        candidate_stable_id(snapshot, record, api, flow),
                        record.name,
                        flow,
                        api.name,
                        record.index,
                        any(
                            _under_hub(endpoint.owner, hub, nodes)
                            for endpoint in matches
                        ),
                    )
                )
        if candidates:
            if all_hostapis:
                all_candidates.extend(candidates)
                continue
            result = tuple(
                sorted(
                    candidates,
                    key=lambda item: (not item.near_radio, item.portaudio_index),
                )
            )
            if matched:
                return result
            if not fallback:
                fallback = result
    if all_hostapis:
        return tuple(sorted(all_candidates, key=lambda item: not item.near_radio))
    return fallback


def _parent_hub(nodes: dict[str, UsbNode], serial: UsbNode) -> UsbNode | None:
    """The hub the *serial* device sits directly under, or ``None``."""
    if serial.kind != "device" or serial.parent is None:
        return None
    hub = nodes.get(serial.parent.casefold())
    if hub is None or hub.kind != "hub":
        return None
    return hub


def candidates_for_serial_port(
    snapshot: UsbSnapshot,
    serial_port: str,
    *,
    prefer_hostapi: str | None = None,
    identity: UsbAudioIdentity | None = None,
) -> tuple[AudioCandidate, ...]:
    """On-demand candidate devices for the radio on *serial_port* (MOR-3883).

    The same ``_candidates()`` ranking an RX-start refusal offers: the codec
    endpoints under the serial radio's hub sort first (``near_radio``). An
    unknown hub — serial port absent from the snapshot, or topology
    incomplete — leaves every candidate far instead of guessing.
    """
    nodes = {node.id.casefold(): node for node in snapshot.usb}
    ports = [
        port
        for port in snapshot.serial_ports
        if port.port.casefold() == serial_port.casefold()
    ]
    hub: UsbNode | None = None
    if len(ports) == 1 and ports[0].node:
        serial = nodes.get(ports[0].node.casefold())
        if serial is not None:
            hub = _parent_hub(nodes, serial)
    result = pair(snapshot, serial_port, identity, prefer_hostapi=prefer_hostapi)
    if isinstance(result, PairRefused) and _list_all_hostapis(snapshot, result.reason):
        return result.candidates
    return _candidates(
        snapshot,
        hub,
        nodes,
        prefer_hostapi,
        include_unmatched=snapshot.os == "windows",
    )


def _parent_link_failure(nodes: dict[str, UsbNode]) -> PairingCheckFailure | None:
    for node in nodes.values():
        seen = set()
        while True:
            key = node.id.casefold()
            if key in seen:
                return "parent_cycle"
            seen.add(key)
            if node.parent is None:
                if node.kind not in {"controller", "root_hub", "other"}:
                    return "parent_link_missing"
                break
            parent = nodes.get(node.parent.casefold())
            if parent is None:
                return "parent_link_missing"
            node = parent
    return None


def pair(
    snapshot: UsbSnapshot,
    serial_port: str,
    identity: UsbAudioIdentity | None,
    *,
    prefer_hostapi: str | None = None,
) -> PairOk | PairRefused:
    """Pair within a non-root hub and at most one nested hub below it.

    The first host API with exactly one input and one output for the codec
    wins, in PortAudio order. *prefer_hostapi* moves that host API to the
    front (MOR-4030: WASAPI for the exclusive capture mode); RX and TX always
    come from the same host API, and when the preferred one has no unique
    pair the usual order applies.

    A codec listing both directions wins as before. When none does, a device
    under the radio's hub listing ONE direction serves that direction only
    when it is proven to be the radio's codec (MOR-6241): the profile declares
    its VID:PID, or the OS itself says its card has both directions. A webcam
    or a microphone on the same hub is never taken; without proof the refusal
    is the one made before. A one-direction codec is not taken while the
    serial port itself is ambiguous (MOR-6241): that deferred refusal stands.
    """
    nodes = {node.id.casefold(): node for node in snapshot.usb}
    hub: UsbNode | None = None
    evidence: list[str] = []
    serial_refusal: PairRefused | None = None

    def refuse(
        reason: RefusalReason, check: PairingCheckFailure | None = None
    ) -> PairRefused:
        wire: Literal["usb_topology_unavailable", "usb_ambiguous", "usb_topology_names"]
        if reason in {"serial_ambiguous", "codec_ambiguous", "contested"}:
            wire = "usb_ambiguous"
        elif reason == "endpoint_names":
            wire = "usb_topology_names"
        else:
            wire = "usb_topology_unavailable"
        all_endpoints = _list_all_hostapis(snapshot, reason)
        return PairRefused(
            reason,
            wire,
            _candidates(
                snapshot,
                hub,
                nodes,
                prefer_hostapi,
                include_unmatched=all_endpoints or snapshot.os == "windows",
                all_hostapis=all_endpoints,
            ),
            (*evidence, "refused:" + reason),
            check,
        )

    for item in snapshot.unavailable:  # rule: S0
        check = _AVAILABILITY_CHECKS.get(item.part)
        if check is not None:
            evidence.extend(
                item.part + ":" + item.reason for item in snapshot.unavailable
            )
            return refuse("unavailable", check)
    ports = [
        port
        for port in snapshot.serial_ports
        if port.port.casefold() == serial_port.casefold()
    ]
    if not ports:  # rule: S1
        return refuse("serial_not_found", "serial_port_missing")
    if len(ports) != 1:
        return refuse("serial_not_found", "serial_port_multiple_matches")
    if not ports[0].node:
        return refuse("serial_not_found", "serial_usb_owner_missing")
    serial = nodes.get(ports[0].node.casefold())
    if serial is None:
        return refuse("topology_incomplete", "serial_usb_node_missing")
    if len(nodes) != len(snapshot.usb):
        return refuse("topology_incomplete", "duplicate_node_ids")
    evidence.append("serial:" + serial.id)
    hub = _parent_hub(nodes, serial)
    if hub is None:  # rule: S2
        if serial.kind != "device":
            return refuse("containment_unproven", "serial_node_not_usb_device")
        parent = nodes.get(serial.parent.casefold()) if serial.parent else None
        if parent is None:
            return refuse("containment_unproven", "parent_link_missing")
        if parent.kind == "root_hub":
            return refuse("containment_unproven", "serial_parent_is_root_hub")
        return refuse("containment_unproven", "serial_parent_is_not_hub")
    evidence.append("hub:" + hub.id)
    link_failure = _parent_link_failure(nodes)
    if link_failure is not None:
        return refuse("topology_incomplete", link_failure)
    children = [
        node
        for node in snapshot.usb
        if node.parent and node.parent.casefold() == hub.id.casefold()
    ]
    nested = {node.id.casefold() for node in children if node.kind == "hub"}
    boundary = children + [
        node
        for node in snapshot.usb
        if node.parent and node.parent.casefold() in nested
    ]
    devices = {node.id.casefold(): node for node in boundary if node.kind == "device"}
    boundary_ids = {node.id.casefold() for node in boundary}
    serial_devices = {
        port.node.casefold()
        for port in snapshot.serial_ports
        if port.node and port.node.casefold() in devices
    } | {
        id.casefold() for id in snapshot.serial_devices if id.casefold() in boundary_ids
    }
    if serial_devices != {serial.id.casefold()}:  # rule: S3
        if not identity or not identity.serial_functions:
            if identity and identity.audio_codec:
                return refuse("serial_ambiguous")
            # MOR-5708: defer this refusal while testing the audio pair.
            serial_refusal = refuse("serial_ambiguous")
        else:
            declared_counts = Counter(
                (function.vid, function.pid) for function in identity.serial_functions
            )
            observed_counts: Counter[tuple[str, str]] = Counter()
            for device_id in serial_devices:
                device = devices.get(device_id)
                if (
                    device is None
                    or device.parent is None
                    or device.parent.casefold() != hub.id.casefold()
                    or (
                        observed_counts[(device.vid, device.pid)]
                        >= declared_counts[(device.vid, device.pid)]
                    )
                ):
                    return refuse("serial_ambiguous")
                observed_counts[(device.vid, device.pid)] += 1

    def listed(key: str) -> set[Flow]:
        return {
            endpoint.flow
            for endpoint in snapshot.endpoints
            if endpoint.owner.casefold() == key
        }

    declared = {o.casefold(): set(f) for o, f in snapshot.card_directions}
    codec_ids = {(f.vid, f.pid) for f in getattr(identity, "audio_codec", ()) or ()}

    def proven(key: str, node: UsbNode, unlisted: bool = False) -> bool:
        """The MOR-6241 proof that a device is the radio's codec; with
        ``unlisted`` (MOR-6256: the card is not listed at all) a declared
        codec VID:PID is the only proof, the card's own two directions
        count only without a declaration."""
        both = declared.get(key) == {"capture", "render"}
        if unlisted and codec_ids:
            return (node.vid, node.pid) in codec_ids
        return both or (node.vid, node.pid) in codec_ids

    codecs = [
        node for key, node in devices.items() if listed(key) == {"capture", "render"}
    ]
    one_way: Flow | None = None
    if not codecs and serial_refusal is None:
        for key, node in devices.items():
            flows = listed(key)
            if len(flows) != 1:
                continue
            if proven(key, node):
                codecs.append(node)
                one_way = next(iter(flows))
        if (
            len(codecs) == 1
            and not (identity and identity.audio_codec)
            and sum(
                1
                for owner, flows in snapshot.card_directions
                if set(flows) == {"capture", "render"}
                and owner.casefold() in devices
                and owner.casefold() != codecs[0].id.casefold()
            )
        ):
            # With no declared codec the card's own two directions are the
            # only proof, so a second such card on the hub leaves no choice.
            return refuse("codec_ambiguous")
    if not codecs:
        if serial_refusal is not None:
            return serial_refusal
        # MOR-6256: PortAudio drops a card another program holds, so the one
        # proven card that is not listed at all is named on the refusal for
        # the held/not-held verdict; two possible cards give no verdict.
        dropped = [
            n for k, n in devices.items() if not listed(k) and proven(k, n, True)
        ]
        refusal = refuse("no_codec", "no_usb_owner_for_both_flows_in_hub")
        if len(dropped) == 1:
            refusal = replace(refusal, unlisted_card=dropped[0].id)
        return refusal
    if len(codecs) != 1:
        return serial_refusal or refuse("codec_ambiguous")
    codec = codecs[0]
    evidence.append("codec:" + codec.id)
    if (
        identity
        and identity.audio_codec
        and not any(
            (function.vid, function.pid) == (codec.vid, codec.pid)
            for function in identity.audio_codec
        )
    ):
        return refuse("codec_identity_mismatch")

    ownership = {}
    for api in snapshot.portaudio.hostapis:
        for record in snapshot.portaudio.devices:
            if record.hostapi != api.index:
                continue
            capture = (
                _matches(snapshot, record, api, "capture")
                if record.max_input_channels > 0
                else ()
            )
            render = (
                _matches(snapshot, record, api, "render")
                if record.max_output_channels > 0
                else ()
            )
            owners = {
                endpoint.owner.casefold() for endpoint in (*capture, *render)
            }  # rule: S4
            ownership[(api.index, record.index)] = (capture, render, owners)

    contested = False
    for api in _hostapis(snapshot, prefer_hostapi):
        inputs = []
        outputs = []
        api_contested = False
        for record in snapshot.portaudio.devices:
            if record.hostapi != api.index:
                continue
            capture, render, owners = ownership[(api.index, record.index)]
            if codec.id.casefold() not in owners:
                continue
            if len(owners) > 1:
                api_contested = True
                continue
            if capture:
                inputs.append((record, capture))
            if render:
                outputs.append((record, render))
        if api_contested:
            contested = True
            evidence.append("contested:" + api.name)
            continue
        if one_way is None and len(inputs) == len(outputs) == 1:  # rule: S5
            rx, capture = inputs[0]
            tx, render = outputs[0]
            return PairOk(
                rx.index,
                tx.index,
                min(endpoint.os_id for endpoint in capture),
                min(endpoint.os_id for endpoint in render),
                codec.id,
                api.name,
                (*evidence, "hostapi:" + api.name),
            )
        if one_way is not None and len(inputs) + len(outputs) == 1:
            # The proven one-direction codec (MOR-6241): its listed direction only.
            record, endpoints = (inputs or outputs)[0]
            os_id = min(endpoint.os_id for endpoint in endpoints)
            evidence.append("hostapi:" + api.name)
            if one_way == "capture":
                return PairOk(
                    record.index, None, os_id, None, codec.id, api.name, (*evidence,)
                )
            return PairOk(
                None, record.index, None, os_id, codec.id, api.name, (*evidence,)
            )
    if contested:
        return serial_refusal or refuse(
            "contested", "portaudio_record_has_multiple_owners"
        )
    return serial_refusal or refuse("endpoint_names", "no_unique_same_host_api_pair")
