"""Reusable fake external Hamlib ``rigctld`` TCP simulator for tests."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from rigplane.rigctld.contract import HamlibError

_GET_FREQ = {"f", r"\get_freq"}
_SET_FREQ = {"F", r"\set_freq"}
_GET_MODE = {"m", r"\get_mode"}
_SET_MODE = {"M", r"\set_mode"}
_GET_PTT = {"t", r"\get_ptt"}
_SET_PTT = {"T", r"\set_ptt"}
_GET_VFO = {"v", r"\get_vfo"}
_SET_VFO = {"V", r"\set_vfo"}
_GET_INFO = {r"\get_info"}
_DUMP_STATE = {r"\dump_state"}
_DUMP_STATE_EXTENDED = {r"+\dump_state"}
_GET_LEVEL = {"l", r"\get_level"}
_SET_LEVEL = {"L", r"\set_level"}
_GET_FUNC = {"u", r"\get_func"}
_SET_FUNC = {"U", r"\set_func"}
_QUIT = {"q", r"\quit"}


@dataclass(slots=True)
class FakeRigctldState:
    """Mutable radio state exposed through fake ``rigctld`` commands."""

    frequency_hz: int = 14_074_000
    # Frequencies the radio refuses while the daemon still answers
    # ``RPRT 0`` and the radio keeps the old one (FTX-1 with Hamlib 4.7.2,
    # measured 2026-12-22, MOR-6250).
    silently_refused_hz: frozenset[int] = frozenset()
    mode: str = "USB"
    passband_hz: int = 2400
    ptt: int = 0
    vfo: str = "VFOA"
    info: str = "Fake rigctld"
    # The modes ``M ?`` names, in the daemon's order. The default is what
    # rigctld 4.7.2 answered for its ``dummy`` rig (measured 2026-12):
    # one line of names closed by the ``RPRT 0`` that ends every
    # set-command reply. Read-only, here as on the real daemon: the query
    # changes nothing.
    modes: tuple[str, ...] = (
        "AM",
        "CW",
        "USB",
        "LSB",
        "RTTY",
        "FM",
        "WFM",
        "CWR",
        "RTTYR",
    )
    # Hamlib model number reported as line 2 of ``\dump_state``. ``None``
    # keeps the historical behavior for the plain form: the endpoint
    # refuses the command. The extended ``+\dump_state`` form is always
    # answered the way the real daemon answers it -- the block carrying
    # the state's preamp values, under the dummy model number when no
    # model was configured -- so the client reads its list from it.
    dump_state_model_id: int | None = None
    # Protocol version reported as line 1 of the generated ``\dump_state``
    # block (MOR-6232: older daemons report ``"0"`` with the same fields).
    dump_state_version: str = "1"
    # Raw ``\dump_state`` reply bytes replayed verbatim (for example recorded
    # from a real rigctld). Takes precedence over ``dump_state_model_id``.
    dump_state_raw: bytes | None = None
    # Preamp dB values the generated ``\dump_state`` block advertises, in
    # daemon order (MOR-6232). The legacy two-step shape; per-model realism
    # comes from ``dump_state_raw`` fixtures, never from this default.
    preamp_db_values: tuple[int, ...] = (10, 20)
    # The attenuator list behind it (MOR-3879).
    attenuator_db_values: tuple[int, ...] = (6, 12, 18)
    # MOR-6177: the has_get_level / has_set_level mask lines of the
    # generated block. The defaults are the dummy rig's recorded masks
    # (``tests/fixtures/rigctld_dump_state_1_4_7_2.txt``), which list
    # STRENGTH, SWR, RFPOWER_METER and RFPOWER for both directions.
    dump_state_get_level: str = "0xfffffffff7ffffff"
    dump_state_set_level: str = "0xfffeff7083ffffff"
    # The has_get_func / has_set_func mask lines of the generated block.
    # The defaults are the dummy rig's recorded masks (all funcs, NB and
    # NR among them); a test that needs a daemon listing no funcs states
    # "0x0" here (MOR-6177).
    dump_state_get_func: str = "0xffffffffffffffff"
    dump_state_set_func: str = "0xffffffffffffffff"
    rf_gain: float = 0.5
    af: float = 0.3
    preamp_db: int = 0
    att_db: int = 0
    nb: int = 0
    nr: int = 0
    # MOR-6177 meter levels: STRENGTH is dB relative to S9, RFPOWER_METER
    # and RFPOWER are 0.0..1.0, SWR is a ratio -- Hamlib's own units.
    strength_db: int = -40
    power_meter: float = 0.5
    swr: float = 1.2
    rfpower: float = 0.5


@dataclass(slots=True)
class FakeRigctldBehavior:
    """Scriptable edge-case behavior for the fake simulator.

    Keys in the command collections may be either the first command token
    (``"f"``) or the complete stripped command line (``"F 7050000"``).
    """

    response_delay: float = 0.0
    command_delays: dict[str, float] = field(default_factory=dict)
    disconnect_commands: set[str] = field(default_factory=set)
    malformed_responses: dict[str, bytes] = field(default_factory=dict)
    unsupported_commands: set[str] = field(default_factory=set)
    # Accept the command and never answer it, keeping the connection: a
    # rigctld busy with its rig (silent ``t`` after a restart).
    silent_commands: set[str] = field(default_factory=set)
    # Reply bytes to send, then close the connection: a server that dies
    # part-way through its reply.
    partial_replies: dict[str, bytes] = field(default_factory=dict)
    extra_lines: dict[str, bytes] = field(default_factory=dict)
    # Send an ``extra_lines`` line as its own write, this long before the
    # reply behind it: a reply split across TCP segments (a bridge, a slow link).
    extra_line_gap_s: float | None = None
    # Repeat the last requested frequency before returning the radio's value.
    frequency_echo_s: float = 0.0


class FakeRigctldServer:
    """Small asyncio TCP server that speaks the Hamlib ``rigctld`` wire shape."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        state: FakeRigctldState | None = None,
        behavior: FakeRigctldBehavior | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.host = host
        self._port_hint = port
        self.state = state or FakeRigctldState()
        self.behavior = behavior or FakeRigctldBehavior()
        self._clock = clock
        self._frequency_echo: tuple[int, float] | None = None
        self.commands_seen: list[str] = []
        self._server: asyncio.AbstractServer | None = None
        self._stopping = False
        self._tasks: set[asyncio.Task[None]] = set()
        self._writers: set[asyncio.StreamWriter] = set()

    @property
    def port(self) -> int:
        return self.address[1]

    @property
    def address(self) -> tuple[str, int]:
        if self._server is None or self._server.sockets is None:
            raise RuntimeError("fake rigctld server is not started")
        host, port = self._server.sockets[0].getsockname()[:2]
        return str(host), int(port)

    async def __aenter__(self) -> FakeRigctldServer:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: object,
        exc: object,
        tb: object,
    ) -> None:
        await self.stop()

    async def start(self) -> None:
        if self._server is not None:
            return
        self._stopping = False
        self._server = await asyncio.start_server(
            self._handle_client,
            self.host,
            self._port_hint,
        )

    async def stop(self) -> None:
        self._stopping = True
        server = self._server
        if self._server is not None:
            self._server.close()
            self._server = None

        writers = list(self._writers)
        for writer in writers:
            _abort_writer(writer)

        current_task = asyncio.current_task()
        tasks = [task for task in self._tasks if task is not current_task]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        for writer in writers:
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=0.1)
            except (OSError, TimeoutError):
                pass
        self._writers.clear()

        if server is not None:
            try:
                await asyncio.wait_for(server.wait_closed(), timeout=0.1)
            except TimeoutError:
                pass

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        self._writers.add(writer)
        try:
            while True:
                raw_line = await reader.readline()
                if raw_line == b"":
                    break

                line = raw_line.decode("ascii", errors="replace").strip()
                if not line:
                    continue

                self.commands_seen.append(line)
                key = _command_key(line)

                if _matches(self.behavior.disconnect_commands, line, key):
                    break

                if _matches(self.behavior.silent_commands, line, key):
                    continue

                delay = _lookup_delay(self.behavior, line, key)
                if delay > 0:
                    await asyncio.sleep(delay)

                malformed = _lookup(self.behavior.malformed_responses, line, key)
                if malformed is not None:
                    await _write_response(writer, malformed)
                    continue

                partial = _lookup(self.behavior.partial_replies, line, key)
                if partial is not None:
                    await _write_response(writer, partial)
                    break

                if _matches(self.behavior.unsupported_commands, line, key):
                    await _write_response(writer, _error(HamlibError.ENIMPL))
                    continue

                if key in _QUIT:
                    break

                # Real rigctld flushes a command's whole reply at once, so a
                # stray line and the RPRT behind it leave in one write; two
                # writes let a slow loopback split them across reads.
                extra = _lookup(self.behavior.extra_lines, line, key) or b""
                gap = self.behavior.extra_line_gap_s
                if extra and gap is not None:
                    await _write_response(writer, extra)
                    await asyncio.sleep(gap)
                    extra = b""
                await _write_response(writer, extra + self._response_for(line, key))
        except (ConnectionError, OSError):
            pass
        finally:
            if task is not None:
                self._tasks.discard(task)
            self._writers.discard(writer)
            if self._stopping:
                _abort_writer(writer)
                return
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    def _response_for(self, line: str, key: str) -> bytes:
        tokens = line.split()

        if key in _GET_FREQ:
            if self._frequency_echo is not None:
                frequency_hz, expires_at = self._frequency_echo
                if self._clock() < expires_at:
                    return f"{frequency_hz}\n".encode("ascii")
                self._frequency_echo = None
            return f"{self.state.frequency_hz}\n".encode("ascii")
        if key in _SET_FREQ:
            if len(tokens) != 2:
                return _error(HamlibError.EINVAL)
            try:
                frequency_hz = int(tokens[1])
            except ValueError:
                return _error(HamlibError.EINVAL)
            if frequency_hz not in self.state.silently_refused_hz:
                self.state.frequency_hz = frequency_hz
            if self.behavior.frequency_echo_s > 0:
                self._frequency_echo = (
                    frequency_hz,
                    self._clock() + self.behavior.frequency_echo_s,
                )
            return _ok()

        if key in _GET_MODE:
            return f"{self.state.mode}\n{self.state.passband_hz}\n".encode("ascii")
        if key in _SET_MODE:
            if tokens[1:] == ["?"]:
                return _mode_list(self.state.modes)
            # Like real rigctld, `M` takes exactly the mode and the
            # passband: a bare `M <mode>` never answers (the daemon waits
            # for the passband), so it must never succeed here either.
            # Answer EINVAL instead of hanging: the failure is loud either
            # way. A fourth token is rejected too: silently dropping it
            # could hide a shifted reply on a real daemon.
            if len(tokens) != 3:
                return _error(HamlibError.EINVAL)
            try:
                passband_hz = int(tokens[2])
            except ValueError:
                return _error(HamlibError.EINVAL)
            self.state.mode = tokens[1].upper()
            # -1 is RIG_PASSBAND_NOCHANGE: the passband is kept.
            if passband_hz != -1:
                self.state.passband_hz = passband_hz
            return _ok()

        if key in _GET_PTT:
            return f"{self.state.ptt}\n".encode("ascii")
        if key in _SET_PTT:
            if len(tokens) != 2 or tokens[1] not in {"0", "1"}:
                return _error(HamlibError.EINVAL)
            self.state.ptt = int(tokens[1])
            return _ok()

        if key in _GET_VFO:
            return f"{self.state.vfo}\n".encode("ascii")
        if key in _SET_VFO:
            if len(tokens) != 2:
                return _error(HamlibError.EINVAL)
            self.state.vfo = tokens[1].upper()
            return _ok()

        if key in _GET_LEVEL:
            return self._get_level(tokens)
        if key in _SET_LEVEL:
            return self._set_level(tokens)
        if key in _GET_FUNC:
            return self._get_func(tokens)
        if key in _SET_FUNC:
            return self._set_func(tokens)

        if key in _GET_INFO:
            return f"{self.state.info}\n".encode("ascii")

        if key in _DUMP_STATE or key in _DUMP_STATE_EXTENDED:
            if self.state.dump_state_raw is not None:
                block = self.state.dump_state_raw
            else:
                model_id = self.state.dump_state_model_id
                if model_id is None and key not in _DUMP_STATE_EXTENDED:
                    return _error(HamlibError.ENIMPL)
                block = _dump_state_block(
                    model_id if model_id is not None else 1,
                    self.state.preamp_db_values,
                    self.state.attenuator_db_values,
                    version=self.state.dump_state_version,
                    get_level=self.state.dump_state_get_level,
                    set_level=self.state.dump_state_set_level,
                    get_func=self.state.dump_state_get_func,
                    set_func=self.state.dump_state_set_func,
                )
            if key in _DUMP_STATE_EXTENDED:
                # Extended response mode: the daemon echoes
                # ``dump_state:``, then the block, closed by ``RPRT 0``.
                if not block.endswith(b"\n"):
                    block += b"\n"
                return b"dump_state:\n" + block + _ok()
            return block

        return _error(HamlibError.ENIMPL)

    def _get_level(self, tokens: list[str]) -> bytes:
        if len(tokens) != 2:
            return _error(HamlibError.EINVAL)
        name = tokens[1].upper()
        if name == "RF":
            return f"{self.state.rf_gain:.3f}\n".encode("ascii")
        if name == "AF":
            return f"{self.state.af:.3f}\n".encode("ascii")
        if name == "PREAMP":
            return f"{self.state.preamp_db}\n".encode("ascii")
        if name == "ATT":
            return f"{self.state.att_db}\n".encode("ascii")
        if name == "STRENGTH":
            return f"{self.state.strength_db}\n".encode("ascii")
        if name == "RFPOWER_METER":
            return f"{self.state.power_meter:.3f}\n".encode("ascii")
        if name == "SWR":
            return f"{self.state.swr:.2f}\n".encode("ascii")
        if name == "RFPOWER":
            return f"{self.state.rfpower:.3f}\n".encode("ascii")
        return _error(HamlibError.ENIMPL)

    def _set_level(self, tokens: list[str]) -> bytes:
        if len(tokens) != 3:
            return _error(HamlibError.EINVAL)
        name = tokens[1].upper()
        try:
            if name == "RF":
                self.state.rf_gain = float(tokens[2])
                return _ok()
            if name == "AF":
                self.state.af = float(tokens[2])
                return _ok()
            if name == "PREAMP":
                self.state.preamp_db = int(tokens[2])
                return _ok()
            if name == "ATT":
                self.state.att_db = int(tokens[2])
                return _ok()
            if name == "RFPOWER":
                self.state.rfpower = float(tokens[2])
                return _ok()
        except ValueError:
            return _error(HamlibError.EINVAL)
        return _error(HamlibError.ENIMPL)

    def _get_func(self, tokens: list[str]) -> bytes:
        if len(tokens) != 2:
            return _error(HamlibError.EINVAL)
        name = tokens[1].upper()
        if name == "NB":
            return f"{self.state.nb}\n".encode("ascii")
        if name == "NR":
            return f"{self.state.nr}\n".encode("ascii")
        return _error(HamlibError.ENIMPL)

    def _set_func(self, tokens: list[str]) -> bytes:
        if len(tokens) != 3 or tokens[2] not in {"0", "1"}:
            return _error(HamlibError.EINVAL)
        name = tokens[1].upper()
        if name == "NB":
            self.state.nb = int(tokens[2])
            return _ok()
        if name == "NR":
            self.state.nr = int(tokens[2])
            return _ok()
        return _error(HamlibError.ENIMPL)


def _mode_list(modes: tuple[str, ...]) -> bytes:
    """A ``M ?`` reply: the names on one line, then the ``RPRT 0`` status."""
    return (" ".join(modes) + "\n").encode("ascii") + _ok()


def _dump_state_block(
    model_id: int,
    preamp_db_values: tuple[int, ...] = (10, 20),
    attenuator_db_values: tuple[int, ...] = (6, 12, 18),
    version: str = "1",
    get_level: str = "0xfffffffff7ffffff",
    set_level: str = "0xfffeff7083ffffff",
    get_func: str = "0xffffffffffffffff",
    set_func: str = "0xffffffffffffffff",
) -> bytes:
    """Structural ``\\dump_state`` reply shape (Hamlib 4.6/4.7 ``rigctld``).

    The sections mirror the real format the client parses: one RX range,
    one TX range, one tuning step, one filter, the four scalar lines,
    then the preamp line carrying *preamp_db_values* (``"0"`` when empty)
    ahead of the attenuator line (*attenuator_db_values*), closed by the six mask lines. The probe
    still reads only the first two (protocol version, model number).
    """
    preamp_line = " ".join(str(value) for value in preamp_db_values)
    attenuator_line = " ".join(str(value) for value in attenuator_db_values)
    lines = [
        version,
        str(model_id),
        "0",
        "150000.000000 1500000000.000000 0x1ff -1 -1 0x17e00007 0x1f",
        "0 0 0 0 0 0 0",
        "150000.000000 1500000000.000000 0x1ff 5000 100000 0x17e00007 0x1f",
        "0 0 0 0 0 0 0",
        "0x1ff 1",
        "0 0",
        "0x1ff 2400",
        "0 0",
        "9990",
        "9990",
        "10000",
        "0",
        f"{preamp_line} " if preamp_line else "0",
        f"{attenuator_line} ",
        get_func,
        set_func,
        get_level,
        set_level,
        "0xffffffffffffffff",
        "0xffffffffffffffbf",
    ]
    return ("\n".join(lines) + "\n").encode("ascii")


def _command_key(line: str) -> str:
    return line.split(maxsplit=1)[0]


def _matches(candidates: set[str], line: str, key: str) -> bool:
    return line in candidates or key in candidates


def _lookup(mapping: dict[str, bytes], line: str, key: str) -> bytes | None:
    if line in mapping:
        return mapping[line]
    return mapping.get(key)


def _lookup_delay(behavior: FakeRigctldBehavior, line: str, key: str) -> float:
    if line in behavior.command_delays:
        return behavior.command_delays[line]
    return behavior.command_delays.get(key, behavior.response_delay)


async def _write_response(writer: asyncio.StreamWriter, response: bytes) -> None:
    if writer.is_closing():
        return
    writer.write(response)
    await writer.drain()


def _abort_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    writer.transport.abort()


def _ok() -> bytes:
    return _error(HamlibError.OK)


def _error(code: int | HamlibError) -> bytes:
    return f"RPRT {int(code)}\n".encode("ascii")
