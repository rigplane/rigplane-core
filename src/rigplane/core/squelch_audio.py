"""Profile and state contracts for audio that follows the radio's squelch."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import ClassVar, Literal, Protocol, TypedDict


@dataclass(frozen=True, slots=True)
class SquelchAudioMenu:
    get_command: str
    set_command: str
    menu_path: str


@dataclass(frozen=True, slots=True)
class RadioSettingSquelchAudio:
    kind: ClassVar[Literal["radio_setting"]] = "radio_setting"
    outputs: Mapping[str, SquelchAudioMenu]
    network_output: Literal["lan", "wlan"]


@dataclass(frozen=True, slots=True)
class SoftwareSquelchAudio:
    kind: ClassVar[Literal["software_gate"]] = "software_gate"


SquelchAudio = RadioSettingSquelchAudio | SoftwareSquelchAudio
SquelchAudioRefusal = Literal[
    "unavailable", "stale_connection", "write_failed", "read_failed", "not_confirmed"
]


class SquelchAudioStatus(TypedDict):
    mode: Literal["radio_setting"]
    outputFollowsSquelch: bool | None
    menuPath: str


class SquelchAudioEnableResult(TypedDict):
    refusal: SquelchAudioRefusal | None


class SquelchAudioControl(Protocol):
    def squelch_audio_status(self) -> SquelchAudioStatus | None: ...

    async def enable_squelch_audio(
        self, *, is_current: Callable[[], bool] | None = None
    ) -> SquelchAudioRefusal | None: ...
