"""What the shared code asks of a TV kind. Each kind is one module ending in a `DEVICE`; see web/DEVICES.md."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from beamos_web.tv import TvConfig, TvNeedsPairing, TvUnreachable

NAME_MAX = 40
_ID = re.compile(r"[A-Za-z0-9:._-]{4,80}")


@dataclass(frozen=True)
class Found:
    kind: str
    host: str
    name: str = ""
    possible: bool = False  # looks like this kind but could be something else
    listed: bool = True  # False: a Cast device without a screen, only used to recognise saved TVs
    device_id: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class PairStep:
    """One pairing on the TV. The protocol name is in the browser API, so it is unique across kinds."""

    protocol: str
    approval: bool = False  # the viewer chooses Allow on the TV; False: types the TV's PIN in the page
    code: bool = False  # the PIN is a code of our own app: the session reads it, and a wrong one can be typed again
    ttl: float | None = None  # seconds the TV waits; None: the server's PIN limit
    next: str | None = None  # protocol of the step that follows


class Device:
    """One TV kind. Fields and defaults here describe a TV that is neither added nor paired."""

    kind: str
    label: str

    # TVs file, in the order written. An optional field is written only when set, and `kind` only when required.
    required: tuple[str, ...] = ("id", "name", "host", "kind")
    optional: tuple[str, ...] = ()
    replaces: str | None = None  # a saved TV of that kind can switch to this one at the same address
    credential: str | None = None  # the saved field without which the TV can't play

    # How a TV gets into the list: `pairing` steps, or for a kind without a key, one call to its controller's identify.
    pairing: tuple[PairStep, ...] = ()
    add_timeout: float | None = None  # seconds for identify; None: this kind is paired, not added

    # The player is opened while the stream still starts and shows the "Starting stream" screen until then.
    # False: this kind opens it only when the stream is ready.
    early_launch = True

    # True: "asleep" can also mean that our app is closed, which a pause does, so a resume may wake the TV too.
    resume_wakes = False

    # True: waking opens our app over whatever is on the screen, so only a person may ask for it, not a start that had to wait.
    wake_interrupts = False

    messages: Mapping[str, str] = {}  # texts that differ during a pairing, by error code
    cast_messages: Mapping[str, str] = {}  # cast error texts only this kind can cause, by error code

    # Optional controller methods this kind has: use_relay, restored, nobody_asks, needs_pairing, serial, identify, close.
    # Listed, not looked up on the controller. serial and identify get only an address, so one kind may have each.
    hooks: tuple[str, ...] = ()

    # Finding TVs. `probe` is a plain function: kinds that name the same one share its single request per address.
    ports: tuple[int, ...] = ()  # every port `probe` may try
    probe: Callable[..., Any]
    compare_ids = True  # False: the status check already proves which TV answers, so ids are only learned
    search_unpaired = False  # a TV that refuses our key may be another device at an old address: search for it

    def controller(self, state_dir: str | None) -> Any:
        raise NotImplementedError

    async def match(self, net: Any, host: str, replies: Mapping[Any, Any], saved: bool, slots: Any) -> Found | None:
        """This kind's reading of one address, from every probe's reply. saved: a TV of this kind is in the list."""
        raise NotImplementedError

    async def read_id(self, net: Any, host: str, slots: asyncio.Semaphore) -> str | None:
        """The id of the TV of this kind at the address; None when there is none."""
        raise NotImplementedError

    def repair(self, saved: TvConfig) -> str:
        """The protocol that pairs a saved TV again."""
        return self.pairing[0].protocol

    def paired(self, entry: Mapping[str, Any], protocol: str, identifier: str, credentials: str,
               saved: TvConfig | None) -> TvConfig | None:
        """The TV to save after a PIN step; None when the TV it belongs to is gone from the list."""
        raise NotImplementedError

    def keyless(self, entry: Mapping[str, Any]) -> TvConfig:
        """A TV with no secret in the TVs file."""
        return TvConfig(id=entry["id"], name=entry["name"], host=entry["host"], identifier="", credentials="",
                        kind=self.kind)

    async def diagnose(self, tv: TvConfig, wait: float, controller_factory: Any, state_dir: str | None) -> int:
        controller = controller_factory() if controller_factory else self.controller(state_dir)
        try:
            check = await controller.check(tv)
        except TvNeedsPairing:
            print("needs pairing: the TV no longer accepts our key. Pair it again from Beamos settings.")
            return 2
        except TvUnreachable as exc:
            print(f"connected: no ({exc})")
            return 2
        print("connected: yes")
        print(f"power: {check.power}")
        print(f"classified: {check.state.value}")
        return 0


def clean_name(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = "".join(c for c in " ".join(value.split()) if c.isprintable())
    return text.strip()[:NAME_MAX].strip()


def clean_id(value: object) -> str | None:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        return None
    value = value.lower()
    return None if value == "unknown" else value
