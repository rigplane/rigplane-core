"""Read-only USB, tty and ALSA sysfs records for USB captures."""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import re
import time
from typing import Any, Literal

from ._usb_reader_failure import UsbReaderFailure


@dataclass(frozen=True, slots=True)
class RawLinux:
    usb_devices: tuple[dict[str, Any], ...] = ()
    serial_devices: tuple[dict[str, Any], ...] = ()
    audio_devices: tuple[dict[str, Any], ...] = ()
    asound_cards: str | None = None
    unavailable: tuple[UsbReaderFailure, ...] = ()

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "usb_devices": list(self.usb_devices),
            "serial_devices": list(self.serial_devices),
            "audio_devices": list(self.audio_devices),
            "asound_cards": self.asound_cards,
            "unavailable": list(self.unavailable),
        }


def _read_asound_cards() -> str:
    return Path("/proc/asound/cards").read_text(encoding="utf-8")


_ALSA_OPEN_STATE = re.compile(
    r"^state\s*:\s*(OPEN|SETUP|PREPARED|RUNNING|XRUN|DRAINING|PAUSED|SUSPENDED)\s*$"
)


def alsa_direction_held(
    row: dict[str, Any],
    flow: Literal["capture", "render"],
    *,
    sysfs_root: str = "/sys",
    proc_root: str = "/proc",
) -> bool | None:
    """Whether one direction of the ALSA card a tree sound row names is held now.

    ``True`` held, ``False`` free, ``None`` unknown (MOR-6256). A substream
    is open when its status's first line reads a recognised open state
    (``state: RUNNING`` ...), free when it reads ``closed``; anything else
    (empty, an error text) is unknown. Held = every ``sub*/status`` file is
    open; a missing or unreadable file is ``None``. A card THIS process
    holds is not held: one of ``/proc/self/fd/*`` then links to the
    direction's ``/dev/snd/pcmC<N>D0c|p`` (the kernel's ``owner_pid`` is a
    thread id and the opening thread may have ended, so it proves
    nothing); ``/proc/self/fd`` unreadable is ``None``. The card number
    may be stale (the USB tree is cached for minutes): when
    ``/sys/class/sound/card<N>/device`` no longer resolves to the row's
    path the answer is ``None``. Read at the moment of the failure;
    nothing is stored in :class:`RawLinux` or the snapshot.
    """
    try:
        number = int(str(row.get("device", "")).removeprefix("card"))
        root = Path(sysfs_root)
        node = (root / "class/sound" / f"card{number}" / "device").resolve(strict=True)
        if "/sys/" + node.relative_to(root.resolve()).as_posix() != row.get("path"):
            return None
        suffix = "p" if flow == "render" else "c"
        pcm = Path(proc_root) / f"asound/card{number}/pcm0{suffix}"
        texts = [s.read_text(encoding="utf-8") for s in sorted(pcm.glob("sub*/status"))]
        fds = (Path(proc_root) / "self/fd").iterdir()
        own = {entry.readlink() for entry in fds if entry.is_symlink()}
    except Exception:
        return None
    if Path(f"/dev/snd/pcmC{number}D0{suffix}") in own:
        return False

    def open_(text: str) -> bool | None:
        first = text.split("\n", 1)[0].strip()
        match = _ALSA_OPEN_STATE.match(first)
        return False if first == "closed" else True if match else None

    states = {open_(text) for text in texts}
    return None if not states or None in states else all(states)


def read_raw_linux(sysfs_root: str = "/sys", timeout_s: float = 5.0) -> RawLinux:
    unavailable: list[UsbReaderFailure] = []
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        return RawLinux(unavailable=({"part": "linux", "reason": "invalid timeout"},))
    deadline = time.monotonic() + timeout_s
    root = Path(sysfs_root)
    usb: dict[Path, dict[str, Any]] = {}
    interfaces: dict[Path, dict[str, Any]] = {}

    def check_time() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("capture deadline expired")

    def fail(part: str, exc: Exception) -> None:
        unavailable.append({"part": f"linux:{part}", "reason": type(exc).__name__})

    def public(path: Path) -> str:
        return "/sys/" + path.relative_to(root).as_posix()

    def read(path: Path, *, optional: bool = False) -> str | None:
        check_time()
        try:
            return path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            if optional:
                return None
            raise

    def entries(path: Path, part: str) -> list[Path]:
        try:
            check_time()
            return sorted(path.iterdir())
        except Exception as exc:
            fail(part, exc)
            return []

    try:
        root = root.resolve(strict=True)
        for entry in entries(root / "bus/usb/devices", "usb"):
            try:
                check_time()
                node = entry.resolve(strict=True)
                public(node)
                if ":" in entry.name:
                    interfaces[node] = {
                        "path": public(node),
                        "interface_class": read(node / "bInterfaceClass"),
                    }
                else:
                    fields = {
                        "devpath": "devpath",
                        "busnum": "busnum",
                        "vendor_id": "idVendor",
                        "product_id": "idProduct",
                        "product": "product",
                        "manufacturer": "manufacturer",
                        "serial_number": "serial",
                        "device_class": "bDeviceClass",
                    }
                    usb[node] = {
                        "path": public(node),
                        **{
                            field: read(
                                node / attr,
                                optional=field
                                in {"product", "manufacturer", "serial_number"},
                            )
                            for field, attr in fields.items()
                        },
                    }
            except Exception as exc:
                fail("usb", exc)
    except Exception as exc:
        fail("usb", exc)
    for node, row in usb.items():
        row["parent"] = next((public(p) for p in node.parents if p in usb), None)
        row["interfaces"] = [v for p, v in interfaces.items() if p.parent == node]
        row["is_hub"] = row["device_class"] == "09" or any(
            v["interface_class"] == "09" for v in row["interfaces"]
        )
    cards = None
    try:
        check_time()
        cards = _read_asound_cards()
    except Exception as exc:
        fail("asound", exc)
    names = {
        int(n): name
        for n, name in re.findall(
            r"^\s*(\d+)\s+\[[^\]]*\]\s*:\s*[^\n]*? - ([^\n]+)",
            cards or "",
            re.MULTILINE,
        )
    }
    devices: dict[str, list[dict[str, Any]]] = {"tty": [], "sound": []}
    for kind in devices:
        class_entries = entries(root / "class" / kind, kind)
        for entry in class_entries:
            if kind == "sound" and not re.fullmatch(r"card\d+", entry.name):
                continue
            try:
                check_time()
                try:
                    (entry / "device").lstat()
                except FileNotFoundError:
                    continue
                node = (entry / "device").resolve(strict=True)
                chain = (node, *node.parents)
                row = {
                    "device": f"/dev/{entry.name}" if kind == "tty" else entry.name,
                    "path": public(node),
                    "usb_device": next((public(p) for p in chain if p in usb), None),
                    "usb_interface": next(
                        (public(p) for p in chain if p in interfaces), None
                    ),
                }
                if kind == "sound":
                    row["id"] = read(entry / "id", optional=True)
                    row["name"] = names.get(int(entry.name[4:]))
                    # The card's own directions, there whoever holds the device (MOR-6241).
                    row["pcm"] = sorted(
                        pcm.name
                        for pcm in class_entries
                        if re.fullmatch(rf"pcmC{entry.name[4:]}D0[cp]", pcm.name)
                    )
                devices[kind].append(row)
            except Exception as exc:
                fail(kind, exc)
    return RawLinux(
        tuple(usb.values()),
        tuple(devices["tty"]),
        tuple(devices["sound"]),
        cards,
        tuple(unavailable),
    )
