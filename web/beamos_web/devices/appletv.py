"""Apple TV control: Companion for power/busy/wake/home, AirPlay for playback (pyatv 0.18.0 pinned)."""

from __future__ import annotations

import asyncio
import dataclasses
import ipaddress
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import pyatv
from pyatv.conf import AppleTV, ManualService
from pyatv.const import PowerState, Protocol as PyatvProtocol
from pyatv.protocols.companion import MediaControlFlags
from pyatv.protocols.companion.api import CompanionAPI

from beamos_web.devices import pairing
from beamos_web.devices.airplay import PYATV_ERRORS, AirPlayController, AirPlayDevice
from beamos_web.devices.base import Found, PairStep, clean_id, clean_name
from beamos_web.tv import PairingSession, TvCheck, TvCommandFailed, TvConfig, TvState, TvUnreachable

log = logging.getLogger("beamos_web")

_PLAY_PAUSE = MediaControlFlags.Play | MediaControlFlags.Pause

# Media-control flags last pushed per TV host, and one waiter per host for the next push.
_IMC_EVENTS: dict[str, int] = {}
_IMC_WAITERS: dict[str, asyncio.Event] = {}

if not getattr(CompanionAPI.event_received, "_beamos_wrapped", False):
    _original_event_received = CompanionAPI.event_received

    def _recording_event_received(self: Any, event_name: str, data: Any) -> None:
        _original_event_received(self, event_name, data)
        try:
            if event_name == "_iMC" and isinstance(data, dict) and isinstance(data.get("_mcF"), int):
                address = str(self.core.config.address)
                _IMC_EVENTS[address] = int(data["_mcF"])
                waiter = _IMC_WAITERS.get(address)
                if waiter is not None:
                    waiter.set()
        except Exception:  # recording must never break pyatv's event dispatch
            pass

    _recording_event_received._beamos_wrapped = True  # type: ignore[attr-defined]
    CompanionAPI.event_received = _recording_event_received  # type: ignore[method-assign]


def classify(power: str, flags: int | None) -> TvState:
    if power == "off":
        if flags is None or not flags & _PLAY_PAUSE:
            return TvState.ASLEEP
        return TvState.UNKNOWN
    if power == "on":
        if flags is None:
            return TvState.UNKNOWN
        if flags & _PLAY_PAUSE:
            return TvState.BUSY
        return TvState.IDLE
    return TvState.UNKNOWN


class PyatvController(AirPlayController):
    def __init__(
        self,
        flag_wait: float = 3.0,
        connect_timeout: float = 10.0,
        wake_wait: float = 10.0,
        play_wait: float = 15.0,
    ) -> None:
        super().__init__(connect_timeout, play_wait)
        self._flag_wait = flag_wait
        self._wake_wait = wake_wait
        self._locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def _session(self, tv: TvConfig) -> AsyncIterator[Any]:
        lock = self._locks.setdefault(tv.id, asyncio.Lock())
        async with lock:
            _IMC_EVENTS.pop(tv.host, None)
            _IMC_WAITERS[tv.host] = asyncio.Event()
            atv = None
            try:
                loop = asyncio.get_running_loop()
                try:
                    if tv.companion_port is not None:
                        # Discovery fails across VLANs, so build the config the scan would have found.
                        conf = AppleTV(ipaddress.ip_address(tv.host), tv.name)
                        conf.add_service(
                            ManualService(tv.identifier, PyatvProtocol.Companion, tv.companion_port, {})
                        )
                    else:
                        confs = await asyncio.wait_for(
                            pyatv.scan(
                                loop,
                                hosts=[tv.host],
                                identifier=tv.identifier,
                                protocol=PyatvProtocol.Companion,
                                timeout=5,
                            ),
                            self._connect_timeout,
                        )
                        if not confs:
                            raise TvUnreachable("scan found nothing")
                        conf = confs[0]
                    if not conf.set_credentials(PyatvProtocol.Companion, tv.credentials):
                        raise TvUnreachable("no companion service")
                    atv = await asyncio.wait_for(pyatv.connect(conf, loop), self._connect_timeout)
                except (*PYATV_ERRORS, OSError, asyncio.TimeoutError):
                    raise TvUnreachable("connect failed") from None
                yield atv
            finally:
                if atv is not None:
                    await asyncio.gather(*atv.close(), return_exceptions=True)
                _IMC_WAITERS.pop(tv.host, None)

    async def _read(self, tv: TvConfig, atv: Any) -> TvCheck:
        waiter = _IMC_WAITERS.get(tv.host)
        if waiter is not None:
            try:
                await asyncio.wait_for(waiter.wait(), self._flag_wait)
            except asyncio.TimeoutError:
                pass
        flags = _IMC_EVENTS.get(tv.host)
        try:
            state = atv.power.power_state
        except Exception:
            state = None
        power = {PowerState.On: "on", PowerState.Off: "off"}.get(state, "unknown")
        return TvCheck(classify(power, flags), power, flags)

    @staticmethod
    def _log(tv: TvConfig, check: TvCheck) -> None:
        flags = "none" if check.flags is None else check.flags
        log.info("tv=%s state=%s power=%s flags=%s", tv.id, check.state.value, check.power, flags)

    async def check(self, tv: TvConfig) -> TvCheck:
        async with self._session(tv) as atv:
            check = await self._read(tv, atv)
        self._log(tv, check)
        return check

    async def wake(self, tv: TvConfig) -> None:
        async with self._session(tv) as atv:
            try:
                await asyncio.wait_for(atv.power.turn_on(), 15)
            except Exception:
                raise TvCommandFailed("wake failed") from None
            # Companion cannot await the new state, so poll the power state pushed on this connection.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self._wake_wait
            while not self._power_is_on(atv):
                if loop.time() >= deadline:
                    raise TvCommandFailed("wake failed")
                await asyncio.sleep(0.25)

    @staticmethod
    def _power_is_on(atv: Any) -> bool:
        try:
            return atv.power.power_state == PowerState.On
        except Exception:
            return False

    async def launch_if_idle(self, tv: TvConfig, playlist: str) -> TvCheck:
        if not tv.airplay_credentials:
            raise TvCommandFailed("needs airplay pairing")
        async with self._session(tv) as atv:
            check = await self._read(tv, atv)
            self._log(tv, check)
            if check.state is TvState.IDLE:
                # A companion_port TV is on another network segment where a scan finds nothing: go straight to /info.
                await self._start_play(tv, playlist, scan=tv.companion_port is None)
            return check

    async def home(self, tv: TvConfig) -> None:
        await self._stop_play(tv.id)
        async with self._session(tv) as atv:
            try:
                await asyncio.wait_for(atv.remote_control.home(), 10)
            except Exception:
                raise TvCommandFailed("home failed") from None
            log.info("tv=%s home", tv.id)

    async def start_pairing(self, host: str, protocol: str) -> PairingSession:
        return await pairing.begin(host, protocol)


def _flag_names(flags: int) -> str:
    names = [
        m.name
        for m in MediaControlFlags
        if m.value and m.value & (m.value - 1) == 0 and flags & m.value
    ]
    return ", ".join(names) if names else "none"


def _is_appletv(info: Any) -> bool:
    return info is not None and info["model"].startswith("AppleTV")


class AppleTv(AirPlayDevice):
    kind = "appletv"
    label = "Apple TV"
    required = ("id", "name", "host", "identifier", "credentials")
    optional = ("companion_port", "kind", "airplay_credentials")
    pairing = (PairStep("companion", next="airplay"), PairStep("airplay"))
    compare_ids = False  # its status check connects with its pairing keys, which only that TV accepts

    def controller(self, state_dir: str | None) -> PyatvController:
        return PyatvController()

    async def match(self, net, host, replies, saved, slots) -> Found | None:
        info = replies[self.probe]
        if not _is_appletv(info):
            return None
        return Found(self.kind, host, name=clean_name(info.get("name")) or self.label,
                     device_id=clean_id(info.get("deviceID")))

    async def read_id(self, net, host, slots) -> str | None:
        info = await self.probe(net, host, net.connect_timeout, slots)
        return clean_id(info.get("deviceID")) if _is_appletv(info) else None

    def repair(self, saved: TvConfig) -> str:
        return "airplay" if saved.credentials and not saved.airplay_credentials else "companion"

    def paired(self, entry, protocol, identifier, credentials, saved) -> TvConfig | None:
        if protocol == "airplay":
            return None if saved is None else dataclasses.replace(saved, airplay_credentials=credentials)
        same_host = saved is not None and saved.host == entry["host"]
        return TvConfig(
            id=entry["id"], name=entry["name"], host=entry["host"], identifier=identifier,
            credentials=credentials, companion_port=entry.get("companion_port"),
            airplay_credentials=saved.airplay_credentials if same_host else None,
        )

    async def diagnose(self, tv, wait, controller_factory, state_dir) -> int:
        controller = (controller_factory or PyatvController)(flag_wait=wait)
        try:
            check = await controller.check(tv)
        except TvUnreachable as exc:
            print(f"connected: no ({exc})")
            return 2
        print("connected: yes")
        print(f"power: {check.power}")
        if check.flags is None:
            print(f"media-control flags event: not received within {wait:g} s")
        else:
            print("media-control flags event: received")
            print(f"flags: 0x{check.flags:x} ({_flag_names(check.flags)})")
        print(f"classified: {check.state.value}")
        if check.state is TvState.UNKNOWN and check.flags is None and check.power == "on":
            print("No flags event arrived: an awake TV will be refused until this is understood.")
        return 0


DEVICE = AppleTv()
