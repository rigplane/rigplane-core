"""Receive-only TS-2000 wire facade over the in-process rigctld handler."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from ..backends.yaesu_cat.parser import CatCommandParser, format_command
from .contract import ClientSession, RigctldCommand, RigctldResponse  # noqa: TID251

Dispatch = Callable[[RigctldCommand], Awaitable[RigctldResponse]]
_FREQUENCIES = {head: CatCommandParser(head + "{freq:011d};") for head in ("FA", "FB")}
_MODES = {
    "1": "LSB",
    "2": "USB",
    "3": "CW",
    "4": "FM",
    "5": "AM",
    "6": "RTTY",
    "7": "CWR",
    "9": "RTTYR",
}
_MODE_CODES = {mode: code for code, mode in _MODES.items()}
_MODE_CODES.update({"PKTLSB": "1", "PKTUSB": "2", "PKTRTTY": "6"})


def _value(response: RigctldResponse) -> str:
    if not response.ok or not response.values:
        raise ValueError("unavailable state")
    return response.values[0]


class Ts2000Protocol:
    """One connection's local VFO view; only the explicit allowlist dispatches."""

    separator = b";"

    def __init__(self) -> None:
        self._vfo = "0"

    @staticmethod
    def parse_line(raw: bytes, session: ClientSession) -> RigctldCommand:
        text = raw.decode("ascii")
        head, payload = text[:2], text[2:]
        valid = (
            (head in ("IF", "AG") and payload == ("0" if head == "AG" else ""))
            or (head == "FR" and payload in ("", "0", "1"))
            or (head == "AI" and payload in ("", "0"))
            or (head == "MD" and (not payload or payload in _MODES))
            or (head in _FREQUENCIES and not payload)
        )
        if head in _FREQUENCIES and payload:
            freq = _FREQUENCIES[head].parse(text + ";")["freq"]
            valid = freq > 0
        if not valid:
            raise ValueError("unsupported TS-2000 command")
        return RigctldCommand(
            short_cmd=head,
            long_cmd="ts2000_" + head.lower(),
            args=(payload,) if payload else (),
            is_set=bool(payload) and head in ("FA", "FB", "MD"),
        )

    async def _frequency(self, head: str, dispatch: Dispatch) -> int:
        response = await dispatch(
            RigctldCommand(head, "get_freq", vfo_arg="VFOA" if head == "FA" else "VFOB")
        )
        # Unreadable FB returns ?; here. Check with the real logger; use FA
        # under the FB label instead if that error causes stalls/reconnects.
        freq = int(_value(response))
        if not 0 < freq < 100_000_000_000:
            raise ValueError("unavailable frequency")
        return freq

    async def execute(self, cmd: RigctldCommand, dispatch: Dispatch) -> RigctldResponse:
        head = cmd.short_cmd
        payload = cmd.args[0] if cmd.args else ""
        vfo = "VFOB" if self._vfo == "1" else "VFOA"
        out = ""
        if head == "FR":
            if payload:
                self._vfo = payload
            else:
                out = f"FR{self._vfo};"
        elif head == "AI":
            out = "" if payload else "AI0;"
        elif head == "AG":
            out = "AG0000;"
        elif head in _FREQUENCIES:
            if payload:
                return await dispatch(
                    RigctldCommand(
                        head,
                        "set_freq",
                        (str(int(payload)),),
                        True,
                        "VFOA" if head == "FA" else "VFOB",
                    )
                )
            out = format_command(
                _FREQUENCIES[head].template, freq=await self._frequency(head, dispatch)
            )
        elif head == "MD" and payload:
            return await dispatch(
                RigctldCommand(head, "set_mode", (_MODES[payload],), True, vfo)
            )
        else:
            mode = _MODE_CODES[
                _value(await dispatch(RigctldCommand(head, "get_mode", vfo_arg=vfo)))
            ]
            if head == "MD":
                out = f"MD{mode};"
            else:
                freq = await self._frequency(
                    "FB" if self._vfo == "1" else "FA", dispatch
                )
                ptt = _value(await dispatch(RigctldCommand(head, "get_observed_ptt")))
                if ptt not in ("0", "1"):
                    raise ValueError("unavailable PTT")
                out = format_command("IF{freq:011d};", freq=freq)[:-1]
                out += f"    +0000000000{ptt}{mode}{self._vfo}000000;"
        return RigctldResponse(values=[out])

    @staticmethod
    def format_error(error: object) -> bytes:
        return b"?;"

    @staticmethod
    def format_response(
        cmd: RigctldCommand, response: RigctldResponse, session: ClientSession
    ) -> bytes:
        if not response.ok:
            return b"?;"
        return b"" if cmd.is_set else "".join(response.values).encode("ascii")
