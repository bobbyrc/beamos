"""The shared TV types: the saved TV, its state and playback readings, the errors, and what a controller must offer."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol


@dataclass(frozen=True)
class TvConfig:
    id: str
    name: str
    host: str
    identifier: str
    credentials: str = field(repr=False)
    # Set only when mDNS discovery can't reach the TV (e.g. across VLANs); None means scan.
    companion_port: int | None = None
    kind: str = "appletv"
    # AirPlay (video playback) credentials; None until the Apple TV has been paired for AirPlay.
    airplay_credentials: str | None = field(default=None, repr=False)


class TvState(str, Enum):
    IDLE = "idle"
    BUSY = "busy"
    ASLEEP = "asleep"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class TvCheck:
    state: TvState
    power: str  # "on" | "off" | "unknown"
    flags: int | None  # last _iMC media-control flags pushed, None if none arrived


@dataclass(frozen=True)
class Playback:
    """One reading of the cast's player on a TV.
    state: "playing" | "buffering" | "paused" | "stopped" | "error" | "gone"
      playing   - the player says it is playing (position may still be stuck: the policy checks)
      buffering - loading/buffering/waiting: not advancing
      paused    - the viewer paused it: never treated as a stall
      stopped   - the viewer ended it or another app/media took over: the cast ends, never replayed
      error     - the player failed or reached the end of a live stream: heal
      dropped   - the player is open but the TV threw our video away: replay at once, it never resumes by itself (Roku)
      gone      - our player session no longer exists (Apple TV connection dropped, or nothing of ours plays): reconnect
    position: seconds into the media, None when the device doesn't report it
    events: receiver signal NAMES seen since the last reading (never URLs or values), for logs"""

    state: str
    position: float | None = None
    events: tuple[str, ...] = ()


class TvUnreachable(Exception):
    """Scan found nothing, connect failed or timed out."""


class TvCommandFailed(Exception):
    """Wake or launch raised."""


class TvNeedsPairing(TvUnreachable):
    """The TV no longer accepts our key."""


class AirPlayRefused(TvCommandFailed):
    """The TV refused our AirPlay key."""


class TvWakeRefused(TvCommandFailed):
    """The TV is asleep, refused the wake command, and AirPlay did not wake it either."""


class TvAppClosed(TvCommandFailed):
    """The Beamos app on the TV is closed and did not open."""


class PairError(Exception):
    """A pairing step failed; the message never contains secrets."""


class KeyUnavailable(PairError):
    """The server cannot read or save its own ADB key."""

    def __init__(self) -> None:
        super().__init__("The server cannot read or save its own ADB key.")


class ApprovalError(PairError):
    """The TV did not accept the pairing; `code` says why."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


class PairingSession(Protocol):
    identifier: str

    async def finish(self, pin: str) -> str:
        """Return Companion credentials; raises pair.PairError."""
        ...

    async def close(self) -> None:
        """Idempotent, never raises."""
        ...


class TvController(Protocol):
    async def check(self, tv: TvConfig) -> TvCheck: ...
    async def wake(self, tv: TvConfig) -> None: ...
    async def launch_if_idle(self, tv: TvConfig, playlist: str) -> TvCheck: ...
    async def home(self, tv: TvConfig) -> None: ...
    # True: the TV stays on a screen our cast left behind; False: it doesn't; None: nothing to say
    async def end(self, tv: TvConfig) -> bool | None: ...
    async def start_pairing(self, host: str, protocol: str) -> PairingSession: ...
    async def playback(self, tv: TvConfig, playlist: str) -> Playback: ...
    async def replay(self, tv: TvConfig, playlist: str) -> None: ...
    async def close(self) -> None: ...
    async def identify(self, host: str) -> str: ...
