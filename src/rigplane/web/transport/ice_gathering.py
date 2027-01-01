"""ICE gathering policy for the WebRTC transport.

VPN/tunnel and bridge interfaces are excluded from host-candidate
enumeration unless the operator opts in. STUN/TURN gathering waits at most
``GATHER_TIMEOUT_S`` for candidates, finishing earlier when a configured
TURN server produces a relay. Completed candidates are retained and pending
server tasks are cancelled and settled before gathering returns.

Operating-system signals (one per OS, read where the kernel exposes them):

* Linux: entries under ``/sys/class/net/<if>/`` — a ``device`` entry means
  the interface has backing hardware (physical); ``type`` of ``65534`` or a
  ``tun_flags`` entry means a tunnel device; a ``bridge`` or ``brif`` entry
  means a bridge. The default route is read from ``/proc/net/route``.
* macOS: the ``IFF_POINTOPOINT`` (``0x10``) flag from ``SIOCGIFFLAGS`` means
  a point-to-point (tunnel/VPN) interface; an interface named ``bridge<N>``
  (the Darwin ``if_bridge(4)`` naming convention) is a bridge; otherwise an
  interface listed by ``networksetup -listallhardwareports`` is physical.
* Windows: ``GetAdaptersAddresses`` (``iphlpapi``) yields each adapter's
  ``IfType`` (RFC 2863 / IANA ifType), ``FriendlyName``, ``OperStatus`` and
  unicast addresses; ``GetIfEntry2`` on ``MIB_IF_ROW2`` yields ``Type`` and
  ``InterfaceAndOperStatusFlags.HardwareInterface``. ``IfType`` alone cannot
  separate physical from virtual: Hyper-V/VMware virtual adapters report 6
  like real Ethernet — the OS-provided signal is ``HardwareInterface``.
  This is the general Windows rule, not a host special case: USB tethering
  and Wi-Fi adapters report hardware and are kept; virtual-switch ports and
  VPN adapters report non-hardware and are skipped (bridges) or tunnelled.
  Hardware adapters are physical; tunnel/prop-virtual IfTypes (131/53) are
  tunnels; non-hardware adapters with a hardware IfType are virtual-switch
  ports (bridges, skipped by default); a failed per-adapter query degrades
  to unknown. The default-route source address is always kept, which is
  what keeps a LAN bound to a Hyper-V external switch.

Link-local addresses (RFC 3927 ``169.254.0.0/16`` over IPv4, ``fe80::/10``
over IPv6) are never routable, so they are dropped from host-candidate
selection unless they are the default-route address (the lone-APIPA-host
case). The check is address-based — ``ipaddress.ip_address(ip).is_link_local``
— never a name list, so it applies on every OS. IPv6 handling stays
consistent with ``aioice`` 0.10.2's ``get_host_addresses``, which already
excludes scoped link-local addresses (it keeps only IPv6 entries whose
scope id is 0 and drops ``::1``); our own rule additionally drops any
``fe80::`` address the enumerator reports, unless it is the default route.

When classification is unknown — the signal is missing, unreadable, or the
platform offers no source for it — the address is kept (treated like
``PHYSICAL``): an unclassifiable local address must never silently drop a
working host path. Addresses on the default route are always kept regardless
of kind, so the answer never loses the interface that reaches the peer.

ChannelBind and allocation Refresh can retry once with a fresh nonce.
If TURN still reports lost allocation, the owning peer closes and a new
offer can establish a fresh link.

The policy reaches aioice through :func:`install_ice_gathering_policy`,
which installs the hooks ONCE per process (idempotent; a module-level
flag guards double install; they are never uninstalled): a patched
``aioice.ice.get_host_addresses`` (address allow-list) and a cap on
``Connection.get_component_candidates``' STUN/TURN wait at
``GATHER_TIMEOUT_S``. The component-candidates hook additionally restricts
server-reflexive gathering to the default-route address(es):
aioice queries STUN from every IPv4 host address it binds, so one
interface that cannot reach the STUN server (a common multihomed case —
a second interface without internet) stalls the whole wait at the cap,
while one srflx from the default-route address is all the peer needs.
Host candidates still come from every policy-kept address; when the host
has no default-route address the hook falls back to today's behaviour
(all kept addresses may query the servers, bounded by the cap). This
selection applies to STUN's IPv4 host protocols; IPv6 still contributes
host candidates. The hooks read the active policy from a
``contextvars.ContextVar`` that each ``negotiate()`` sets for the duration
of its gathering (token reset in ``finally``), so concurrent negotiations
keep their own policies. When no policy is set in the current context
(e.g. some other aioice user in the process), the hooks behave exactly
like the originals: no filtering and aioice's own timeout. If aioice ever
gains an upstream address-filter parameter, this monkey-patching installer
should be replaced by that parameter.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import ctypes
import enum
import importlib
import ipaddress
import logging
import os
import socket
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Container, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal

__all__ = [
    "GATHER_TIMEOUT_S",
    "IFF_POINTOPOINT",
    "IF_TYPE_ETHERNET_CSMACD",
    "IF_TYPE_IEEE80211",
    "IF_TYPE_PROPVIRTUAL",
    "IF_TYPE_TUNNEL",
    "AddressInfo",
    "IceGatheringPolicy",
    "IceServer",
    "IfKind",
    "WindowsAdapterFacts",
    "apply_ice_gather_scope",
    "apply_ice_gathering_policy",
    "classify_linux_interface",
    "classify_macos_interface",
    "classify_windows_interface",
    "install_ice_gathering_policy",
    "parse_ice_servers",
]

#: Bound on waiting for STUN/TURN candidates under the gathering policy.
GATHER_TIMEOUT_S: Final = 1.5

#: ``IFF_POINTOPOINT`` — route-point flag: a tunnel/VPN interface on macOS.
IFF_POINTOPOINT: Final = 0x10

#: Ethernet (RFC 2863): a physical interface on Windows.
IF_TYPE_ETHERNET_CSMACD: Final = 6
#: Wi-Fi (RFC 2863): a physical interface on Windows.
IF_TYPE_IEEE80211: Final = 71
#: Tunnel (RFC 2863): a VPN/tunnel interface on Windows.
IF_TYPE_TUNNEL: Final = 131
#: Proprietary virtual (RFC 2863): treated as a tunnel on Windows.
IF_TYPE_PROPVIRTUAL: Final = 53
#: PPP (RFC 2863, ``IF_TYPE_PPP``): a VPN/tunnel interface on Windows.
IF_TYPE_PPP: Final = 23


class IfKind(enum.Enum):
    """What an interface is, as far as the gathering policy cares."""

    PHYSICAL = "physical"
    BRIDGE = "bridge"
    TUNNEL = "tunnel"
    UNKNOWN = "unknown"


@dataclass
class AddressInfo:
    """One local address plus the policy inputs derived for it."""

    ip: str
    ifname: str
    kind: IfKind = IfKind.UNKNOWN
    is_default_route: bool = False


@dataclass
class IceServer:
    """One STUN/TURN server entry from the offer POST body."""

    urls: list[str]
    username: str | None = None
    credential: str | None = None

    @classmethod
    def from_json(cls, value: object) -> IceServer:
        """Build an entry from a JSON-decoded object.

        Raises :class:`ValueError` on a non-dict entry, a missing/non-list/
        empty ``urls`` list, non-string URL entries, or non-string
        ``username``/``credential`` values.
        """
        if not isinstance(value, dict):
            raise ValueError(f"ice server entry must be an object: {value!r}")
        urls_raw: object = value.get("urls")
        if not isinstance(urls_raw, list) or not urls_raw:
            raise ValueError(f"ice server entry needs a non-empty urls list: {value!r}")
        for url in urls_raw:
            if not isinstance(url, str):
                raise ValueError(f"ice server urls entries must be strings: {value!r}")
        username: str | None = None
        raw_username: object = value.get("username")
        if raw_username is not None:
            if not isinstance(raw_username, str):
                raise ValueError(f"ice server username must be a string: {value!r}")
            username = raw_username
        credential: str | None = None
        raw_credential: object = value.get("credential")
        if raw_credential is not None:
            if not isinstance(raw_credential, str):
                raise ValueError(f"ice server credential must be a string: {value!r}")
            credential = raw_credential
        return cls(urls=list(urls_raw), username=username, credential=credential)


def parse_ice_servers(value: object) -> list[IceServer]:
    """Parse the ``ice_servers`` field of the offer POST body.

    ``None`` means the client sent nothing and yields ``[]``. A list yields
    one :class:`IceServer` per entry. Anything else raises
    :class:`ValueError`.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"ice_servers must be a list or null: {value!r}")
    return [IceServer.from_json(entry) for entry in value]


def classify_linux_interface(name: str, sysfs: Mapping[str, str | None]) -> IfKind:
    """Classify a Linux interface from ``/sys/class/net/<if>/`` entries.

    Only entry *presence* matters, except for ``type`` whose content is
    compared: ``type`` of ``65534`` is a tunnel device. Precedence is
    tunnel signals first, then bridge signals, then physical.
    """
    del name
    if "tun_flags" in sysfs or sysfs.get("type") == "65534":
        return IfKind.TUNNEL
    if "bridge" in sysfs or "brif" in sysfs:
        return IfKind.BRIDGE
    if "device" in sysfs:
        return IfKind.PHYSICAL
    return IfKind.UNKNOWN


def _is_macos_bridge_name(name: str) -> bool:
    """Whether ``name`` follows the Darwin bridge-interface convention.

    Bridge interfaces on macOS are named ``bridge<N>`` (see ``if_bridge(4)``);
    ``networksetup`` even lists ``bridge0`` ("Thunderbolt Bridge") as a
    hardware port, so the name has to win over the hardware-port list.
    """
    suffix = name.removeprefix("bridge")
    return suffix != name and suffix.isdigit()


def classify_macos_interface(
    name: str, iff_flags: int, hardware_ports: Container[str]
) -> IfKind:
    """Classify a macOS interface from flags, name, and hardware ports.

    A set ``IFF_POINTOPOINT`` bit means a tunnel/VPN interface; a
    ``bridge<N>`` name means a bridge (checked before the hardware-port
    list, which contains ``bridge0``); otherwise membership in the
    ``networksetup`` hardware-port list means physical.
    """
    if iff_flags & IFF_POINTOPOINT:
        return IfKind.TUNNEL
    if _is_macos_bridge_name(name):
        return IfKind.BRIDGE
    if name in hardware_ports:
        return IfKind.PHYSICAL
    return IfKind.UNKNOWN


@dataclass(frozen=True)
class WindowsAdapterFacts:
    """Typed input for :func:`classify_windows_interface`.

    Built by :func:`_enumerate_windows` from the two OS calls:
    ``GetAdaptersAddresses`` (``if_type``, ``oper_up``, ``friendly_name``)
    and ``GetIfEntry2`` (``hardware_interface``).
    """

    if_type: int
    hardware_interface: bool | None
    oper_up: bool
    friendly_name: str


def classify_windows_interface(facts: WindowsAdapterFacts) -> IfKind:
    """Classify a Windows interface from its adapter facts.

    The deciding signal is the general Windows rule
    ``MIB_IF_ROW2.InterfaceAndOperStatusFlags.HardwareInterface`` — not a
    host special case: USB-tethered and Wi-Fi adapters report hardware and
    are kept (physical), while Hyper-V/VMware virtual-switch ports and VPN
    adapters report non-hardware and are skipped (bridges) or tunnelled.
    ``hardware_interface`` is ``None`` when ``GetIfEntry2`` failed for the
    adapter. A hardware adapter is physical; tunnel/prop-virtual/PPP
    IfTypes (131/53/23) are tunnels even without the flag; a non-hardware
    adapter is a virtual-switch port (bridge) — Hyper-V/VMware virtual
    adapters report IfType 6 like real Ethernet. With no hardware signal
    the IfType alone decides, as before: 6/71 physical, 131/53/23 tunnel.
    ``oper_up``/``friendly_name`` travel with the facts for future rules;
    classification today does not read them.
    """
    if facts.hardware_interface is True:
        return IfKind.PHYSICAL
    if facts.if_type in (IF_TYPE_TUNNEL, IF_TYPE_PROPVIRTUAL, IF_TYPE_PPP):
        return IfKind.TUNNEL
    if facts.hardware_interface is False:
        return IfKind.BRIDGE
    if facts.if_type in (IF_TYPE_ETHERNET_CSMACD, IF_TYPE_IEEE80211):
        return IfKind.PHYSICAL
    return IfKind.UNKNOWN


def _is_link_local(ip: str) -> bool:
    """Whether ``ip`` is a link-local address (v4 ``169.254/16``/v6 ``fe80``).

    Unparseable strings are not link-local: they keep the pre-existing
    fail-open posture instead of being silently dropped.
    """
    try:
        return ipaddress.ip_address(ip).is_link_local
    except ValueError:
        return False


@dataclass
class IceGatheringPolicy:
    """Which local addresses may become host candidates.

    Default is host-only: tunnels are excluded unless ``include_vpn`` is
    set, bridges are always excluded, link-local addresses (RFC 3927
    ``169.254.0.0/16``, ``fe80::/10`` — never routable, e.g. APIPA
    Bluetooth/Wi-Fi-Direct/virtual-switch addresses) are always excluded,
    and physical/unclassifiable addresses are kept. The default route's
    addresses are always kept regardless of kind or link-locality, so a
    host whose only address is APIPA still keeps it. Selection preserves
    input order and deduplicates IPs.
    """

    include_vpn: bool = False

    def select(self, candidates: Sequence[AddressInfo]) -> list[str]:
        """Return the allowed IPs for ``candidates``, in order, deduped."""
        allowed: list[str] = []
        for candidate in candidates:
            if candidate.ip in allowed:
                continue
            if candidate.is_default_route:
                allowed.append(candidate.ip)
                continue
            if _is_link_local(candidate.ip):
                continue
            if candidate.kind is IfKind.TUNNEL and not self.include_vpn:
                continue
            if candidate.kind is IfKind.BRIDGE:
                continue
            allowed.append(candidate.ip)
        return allowed


def _adapter_addresses() -> list[tuple[str, list[str]]]:
    """List ``(ifname, [ip, ...])`` pairs via ``ifaddr`` (an aioice dependency).

    Falls back to ``socket.getaddrinfo`` when ``ifaddr`` is unavailable; the
    fallback cannot name the interface, so those addresses classify UNKNOWN
    (kept by the policy) unless they sit on a detected default route.
    """
    try:
        ifaddr: Any = importlib.import_module("ifaddr")
        pairs: list[tuple[str, list[str]]] = []
        for adapter in ifaddr.get_adapters():
            ips: list[str] = []
            for ip in adapter.ips:
                raw = ip.ip
                if isinstance(raw, str):
                    addr = raw
                elif isinstance(raw, tuple) and raw and isinstance(raw[0], str):
                    addr = raw[0]
                else:
                    continue
                if addr not in ips:
                    ips.append(addr)
            pairs.append((str(adapter.nice_name), ips))
        return pairs
    except Exception:
        return _fallback_addresses()


def _default_route_source_ip() -> str:
    """Source IP of the default route (a UDP connect sends no packets)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("8.8.8.8", 53))
            return str(probe.getsockname()[0])
    except OSError:
        return ""


def _fallback_addresses() -> list[tuple[str, list[str]]]:
    """Best-effort address list without ``ifaddr`` (all UNKNOWN kind).

    The host name may not resolve (a plain ``uv sync`` host without the
    webrtc extra), so the default-route source address is learned with the
    UDP-connect probe and loopback is always present: the list is never
    empty, and the peer still gets a host candidate.
    """
    ips: list[str] = []
    name = socket.gethostname()
    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(name, None):
            addr = info[4][0]
            if isinstance(addr, str) and addr not in ips:
                ips.append(addr)
    default_ip = _default_route_source_ip()
    if default_ip and default_ip not in ips:
        ips.insert(0, default_ip)
    if "127.0.0.1" not in ips:
        ips.append("127.0.0.1")
    return [(name, ips)]


def _read_sysfs_entries(ifname: str) -> dict[str, str | None]:
    """Read the classifying ``/sys/class/net/<if>/`` entries by presence."""
    entries: dict[str, str | None] = {}
    base = os.path.join("/sys/class/net", ifname)
    if not os.path.isdir(base):
        return entries
    for key in ("device", "type", "tun_flags", "bridge", "brif"):
        if os.path.lexists(os.path.join(base, key)):
            try:
                with open(os.path.join(base, key), encoding="utf-8") as handle:
                    entries[key] = handle.read().strip()
            except OSError:
                # Presence alone classifies everything but the "type"
                # content check; a value we cannot read degrades to that.
                entries[key] = None
    return entries


def _linux_default_route_ifnames() -> set[str]:
    """Interfaces holding the default route, from ``/proc/net/route``."""
    ifnames: set[str] = set()
    try:
        with open("/proc/net/route", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return ifnames
    for line in lines[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "00000000":
            ifnames.add(parts[0])
    return ifnames


def _enumerate_linux() -> list[AddressInfo]:
    """Enumerate local addresses with sysfs classification."""
    default_routes = _linux_default_route_ifnames()
    infos: list[AddressInfo] = []
    for ifname, ips in _adapter_addresses():
        kind = classify_linux_interface(ifname, _read_sysfs_entries(ifname))
        for ip in ips:
            infos.append(
                AddressInfo(
                    ip=ip,
                    ifname=ifname,
                    kind=kind,
                    is_default_route=ifname in default_routes,
                )
            )
    return infos


def _macos_hardware_ports() -> set[str]:
    """Interface names from ``networksetup -listallhardwareports``."""
    try:
        completed = subprocess.run(
            ["networksetup", "-listallhardwareports"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    ports: set[str] = set()
    for line in completed.stdout.splitlines():
        if line.startswith("Device: "):
            ports.add(line[len("Device: ") :].strip())
    return ports


def _macos_default_route_ifname() -> str:
    """Interface holding the default route, via ``route -n get default``."""
    try:
        completed = subprocess.run(
            ["route", "-n", "get", "default"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in completed.stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("interface:"):
            return stripped[len("interface:") :].strip()
    return ""


def _macos_iff_flags(ifname: str) -> int:
    """Interface flags via ``SIOCGIFFLAGS``; 0 when unreadable."""
    try:
        import fcntl  # noqa: PLC0415  # absent on Windows; lazy import

        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        with probe:
            request = struct.pack("16sH", ifname.encode("utf-8")[:15], 0)
            if sys.platform == "darwin":
                ioctl_code = 0xC0206911
            else:  # pragma: no cover - same helper on other Unixes
                ioctl_code = 0x8913
            response = fcntl.ioctl(probe.fileno(), ioctl_code, request)
            return int(struct.unpack("16sH", response[:18])[1])
    except (OSError, ImportError, struct.error):
        return 0


def _enumerate_macos() -> list[AddressInfo]:
    """Enumerate local addresses with POINTOPOINT/hardware-port signals."""
    ports = _macos_hardware_ports()
    default_route = _macos_default_route_ifname()
    infos: list[AddressInfo] = []
    for ifname, ips in _adapter_addresses():
        kind = classify_macos_interface(ifname, _macos_iff_flags(ifname), ports)
        for ip in ips:
            infos.append(
                AddressInfo(
                    ip=ip,
                    ifname=ifname,
                    kind=kind,
                    is_default_route=ifname == default_route,
                )
            )
    return infos


#: ``GetAdaptersAddresses`` family selector: all unicast-capable families.
_AF_UNSPEC: Final = 0
#: ``GetAdaptersAddresses`` flag: skip anycast addresses (all ``NULL``).
_GAA_FLAG_SKIP_ANYCAST: Final = 0x2
#: ``GetAdaptersAddresses`` flag: skip multicast addresses (all ``NULL``).
_GAA_FLAG_SKIP_MULTICAST: Final = 0x4
#: ``GetAdaptersAddresses`` flag: skip DNS server addresses (all ``NULL``).
_GAA_FLAG_SKIP_DNS_SERVER: Final = 0x8
#: ``GetAdaptersAddresses`` success status.
_NO_ERROR: Final = 0
#: ``GetAdaptersAddresses`` "grow the buffer and retry" status.
_ERROR_BUFFER_OVERFLOW: Final = 111
#: ``IF_OPER_STATUS`` value for an operational interface (``ifdef.h``).
_IF_OPER_STATUS_UP: Final = 1

#: ``MIB_IF_ROW2.InterfaceAndOperStatusFlags`` bit masks. MSVC assigns C
#: bitfields from the least-significant bit, so the first field declared in
#: ``netioapi.h`` (``HardwareInterface``) is bit 0; the order below follows
#: the ``MIB_IF_ROW2`` member docs on Microsoft Learn (``netioapi.h``).
_HARDWARE_INTERFACE_FLAG: Final = 0x01
_FILTER_INTERFACE_FLAG: Final = 0x02
_CONNECTOR_PRESENT_FLAG: Final = 0x04
_NOT_AUTHENTICATED_FLAG: Final = 0x08
_NOT_MEDIA_CONNECTED_FLAG: Final = 0x10
_PAUSED_FLAG: Final = 0x20
_LOW_POWER_FLAG: Final = 0x40
_END_POINT_INTERFACE_FLAG: Final = 0x80


class _WinSocketAddress(ctypes.Structure):
    """``SOCKET_ADDRESS``: pointer + length only (family read from bytes)."""

    _fields_ = [
        ("lpSockaddr", ctypes.c_void_p),
        ("iSockaddrLength", ctypes.c_int32),
    ]


class _WinSockaddrIn(ctypes.Structure):
    """``sockaddr_in`` (IPv4) — same layout ``ifaddr._shared`` decodes."""

    _fields_ = [
        ("sin_family", ctypes.c_uint16),
        ("sin_port", ctypes.c_uint16),
        ("sin_addr", ctypes.c_uint8 * 4),
        ("sin_zero", ctypes.c_uint8 * 8),
    ]


class _WinSockaddrIn6(ctypes.Structure):
    """``sockaddr_in6`` (IPv6) — same layout ``ifaddr._shared`` decodes."""

    _fields_ = [
        ("sin6_family", ctypes.c_uint16),
        ("sin6_port", ctypes.c_uint16),
        ("sin6_flowinfo", ctypes.c_uint32),
        ("sin6_addr", ctypes.c_uint8 * 16),
        ("sin6_scope_id", ctypes.c_uint32),
    ]


class _WinUnicastAddress(ctypes.Structure):
    """``IP_ADAPTER_UNICAST_ADDRESS`` prefix: only what the walk reads.

    ``Next`` is a void pointer (pointer-sized on 32- and 64-bit) to avoid a
    self-referential ``ctypes`` declaration; it is cast back on the walk.
    """

    _fields_ = [
        ("Length", ctypes.c_uint32),
        ("Flags", ctypes.c_uint32),
        ("Next", ctypes.c_void_p),
        ("Address", _WinSocketAddress),
    ]


class _WinAdapterAddresses(ctypes.Structure):
    """``IP_ADAPTER_ADDRESSES`` through ``InterfaceLuid``.

    Field order and sizes follow ``ifaddr._win32`` (an aioice dependency)
    for the XP prefix and ``iptypes.h`` after it; every integer uses an
    explicitly-sized ``ctypes`` type so the layout is correct on 64-bit and
    32-bit, and every unread pointer is a void pointer. ``ZoneIndices``
    through ``InterfaceLuid`` exist only to reach the LUID — the
    authoritative key for ``GetIfEntry2`` (``IfIndex``/``Ipv6IfIndex`` can
    differ per family, the LUID cannot).
    """

    _fields_ = [
        ("Length", ctypes.c_uint32),
        ("IfIndex", ctypes.c_uint32),
        ("Next", ctypes.c_void_p),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.POINTER(_WinUnicastAddress)),
        ("FirstAnycastAddress", ctypes.c_void_p),
        ("FirstMulticastAddress", ctypes.c_void_p),
        ("FirstDnsServerAddress", ctypes.c_void_p),
        ("DnsSuffix", ctypes.c_void_p),
        ("Description", ctypes.c_void_p),
        ("FriendlyName", ctypes.c_wchar_p),
        ("PhysicalAddress", ctypes.c_uint8 * 8),
        ("PhysicalAddressLength", ctypes.c_uint32),
        ("Flags", ctypes.c_uint32),
        ("Mtu", ctypes.c_uint32),
        ("IfType", ctypes.c_uint32),
        ("OperStatus", ctypes.c_int32),
        ("Ipv6IfIndex", ctypes.c_uint32),
        ("ZoneIndices", ctypes.c_uint32 * 16),
        ("FirstPrefix", ctypes.c_void_p),
        ("TransmitLinkSpeed", ctypes.c_uint64),
        ("ReceiveLinkSpeed", ctypes.c_uint64),
        ("FirstWinsServerAddress", ctypes.c_void_p),
        ("FirstGatewayAddress", ctypes.c_void_p),
        ("Ipv4Metric", ctypes.c_uint32),
        ("Ipv6Metric", ctypes.c_uint32),
        ("InterfaceLuid", ctypes.c_uint64),
    ]


class _MibIfRow2(ctypes.Structure):
    """Full ``MIB_IF_ROW2`` (``netioapi.h``).

    ``GetIfEntry2`` fills the whole row, so the declaration must span the
    whole struct — a prefix would leave the API writing past the buffer.
    Unread enums use ``c_uint32``: only their offsets matter here. String
    arrays use ``c_uint16`` (``WCHAR`` is 2 bytes on both 32- and 64-bit
    Windows) so the layout also computes correctly off Windows.
    """

    _fields_ = [
        ("InterfaceLuid", ctypes.c_uint64),
        ("InterfaceIndex", ctypes.c_uint32),
        ("InterfaceGuid", ctypes.c_uint8 * 16),
        ("Alias", ctypes.c_uint16 * 257),
        ("Description", ctypes.c_uint16 * 257),
        ("PhysicalAddressLength", ctypes.c_uint32),
        ("PhysicalAddress", ctypes.c_uint8 * 32),
        ("PermanentPhysicalAddress", ctypes.c_uint8 * 32),
        ("Mtu", ctypes.c_uint32),
        ("Type", ctypes.c_uint32),
        ("TunnelType", ctypes.c_uint32),
        ("MediaType", ctypes.c_uint32),
        ("PhysicalMediumType", ctypes.c_uint32),
        ("AccessType", ctypes.c_uint32),
        ("DirectionType", ctypes.c_uint32),
        ("InterfaceAndOperStatusFlags", ctypes.c_uint8),
        ("OperStatus", ctypes.c_int32),
        ("AdminStatus", ctypes.c_int32),
        ("MediaConnectState", ctypes.c_int32),
        ("NetworkGuid", ctypes.c_uint8 * 16),
        ("ConnectionType", ctypes.c_int32),
        ("TransmitLinkSpeed", ctypes.c_uint64),
        ("ReceiveLinkSpeed", ctypes.c_uint64),
        ("InOctets", ctypes.c_uint64),
        ("InUcastPkts", ctypes.c_uint64),
        ("InNUcastPkts", ctypes.c_uint64),
        ("InDiscards", ctypes.c_uint64),
        ("InErrors", ctypes.c_uint64),
        ("InUnknownProtos", ctypes.c_uint64),
        ("InUcastOctets", ctypes.c_uint64),
        ("InMulticastOctets", ctypes.c_uint64),
        ("InBroadcastOctets", ctypes.c_uint64),
        ("OutOctets", ctypes.c_uint64),
        ("OutUcastPkts", ctypes.c_uint64),
        ("OutNUcastPkts", ctypes.c_uint64),
        ("OutDiscards", ctypes.c_uint64),
        ("OutErrors", ctypes.c_uint64),
        ("OutUcastOctets", ctypes.c_uint64),
        ("OutMulticastOctets", ctypes.c_uint64),
        ("OutBroadcastOctets", ctypes.c_uint64),
        ("OutQLen", ctypes.c_uint64),
    ]


@dataclass
class _WindowsAdapter:
    """One adapter row from ``GetAdaptersAddresses``, decoded to values."""

    friendly_name: str
    if_type: int
    oper_status: int
    luid: int
    if_index: int
    ips: list[str]


def _load_iphlpapi() -> Any:
    """Load ``iphlpapi.dll`` with stdcall convention (32-bit safe).

    ``ctypes.WinDLL`` exists only on Windows, so it is resolved via
    ``getattr``: the module must import on every OS and mypy must stay
    clean where the attribute does not exist.
    """
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:  # pragma: no cover - non-Windows hosts never call
        raise OSError("Windows IP Helper API is available on win32 only")
    return win_dll("iphlpapi.dll")


def _windows_sockaddr_to_str(sockaddr: int | None) -> str | None:
    """Decode a ``SOCKADDR`` pointer to text via ``socket.inet_ntop``."""
    if not sockaddr:
        return None
    family = int(ctypes.cast(sockaddr, ctypes.POINTER(ctypes.c_uint16)).contents.value)
    if family == socket.AF_INET:
        sin = ctypes.cast(sockaddr, ctypes.POINTER(_WinSockaddrIn)).contents
        return socket.inet_ntop(socket.AF_INET, bytes(sin.sin_addr))
    if family == socket.AF_INET6:
        sin6 = ctypes.cast(sockaddr, ctypes.POINTER(_WinSockaddrIn6)).contents
        return socket.inet_ntop(socket.AF_INET6, bytes(sin6.sin6_addr))
    return None


def _windows_adapter_entries(iphlpapi: Any) -> list[_WindowsAdapter]:
    """Read every adapter via ``GetAdaptersAddresses`` (grow-and-retry).

    Raises on failure: the gathering hook treats a failed enumeration as
    "classify nothing" and keeps every address.
    """
    size = ctypes.c_uint32(15 * 1024)
    status = _ERROR_BUFFER_OVERFLOW
    buffer = ctypes.create_string_buffer(size.value)
    while status == _ERROR_BUFFER_OVERFLOW:
        buffer = ctypes.create_string_buffer(size.value)
        status = int(
            iphlpapi.GetAdaptersAddresses(
                _AF_UNSPEC,
                _GAA_FLAG_SKIP_ANYCAST
                | _GAA_FLAG_SKIP_MULTICAST
                | _GAA_FLAG_SKIP_DNS_SERVER,
                None,
                buffer,
                ctypes.byref(size),
            )
        )
    if status != _NO_ERROR:
        raise OSError(f"GetAdaptersAddresses failed with status {status}")
    entries: list[_WindowsAdapter] = []
    current: _WinAdapterAddresses | None = _WinAdapterAddresses.from_buffer(buffer)
    while current is not None:
        ips: list[str] = []
        unicast = current.FirstUnicastAddress
        while unicast:
            try:
                ip = _windows_sockaddr_to_str(unicast.contents.Address.lpSockaddr)
            except (OSError, ValueError):
                ip = None
            if ip is not None and ip not in ips:
                ips.append(ip)
            next_ptr = unicast.contents.Next
            unicast = (
                ctypes.cast(next_ptr, ctypes.POINTER(_WinUnicastAddress))
                if next_ptr
                else None
            )
        friendly = current.FriendlyName or ""
        if not friendly and current.AdapterName:
            friendly = current.AdapterName.decode("ascii", "replace")
        entries.append(
            _WindowsAdapter(
                friendly_name=friendly,
                if_type=int(current.IfType),
                oper_status=int(current.OperStatus),
                luid=int(current.InterfaceLuid),
                if_index=int(current.IfIndex),
                ips=ips,
            )
        )
        next_adapter = current.Next
        current = (
            ctypes.cast(next_adapter, ctypes.POINTER(_WinAdapterAddresses)).contents
            if next_adapter
            else None
        )
    return entries


def _windows_hardware_interface(iphlpapi: Any, luid: int, if_index: int) -> bool | None:
    """Read ``HardwareInterface`` for one adapter via ``GetIfEntry2``.

    Returns ``None`` when the query fails: that adapter degrades to
    IfType-only classification (kept by the policy).
    """
    row = _MibIfRow2()
    if luid:
        row.InterfaceLuid = luid
    elif if_index:
        row.InterfaceIndex = if_index
    else:
        return None
    try:
        status = int(iphlpapi.GetIfEntry2(ctypes.byref(row)))
    except Exception:
        return None
    if status != _NO_ERROR:
        return None
    return bool(int(row.InterfaceAndOperStatusFlags) & _HARDWARE_INTERFACE_FLAG)


def _enumerate_windows() -> list[AddressInfo]:
    """Enumerate local addresses with IfType + hardware-flag signals.

    ``GetAdaptersAddresses`` yields ``IfIndex``/``Ipv6IfIndex`` (or the
    LUID), ``FriendlyName``, ``OperStatus`` and unicast addresses; each Up
    adapter then gets a ``GetIfEntry2`` query for ``MIB_IF_ROW2.Type`` and
    ``InterfaceAndOperStatusFlags``. A failed per-adapter query degrades
    that adapter to IfType-only classification (kept); a failed whole
    enumeration propagates and the hook keeps every address.
    """
    iphlpapi = _load_iphlpapi()
    default_ip = _default_route_source_ip()
    infos: list[AddressInfo] = []
    for entry in _windows_adapter_entries(iphlpapi):
        oper_up = entry.oper_status == _IF_OPER_STATUS_UP
        if oper_up:
            hardware: bool | None = _windows_hardware_interface(
                iphlpapi, entry.luid, entry.if_index
            )
        else:
            hardware = None
        facts = WindowsAdapterFacts(
            if_type=entry.if_type,
            hardware_interface=hardware,
            oper_up=oper_up,
            friendly_name=entry.friendly_name,
        )
        kind = classify_windows_interface(facts)
        for ip in entry.ips:
            infos.append(
                AddressInfo(
                    ip=ip,
                    ifname=entry.friendly_name,
                    kind=kind,
                    is_default_route=bool(default_ip) and ip == default_ip,
                )
            )
    return infos


def _enumerate_local_addresses() -> list[AddressInfo]:
    """Enumerate local addresses with per-OS classification."""
    if sys.platform.startswith("linux"):
        return _enumerate_linux()
    if sys.platform == "darwin":
        return _enumerate_macos()
    if sys.platform == "win32":
        return _enumerate_windows()
    return [
        AddressInfo(ip=ip, ifname=ifname)
        for ifname, ips in _adapter_addresses()
        for ip in ips
    ]


#: The gathering policy for the current negotiation, or ``None`` outside
#: one. Each ``negotiate()`` sets its own policy for the duration of its
#: gathering; concurrent negotiations are separate tasks, so each keeps its
#: own value. ``None`` means "some other aioice user": the hooks behave
#: exactly like the originals.
_active_policy: contextvars.ContextVar[IceGatheringPolicy | None] = (
    contextvars.ContextVar("rigplane_ice_gathering_policy", default=None)
)

#: The live inner gather calls of the current negotiation, or ``None``
#: outside one. Each ``negotiate()`` publishes its session's set for the
#: duration of its gathering; the hook registers every shielded component
#: call it starts (removed on completion) so the session close can await
#: them before ``pc.close()``. ``None`` means "some other aioice user":
#: the hook awaits bare, exactly like the original (MOR-4671).
_active_gather_scope: contextvars.ContextVar[set[asyncio.Task[Any]] | None] = (
    contextvars.ContextVar("rigplane_ice_gather_scope", default=None)
)

#: Whether the aioice hooks are installed. Set once, never cleared: the
#: hooks are process-wide and stay installed for the process lifetime.
_installed: bool = False

TURN_RECOVERY_TIMEOUT_S: Final = 2.0
#: How long a relay keeps a channel binding (RFC 8656 section 12).
TURN_CHANNEL_LIFETIME_S: Final = 600.0
TURN_ALLOCATION_LOST: Final = "turn_allocation_lost"
TURN_CREDENTIALS_EXPIRED: Final = "turn_credentials_expired"
TurnFailureReason = Literal["turn_allocation_lost", "turn_credentials_expired"]
_TURN_AUTH_ERRORS: Final = (401, 438)
_TURN_LOSS_ERRORS: Final = (401, 437, 438)
_TURN_ALLOCATION_ATTR: Final = "_rigplane_allocation"


class TurnAllocationError(ConnectionError):
    def __init__(self, reason: TurnFailureReason) -> None:
        super().__init__(reason)
        self.reason = reason


class _TurnPeerRefused(Exception):
    pass


@dataclass
class _TurnAllocation:
    on_failure: Callable[[TurnFailureReason], None] | None
    connection: Any
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    sends: set[asyncio.Task[Any]] = field(default_factory=set)
    refused_peers: set[tuple[str, int]] = field(default_factory=set)
    logged_peer_failures: set[tuple[str, int]] = field(default_factory=set)
    connection_lost: asyncio.Event = field(default_factory=asyncio.Event)
    close_task: asyncio.Task[None] | None = None
    deadline: float = 0.0
    pending: int = 0
    #: When the relay drops what it granted: each peer's channel binding, and
    #: the allocation itself under ``None``.
    valid_until: dict[tuple[str, int] | None, float] = field(default_factory=dict)

    def renewal_deadline(self, peer: tuple[str, int] | None) -> float | None:
        """The end of a grant that can still be renewed; ``None`` without one."""
        end = self.valid_until.get(peer, 0.0)
        now = asyncio.get_running_loop().time()
        return end if end > now + TURN_RECOVERY_TIMEOUT_S else None


_turn_failure_handler: contextvars.ContextVar[
    Callable[[TurnFailureReason], None] | None
] = contextvars.ContextVar("rigplane_turn_failure_handler", default=None)
_turn_ice_connection: contextvars.ContextVar[Any | None] = contextvars.ContextVar(
    "rigplane_turn_ice_connection", default=None
)

logger = logging.getLogger(__name__)
_LOGGED_PAIR_ATTR: Final = "_rigplane_logged_pair"
_CANDIDATE_TYPES: Final = ("host", "srflx", "prflx", "relay")


def _nominated_pairs(connection: Any) -> Mapping[int, Any]:
    """Read aioice's selected pairs, for TURN recovery and diagnostics."""
    pairs: Mapping[int, Any] = connection._nominated
    return pairs


def _log_selected_pair(connection: Any) -> None:
    """Log the selected pair's candidate types once, and again when it changes."""
    with contextlib.suppress(Exception):
        pair = _nominated_pairs(connection).get(1)
        if pair is None or pair is getattr(connection, _LOGGED_PAIR_ATTR, None):
            return
        setattr(connection, _LOGGED_PAIR_ATTR, pair)
        kinds = [pair.local_candidate.type, pair.remote_candidate.type]
        # A candidate type comes from the peer's SDP: print known words only.
        local, remote = (k if k in _CANDIDATE_TYPES else "unknown" for k in kinds)
        logger.info("webrtc.ice.selected local=%s remote=%s", local, remote)


def _uses_turn_allocation(
    connection: Any, client: Any, peer: tuple[str, int] | None = None
) -> bool:
    """Check aioice's live pairs for this relay, optionally for a specific peer."""
    if connection is None:
        return False
    try:
        receiver = client.receiver
        return receiver is not None and any(
            pair.protocol is receiver
            and (
                pair.local_candidate.type == "relay"
                if peer is None
                else pair.remote_addr == peer
            )
            for pair in _nominated_pairs(connection).values()
        )
    except Exception:
        # If aioice's internal nomination state is unavailable, log only.
        return False


def _refresh_turn_auth(client: Any, turn: Any, response: Any) -> bool:
    """Apply a usable 401/438 challenge before retrying a TURN request once."""
    if response is None:
        return False
    error = response.attributes.get("ERROR-CODE", (0, ""))[0]
    if error not in _TURN_AUTH_ERRORS:
        return False
    nonce = response.attributes.get("NONCE")
    username = client.username
    password = client.password
    realm = client.realm
    if error == 401:
        realm = response.attributes.get("REALM", realm)
    if nonce is None or username is None or password is None or realm is None:
        return False
    client.nonce = nonce
    client.realm = realm
    client.integrity_key = turn.make_integrity_key(username, realm, password)
    return True


_GATHER_LOCK_ATTR: Final = "_rigplane_gather_lock"


def _gather_lock(connection: Any) -> asyncio.Lock:
    """Serialize temporary server settings on one aioice Connection."""
    lock = getattr(connection, _GATHER_LOCK_ATTR, None)
    if lock is None:
        lock = asyncio.Lock()
        setattr(connection, _GATHER_LOCK_ATTR, lock)
    return lock


def install_ice_gathering_policy() -> None:
    """Install Core's aioice hooks ONCE per process (idempotent).

    Patches ``aioice.ice.get_host_addresses`` to drop addresses excluded by
    the current context's policy and caps
    ``Connection.get_component_candidates``' STUN/TURN wait at
    ``GATHER_TIMEOUT_S`` so one unresponsive server cannot stall the answer
    past the candidate-wait bound. The component-candidates hook further gathers
    server-reflexive candidates from the default-route
    address(es) only (host candidates still from every kept address),
    falling back to all kept addresses when there is no default-route
    address. A successful relay ends the server wait early; pending tasks
    are cancelled and awaited before returning the completed candidates.
    ChannelBind and positive-lifetime Refresh share bounded TURN recovery; the
    renewal of a grant that is still valid has until the grant ends.
    TURN attempts and the selected candidate pair are logged.
    A second call changes nothing. The hooks stay installed:
    uninstalling around an ``await`` is what let two concurrent
    negotiations interleave patch/restore and leak one negotiation's
    patches over the other's. A no-op when the ``[webrtc]`` extra is
    missing (``negotiate()`` reports that itself).
    """
    global _installed
    if _installed:
        return
    try:
        aioice_ice: Any = importlib.import_module("aioice.ice")
        aioice_stun: Any = importlib.import_module("aioice.stun")
        aioice_turn: Any = importlib.import_module("aioice.turn")
    except ImportError:
        return
    original_addresses = aioice_ice.get_host_addresses
    original_component = aioice_ice.Connection.get_component_candidates
    original_reflexive = aioice_ice.server_reflexive_candidate
    original_relayed = aioice_ice.relayed_candidate
    original_check_complete = aioice_ice.Connection.check_complete
    original_connect = aioice_turn.TurnClientMixin.connect
    original_connection_lost = aioice_turn.TurnClientMixin.connection_lost
    original_delete = aioice_turn.TurnClientMixin.delete
    original_send_data = aioice_turn.TurnClientMixin.send_data
    original_turn_request = aioice_turn.TurnClientMixin.request_with_retry
    server_tasks: contextvars.ContextVar[
        tuple[dict[asyncio.Task[Any], asyncio.Task[Any]], float] | None
    ] = contextvars.ContextVar("rigplane_ice_server_tasks", default=None)

    def _filtered_host_addresses(
        use_ipv4: bool = True, use_ipv6: bool = True
    ) -> list[str]:
        addresses: list[str] = original_addresses(use_ipv4, use_ipv6)
        active = _active_policy.get()
        if active is None:
            return addresses
        try:
            infos = _enumerate_local_addresses()
        except Exception:
            return addresses
        allowed = set(active.select(infos))
        known = {info.ip for info in infos}
        # Addresses the enumerator did not see are kept: never drop an
        # address we could not classify.
        selected = [addr for addr in addresses if addr not in known or addr in allowed]
        if not selected:
            # The policy would leave NO host candidate (e.g. a container or VM
            # whose every interface is virtual and that has no default route):
            # an answer without candidates cannot connect at all, so fall back
            # to aioice's unfiltered list; the gather stays bounded by the cap.
            return addresses
        return selected

    async def _server_candidate(call: Any, *, relay: bool = False) -> Any:
        state = server_tasks.get()
        if state is None:
            return await call
        tasks, bound = state
        task = asyncio.current_task()
        assert task is not None
        query = asyncio.create_task(call)
        tasks[task] = query
        try:
            result = await asyncio.wait_for(asyncio.shield(query), timeout=bound)
        except (TimeoutError, asyncio.CancelledError):
            if query.done() and not query.cancelled():
                result = query.result()
            else:
                if not query.done():
                    query.cancel()
                # aioice reads task.exception() for every completed server query.
                raise TimeoutError("ICE server query stopped") from None
        if relay:
            for pending in tasks:
                if (
                    pending is not task
                    and not pending.done()
                    and not pending.cancelling()
                ):
                    pending.cancel()
        return result

    async def _reflexive_candidate(protocol: Any, stun_server: Any) -> Any:
        return await _server_candidate(original_reflexive(protocol, stun_server))

    async def _relayed_candidate(**kwargs: Any) -> Any:
        with contextlib.suppress(Exception):
            transport = "udp"
            if kwargs["turn_transport"] == "tcp":
                transport = "tls" if kwargs["turn_ssl"] else "tcp"
            port = int(kwargs["turn_server"][1])
            logger.info("webrtc.turn.allocate transport=%s port=%d", transport, port)
        return await _server_candidate(original_relayed(**kwargs), relay=True)

    def _check_complete(self: Any, pair: Any) -> None:
        original_check_complete(self, pair)
        _log_selected_pair(self)

    async def _await_component(call: Any) -> Any:
        """Await one bounded component call, tracked under the live scope.

        Inside a Core ``negotiate()`` the call runs shielded and stays
        registered in the scope until DONE: an outer cancellation (a close
        racing the gather) then lets the inner wait settle its STUN/TURN
        grandchildren instead of detaching them, and the session close
        awaits the registered calls before ``pc.close()`` so no retry
        timer fires on a closed transport (MOR-4671). Registration is
        removed by a done-callback, so a cancelled hook never loses a
        still-running call. Outside a scope the call is awaited bare,
        without scope tracking.
        """
        scope = _active_gather_scope.get()
        if scope is None:
            return await call

        def release_component(done: asyncio.Task[Any]) -> None:
            # The shield waiter may already be cancelled and close may still be
            # draining handler tasks. Retrieve the result before releasing ownership.
            if not done.cancelled():
                done.exception()
            scope.discard(done)

        inner: asyncio.Task[Any] = asyncio.ensure_future(call)
        scope.add(inner)
        inner.add_done_callback(release_component)
        return await asyncio.shield(inner)

    async def _bounded_component_candidates(
        self: Any, component: int, addresses: list[str], timeout: int = 5
    ) -> Any:
        # Both gather paths create the TURN client in a child task, which
        # inherits this connection along with the failure handler.
        token = _turn_ice_connection.set(self)
        try:
            if _active_policy.get() is None:
                return await original_component(
                    self, component, addresses, timeout=timeout
                )
            bound = min(float(timeout), GATHER_TIMEOUT_S)
            return await _await_component(
                _policy_component_candidates(self, component, addresses, bound)
            )
        finally:
            _turn_ice_connection.reset(token)

    async def _policy_component_candidates(
        self: Any, component: int, addresses: list[str], bound: float
    ) -> Any:
        operation = asyncio.create_task(
            _settled_component_candidates(self, component, addresses, bound)
        )
        cancelled = False
        while True:
            try:
                candidates = await asyncio.shield(operation)
                break
            except asyncio.CancelledError:
                if operation.cancelled():
                    raise
                cancelled = True
            except BaseException:
                if cancelled:
                    raise asyncio.CancelledError from None
                raise
        if cancelled:
            raise asyncio.CancelledError
        return candidates

    async def _settled_component_candidates(
        self: Any, component: int, addresses: list[str], bound: float
    ) -> Any:
        try:
            infos = _enumerate_local_addresses()
        except Exception:
            infos = []
        default_ips = {info.ip for info in infos if info.is_default_route}
        first = [addr for addr in addresses if addr in default_ips]
        rest = [addr for addr in addresses if addr not in default_ips]
        tasks: dict[asyncio.Task[Any], asyncio.Task[Any]] = {}
        token = server_tasks.set((tasks, bound))
        candidates: list[Any] = []
        try:
            if not first or not rest:
                # The server wrappers own the finite wait; aioice owns
                # registration of the results they hand back.
                candidates.extend(
                    await original_component(
                        self, component, addresses, timeout=float("inf")
                    )
                )
            else:
                async with _gather_lock(self):
                    candidates.extend(
                        await original_component(
                            self, component, first, timeout=float("inf")
                        )
                    )
                    saved = (self.stun_server, self.turn_server)
                    self.stun_server = None
                    self.turn_server = None
                    try:
                        candidates.extend(
                            await original_component(
                                self, component, rest, timeout=float("inf")
                            )
                        )
                    finally:
                        self.stun_server, self.turn_server = saved
        finally:
            for task in tasks:
                if not task.done() and not task.cancelling():
                    task.cancel()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
                for result in await asyncio.gather(
                    *tasks.values(), return_exceptions=True
                ):
                    if not isinstance(result, BaseException):
                        candidate, protocol = result
                        if protocol is not None and candidate not in candidates:
                            await protocol.close()
            finally:
                server_tasks.reset(token)
        return candidates

    async def _connect_turn(self: Any) -> Any:
        setattr(
            self,
            _TURN_ALLOCATION_ATTR,
            _TurnAllocation(_turn_failure_handler.get(), _turn_ice_connection.get()),
        )
        return await original_connect(self)

    def _turn_connection_lost(self: Any, exc: Exception | None) -> None:
        try:
            original_connection_lost(self, exc)
        finally:
            allocation: _TurnAllocation | None = getattr(
                self, _TURN_ALLOCATION_ATTR, None
            )
            if allocation is not None:
                allocation.connection_lost.set()

    def _renew_due_channel(
        client: Any, allocation: _TurnAllocation, peer: tuple[str, int]
    ) -> None:
        """Renew a valid binding beside the sends; aioice would hold them up."""
        channel = client.peer_to_channel.get(peer)
        if (
            channel is None
            or time.time() <= client.channel_refresh_at[channel]
            or allocation.renewal_deadline(peer) is None
        ):
            return
        due = client.channel_refresh_at[channel]
        client.channel_refresh_at[channel] = time.time() + client.channel_refresh_time

        async def renew() -> None:
            # The request itself reports a loss and closes the allocation.
            with contextlib.suppress(TurnAllocationError):
                try:
                    await client.channel_bind(channel, peer)
                except _TurnPeerRefused:
                    # No answer for a peer ICE does not use: the next send asks again.
                    client.channel_refresh_at[channel] = due

        task = asyncio.create_task(renew())
        allocation.sends.add(task)
        task.add_done_callback(allocation.sends.discard)

    async def _send_turn_data(self: Any, data: bytes, addr: tuple[str, int]) -> None:
        allocation: _TurnAllocation | None = getattr(self, _TURN_ALLOCATION_ATTR, None)
        if allocation is None:
            await original_send_data(self, data, addr)
            return
        if allocation.close_task is not None or addr in allocation.refused_peers:
            return
        _renew_due_channel(self, allocation, addr)
        task = asyncio.current_task()
        assert task is not None
        allocation.sends.add(task)
        try:
            await original_send_data(self, data, addr)
        except _TurnPeerRefused:
            pass
        finally:
            allocation.sends.discard(task)

    async def _finish_turn_close(
        client: Any, allocation: _TurnAllocation, deadline: float
    ) -> None:
        transport = client.transport
        # aioice waits to cancel queued sends until delete() returns. Cancel
        # and drain them first so a bind cannot hold the allocation lock.
        pending = set(allocation.sends)
        if client.refresh_task is not None:
            pending.add(client.refresh_task)
        for task in pending:
            task.cancel()
        try:
            await asyncio.gather(*pending, return_exceptions=True)
            async with allocation.lock:
                logger.info("webrtc.turn.allocation_delete")
                # At the deadline aioice can send the first deletion packet
                # before suspending. Only wait for the remaining budget.
                async with asyncio.timeout_at(deadline):
                    try:
                        await original_delete(client)
                    except OSError:
                        pass
                    # aioice starts the graceful close in delete() and peer
                    # teardown waits for the socket's connection_lost callback.
                    await allocation.connection_lost.wait()
        except TimeoutError:
            if not allocation.connection_lost.is_set():
                transport.abort()
        finally:
            if not transport.is_closing():
                transport.close()

    def _start_turn_close(
        client: Any, allocation: _TurnAllocation
    ) -> asyncio.Task[None]:
        if allocation.close_task is None:
            deadline = (
                allocation.deadline
                if allocation.pending
                else asyncio.get_running_loop().time() + TURN_RECOVERY_TIMEOUT_S
            )
            allocation.close_task = asyncio.create_task(
                _finish_turn_close(client, allocation, deadline)
            )
        return allocation.close_task

    async def _delete_turn(self: Any) -> None:
        allocation: _TurnAllocation | None = getattr(self, _TURN_ALLOCATION_ATTR, None)
        if allocation is None:
            await original_delete(self)
            return
        await asyncio.shield(_start_turn_close(self, allocation))

    async def _bounded_turn_request(
        client: Any,
        request: Any,
        allocation: _TurnAllocation,
        peer: tuple[str, int] | None,
        deadline: float,
    ) -> Any:
        if peer in allocation.refused_peers:
            raise _TurnPeerRefused
        now = asyncio.get_running_loop().time()
        connection = allocation.connection
        # ICE checks need a send budget even after waiting behind a silent peer.
        if (
            peer is not None
            and connection is not None
            and not _uses_turn_allocation(connection, client, peer)
        ):
            deadline = now + TURN_RECOVERY_TIMEOUT_S
        method = request.message_method.name
        failure: TurnFailureReason = TURN_ALLOCATION_LOST
        error_code = None
        retrying = False
        transient = False
        try:
            if now >= deadline:
                raise TimeoutError
            async with asyncio.timeout_at(deadline):
                try:
                    return await client.request(request)
                except aioice_stun.TransactionFailed as exc:
                    if not _refresh_turn_auth(client, aioice_turn, exc.response):
                        raise
                    logger.info(
                        "webrtc.turn.nonce_retry",
                        extra={"method": method, "error_code": exc.response.error_code},
                    )
                retrying = True
                request.transaction_id = aioice_turn.random_transaction_id()
                return await client.request(request)
        except aioice_stun.TransactionFailed as exc:
            error_code = exc.response.error_code
            if peer is None and error_code not in _TURN_LOSS_ERRORS:
                raise
        except (aioice_stun.TransactionError, OSError):
            transient = True

        if (
            peer is not None
            and error_code != 437
            and not _uses_turn_allocation(connection, client, peer)
        ):
            # Cache explicit refusals only, so ICE can retry a silent bind.
            if not transient:
                allocation.refused_peers.add(peer)
            waiters = client.peer_connect_waiters.get(peer)
            if waiters is not None:
                # aioice forwards the exception to every waiter, including cancelled ones.
                waiters[:] = [waiter for waiter in waiters if not waiter.done()]
            if peer not in allocation.logged_peer_failures:
                allocation.logged_peer_failures.add(peer)
                logger.warning(
                    "webrtc.turn.peer_refused method=%s error_code=%s",
                    method,
                    error_code,
                )
            raise _TurnPeerRefused from None
        if retrying and error_code == 401:
            failure = TURN_CREDENTIALS_EXPIRED

        if allocation.close_task is not None:
            # Two renewals can fail together; the first one reported the loss.
            raise asyncio.CancelledError
        logger.warning(
            "webrtc.turn.allocation_lost method=%s error_code=%s",
            method,
            error_code,
            extra={"reason": failure, "method": method, "error_code": error_code},
        )
        _start_turn_close(client, allocation)
        if allocation.on_failure is not None and _uses_turn_allocation(
            connection, client
        ):
            allocation.on_failure(failure)
        if request.message_method == aioice_stun.Method.REFRESH:
            # Stock refresh() closes the socket on a transaction error.
            # Leave it open for the single deletion owner.
            raise asyncio.CancelledError
        raise TurnAllocationError(failure)

    async def _turn_request_with_recovery(self: Any, request: Any) -> Any:
        allocation: _TurnAllocation | None = getattr(self, _TURN_ALLOCATION_ATTR, None)
        method = request.message_method
        lifetime = request.attributes.get("LIFETIME")
        if allocation is None or not (
            method == aioice_stun.Method.CHANNEL_BIND or lifetime
        ):
            return await original_turn_request(self, request)

        started = asyncio.get_running_loop().time()
        peer = request.attributes.get("XOR-PEER-ADDRESS")
        if method == aioice_stun.Method.ALLOCATE:
            result = await original_turn_request(self, request)
        elif (renewal_deadline := allocation.renewal_deadline(peer)) is not None:
            # A late answer costs nothing while the old grant lasts (MOR-7092),
            # and nothing else has to wait for it: no shared budget, no lock.
            if allocation.close_task is not None:
                raise asyncio.CancelledError
            result = await _bounded_turn_request(
                self, request, allocation, peer, renewal_deadline
            )
        else:
            if not allocation.pending:
                allocation.deadline = started + TURN_RECOVERY_TIMEOUT_S
            allocation.pending += 1
            try:
                async with allocation.lock:
                    if allocation.close_task is not None:
                        raise asyncio.CancelledError
                    result = await _bounded_turn_request(
                        self, request, allocation, peer, allocation.deadline
                    )
            finally:
                allocation.pending -= 1
        granted = (
            TURN_CHANNEL_LIFETIME_S
            if peer is not None
            else result[0].attributes.get("LIFETIME", 0)
        )
        allocation.valid_until[peer] = started + granted
        return result

    aioice_ice.get_host_addresses = _filtered_host_addresses
    aioice_ice.Connection.get_component_candidates = _bounded_component_candidates
    aioice_ice.server_reflexive_candidate = _reflexive_candidate
    aioice_ice.relayed_candidate = _relayed_candidate
    aioice_ice.Connection.check_complete = _check_complete
    aioice_turn.TurnClientMixin.connect = _connect_turn
    aioice_turn.TurnClientMixin.connection_lost = _turn_connection_lost
    aioice_turn.TurnClientMixin.delete = _delete_turn
    aioice_turn.TurnClientMixin.send_data = _send_turn_data
    aioice_turn.TurnClientMixin.request_with_retry = _turn_request_with_recovery
    _installed = True


@contextlib.contextmanager
def apply_ice_gathering_policy(
    policy: IceGatheringPolicy | None = None,
    *,
    on_turn_failure: Callable[[TurnFailureReason], None] | None = None,
) -> Iterator[None]:
    """Set the gathering policy and optional TURN failure handler for this peer."""
    token = _active_policy.set(policy if policy is not None else IceGatheringPolicy())
    turn_token = _turn_failure_handler.set(on_turn_failure)
    try:
        yield
    finally:
        _turn_failure_handler.reset(turn_token)
        _active_policy.reset(token)


@contextlib.contextmanager
def apply_ice_gather_scope(
    inflight: set[asyncio.Task[Any]],
) -> Iterator[None]:
    """Publish the live-gather set for the current negotiation (MOR-4671).

    Each ``negotiate()`` publishes its session's set for the duration of
    its gathering; the hook registers every shielded component call there
    (removed on completion) so the session close can await them before
    ``pc.close()``. Only the matching ``negotiate()`` task sees the value;
    concurrent negotiations keep their own.
    """
    token = _active_gather_scope.set(inflight)
    try:
        yield
    finally:
        _active_gather_scope.reset(token)
