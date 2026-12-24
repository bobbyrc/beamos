"""Roku control: AirPlay for playback (the session code is shared with Apple TV) and ECP, HTTP on port 8060, for power
and what is on screen. ECP needs no key. In its default "limited" mode only the two queries used here answer; key
presses are refused with 403, so nothing may depend on them."""

import asyncio
import dataclasses
import logging
import xml.etree.ElementTree as ET
from typing import Any

import aiohttp

from beamos_web.devices import airplay, pairing
from beamos_web.devices.airplay import AirPlayController, AirPlayDevice
from beamos_web.devices.base import Found, PairStep, clean_id, clean_name
from beamos_web.tv import (
    AirPlayRefused,
    PairError,
    Playback,
    TvCheck,
    TvCommandFailed,
    TvConfig,
    TvNeedsPairing,
    TvState,
    TvUnreachable,
    TvWakeRefused,
)

log = logging.getLogger("beamos_web")

_PORT = 8060
_MAX_REPLY = 64 * 1024  # a state reply is a few hundred bytes; more is not one of ours
_TIMEOUT = 3.0
_WAKE_FOR = 120.0  # how long a wake (refused or settled) is remembered for the next launch
# Our own closed session leaves this screen up, and the TV can't tell it from someone else's AirPlay.
_AIRPLAY_APP = "586995"


def is_roku(info: object) -> bool:
    """Whether an AirPlay /info reply comes from a Roku."""
    return isinstance(info, dict) and (info.get("integrator") == "Roku" or info.get("operatingSystem") == "RokuOS")


def _direct(host: str, port: int) -> tuple[str, int]:
    return host, port


class _NoDtd(ET.TreeBuilder):
    def doctype(self, name, pubid, system):  # so no entity can ever be declared
        raise ValueError("a DTD is not allowed")


def _parse(body: bytes | None, tag: str) -> ET.Element | None:
    """The reply's root element, or None for no body, malformed XML, a DTD, an unknown encoding or another root tag."""
    if body is None:
        return None
    try:
        parser = ET.XMLParser(target=_NoDtd())
        parser.feed(body)
        root = parser.close()
    except Exception:  # any parse failure means the reply can't be trusted
        return None
    return root if root.tag == tag else None


def _app_id(active: ET.Element) -> str:
    app = active.find("app")
    return "" if app is None else app.get("id") or ""


def screen_state(active: ET.Element) -> TvState:
    """The one rule for what a cast may interrupt."""
    # screensaver -> IDLE; no app element -> UNKNOWN; an app without an id (home) or of type "home", the AirPlay
    # screen, or type "tvin" (an HDMI or antenna input: the TV can't say whether anyone is watching) -> IDLE; else BUSY
    if active.find("screensaver") is not None:
        return TvState.IDLE
    app = active.find("app")
    if app is None:
        return TvState.UNKNOWN
    if _app_id(active) in ("", _AIRPLAY_APP) or app.get("type") in ("home", "tvin"):
        return TvState.IDLE
    return TvState.BUSY


class RokuController(AirPlayController):
    def __init__(
        self,
        dial: Any = _direct,
        connect_timeout: float = 10.0,
        play_wait: float = 15.0,
        wake_wait: float = 10.0,
        airplay_wake_wait: float = 8.0,
        settle_for: float = 3.0,
        settle_max: float = 8.0,
        startup_window: float = 10.0,
        home_wait: float = 3.0,
    ) -> None:
        super().__init__(connect_timeout, play_wait)
        self._dial = dial  # maps (host, 8060) to the address to dial; tests point it at loopback
        self._wake_wait = wake_wait
        self._airplay_wake_wait = airplay_wake_wait
        self._settle_for = settle_for  # the TV's app must stay the same this long after a wake
        self._settle_max = settle_max
        self._startup_window = startup_window  # a stop this soon after a wake is the TV starting up, not the viewer
        self._home_wait = home_wait
        self._woken: dict[str, tuple[float, str | None]] = {}  # loop time, and the app settled on (None: refused)
        self._fresh: dict[str, float] = {}  # loop time a launch after a wake started, until its first end
        self._ours: set[str] = set()  # TVs whose AirPlay screen our cast put up and that the viewer has not left

    async def _ecp(self, method: str, host: str, path: str) -> tuple[int, bytes]:
        target = self._dial(host, _PORT)
        if target is None:
            raise TvUnreachable("no answer")
        ip, port = target
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=_TIMEOUT), auto_decompress=False
            ) as session:
                async with session.request(method, f"http://{ip}:{port}{path}", allow_redirects=False) as resp:
                    body = bytearray()
                    async for chunk in resp.content.iter_chunked(4096):
                        body += chunk
                        if len(body) > _MAX_REPLY:
                            return resp.status, b""  # too big to parse: treated as unreadable
                    return resp.status, bytes(body)
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            raise TvUnreachable("no answer") from None

    async def _query(self, tv: TvConfig, path: str, tag: str) -> ET.Element | None:
        status, body = await self._ecp("GET", tv.host, path)
        return _parse(body, tag) if status == 200 else None

    async def _key(self, tv: TvConfig, key: str) -> bool:
        if key not in ("PowerOn", "Home"):  # the only keys this controller ever sends
            raise ValueError(key)
        status, _ = await self._ecp("POST", tv.host, f"/keypress/{key}")
        return 200 <= status < 300

    async def _power(self, tv: TvConfig) -> str:
        info = await self._query(tv, "/query/device-info", "device-info")
        node = None if info is None else info.find("power-mode")
        text = (node.text or "").strip() if node is not None else ""
        if not text:
            return "unknown"
        return "on" if text == "PowerOn" else "off"

    def _mark(self, tv_id: str) -> tuple[float, str | None] | None:
        mark = self._woken.get(tv_id)
        if mark is None or asyncio.get_running_loop().time() - mark[0] >= _WAKE_FOR:
            return None
        return mark

    async def _read(self, tv: TvConfig) -> tuple[TvCheck, str]:
        """The TV's state and the id of the app in front ("" when none was read)."""
        power = await self._power(tv)
        if power == "unknown":
            return TvCheck(TvState.UNKNOWN, power, None), ""
        if power == "off":
            return TvCheck(TvState.ASLEEP, power, None), ""
        if tv.id in self._plays:  # our own video is not another app
            return TvCheck(TvState.IDLE, power, None), ""
        active = await self._query(tv, "/query/active-app", "active-app")
        if active is None:
            return TvCheck(TvState.UNKNOWN, power, None), ""
        state, app = screen_state(active), _app_id(active)
        mark = self._mark(tv.id)
        # The busy rule is applied before a wake: an app the TV opened at start-up stays IDLE, another app is BUSY.
        if state is TvState.BUSY and mark is not None and mark[1] and mark[1] == app:
            state = TvState.IDLE
        return TvCheck(state, power, None), app

    async def _wait_on(self, tv: TvConfig, seconds: float) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while True:
            try:
                if await self._power(tv) == "on":
                    return True
            except TvUnreachable:
                pass  # a TV that is still powering up may not answer yet
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.25)

    async def _settle(self, tv: TvConfig) -> str | None:
        """Polls the app in front until it has not changed for settle_for seconds; the last id seen, None if none."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        last: str | None = None
        same_since = started
        while True:
            try:
                active = await self._query(tv, "/query/active-app", "active-app")
            except TvUnreachable:
                active = None
            app = None if active is None else _app_id(active)
            now = loop.time()
            if app is None or app != last:  # an unreadable reply restarts the count
                last, same_since = app, now
            if last is not None and now - same_since >= self._settle_for:
                return last
            if now - started >= self._settle_max:
                return last
            await asyncio.sleep(0.5)

    async def _wake_by_playing(self, tv: TvConfig, playlist: str) -> None:
        """A refused PowerOn: an AirPlay play wakes the TV. Closed again once it is on, then the start-up settles."""
        try:
            await self._start_play(tv, playlist, scan=False)
            self._ours.add(tv.id)
        except AirPlayRefused:
            raise
        except (TvUnreachable, TvCommandFailed):
            pass  # the power reading below decides
        try:
            if not await self._wait_on(tv, self._airplay_wake_wait):
                raise TvWakeRefused("wake refused")
        finally:
            await self._stop_play(tv.id)  # nothing keeps playing on a TV we report as failed
        settled = await self._settle(tv)
        self._woken[tv.id] = (asyncio.get_running_loop().time(), settled or "")

    async def check(self, tv: TvConfig) -> TvCheck:
        check, _ = await self._read(tv)
        mark = self._mark(tv.id)
        if check.state is TvState.ASLEEP and mark is not None and mark[1] is None:
            check = TvCheck(TvState.IDLE, "off", None)  # refused PowerOn: the launch wakes it by playing
        log.info("tv=%s state=%s power=%s", tv.id, check.state.value, check.power)
        return check

    async def wake(self, tv: TvConfig) -> None:
        self._woken.pop(tv.id, None)
        if not await self._key(tv, "PowerOn"):
            self._woken[tv.id] = (asyncio.get_running_loop().time(), None)
            log.info("tv=%s wake=refused", tv.id)
            return
        if not await self._wait_on(tv, self._wake_wait):
            raise TvCommandFailed("wake failed")
        settled = await self._settle(tv)
        self._woken[tv.id] = (asyncio.get_running_loop().time(), settled or "")

    async def launch_if_idle(self, tv: TvConfig, playlist: str) -> TvCheck:
        if not tv.airplay_credentials:
            raise TvCommandFailed("needs airplay pairing")
        check, _ = await self._read(tv)
        log.info("tv=%s state=%s power=%s", tv.id, check.state.value, check.power)
        mark = self._mark(tv.id)
        asleep = check.state is TvState.ASLEEP
        # A sleeping TV is woken only after a refused PowerOn: a heal must not turn a TV back on by itself.
        if check.state in (TvState.BUSY, TvState.UNKNOWN) or (asleep and (mark is None or mark[1] is not None)):
            return check
        loop = asyncio.get_running_loop()
        try:
            if asleep:
                await self._wake_by_playing(tv, playlist)
            self._woken.pop(tv.id, None)  # the wake is used up by this launch
            await self._start_play(tv, playlist, scan=False)
            self._ours.add(tv.id)
        except AirPlayRefused:
            self._woken.pop(tv.id, None)
            raise TvNeedsPairing("The TV no longer accepts our key.") from None
        except BaseException:  # a failed wake or launch leaves no mark behind
            self._woken.pop(tv.id, None)
            raise
        if mark is None:
            self._fresh.pop(tv.id, None)
        else:  # a launch after a wake: a stop soon after is the TV's start-up
            self._fresh[tv.id] = loop.time()
        return TvCheck(TvState.IDLE, "on", None)

    def _settle_end(self, tv_id: str, outcome: str, word: str) -> None:
        at = self._fresh.pop(tv_id, None)  # once per wake: a later stop is the viewer's
        if outcome == "stopped" and at is not None and asyncio.get_running_loop().time() - at < self._startup_window:
            outcome, word = "gone", "startup"  # the TV's start-up ended it, as Back would: reconnect
        if outcome == "stopped":
            self._ours.discard(tv_id)  # the viewer left the screen: it is no longer ours to close
        super()._settle_end(tv_id, outcome, word)

    async def playback(self, tv: TvConfig, playlist: str) -> Playback:
        reading = await super().playback(tv, playlist)
        play = self._plays.get(tv.id)
        # Only a freeze is a drop (loading, then itemRemoved): an old item removed after a replay leaves "playing".
        if play is not None and play.watch.removed and reading.state == "buffering":
            return dataclasses.replace(reading, state="dropped")
        return reading

    async def replay(self, tv: TvConfig, playlist: str) -> None:
        if await self._power(tv) != "on":
            raise TvCommandFailed("tv not on")  # a replay goes only to a TV that is on: never wakes one, sends nothing if unread
        play = self._plays.get(tv.id)
        if play is not None:
            play.watch.removed = False  # the replay is what brings a dropped video back
        await super().replay(tv, playlist)

    async def end(self, tv: TvConfig) -> bool | None:
        await self._stop_play(tv.id)
        if tv.id not in self._ours:
            return None  # our cast never left a screen here: the AirPlay screen in front may be someone else's video
        left = await self._leave_airplay(tv)  # a cancel or an unreachable TV keeps the mark, so a later end finishes
        if not left:
            self._ours.discard(tv.id)
        return left

    async def home(self, tv: TvConfig) -> None:
        await self.end(tv)

    async def _leave_airplay(self, tv: TvConfig) -> bool:
        """Home only from our own AirPlay screen: a viewer's app is never closed, a sleeping TV never woken.
        True when the AirPlay screen is left in front: Home was refused, or it did not leave within home_wait."""
        if await self._power(tv) != "on":
            return False  # Home never reaches a sleeping TV
        active = await self._query(tv, "/query/active-app", "active-app")
        if active is None or _app_id(active) != _AIRPLAY_APP:
            return False
        if not await self._key(tv, "Home"):
            return True  # 403 in limited mode: the AirPlay screen stays up
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._home_wait
        while True:  # so a launch that follows is not hit by it
            active = await self._query(tv, "/query/active-app", "active-app")
            if active is not None and _app_id(active) != _AIRPLAY_APP:
                log.info("tv=%s home", tv.id)
                return False
            if loop.time() >= deadline:
                return True
            await asyncio.sleep(0.25)

    async def start_pairing(self, host: str, protocol: str) -> pairing.Pairing:
        if not is_roku(await airplay.fetch_info(host)):
            raise PairError("No Roku answered at that address.")
        return await pairing.begin(host, "airplay")


class Roku(AirPlayDevice):
    kind = "roku"
    label = "Roku"
    optional = ("airplay_credentials",)
    pairing = (PairStep("roku"),)  # one PIN: no identifier and no second (AirPlay) step
    messages = {"tv_unreachable": "No Roku answered at that address. Check that it is on."}
    cast_messages = {
        "tv_wake_refused": ("<TV> didn't wake up. Turn it on with its remote, then try again. To let Beamos turn it on, "
                            "allow Network access on the Roku in Settings › System › Advanced system settings › "
                            "Control by mobile apps."),
    }

    def controller(self, state_dir: str | None) -> RokuController:
        return RokuController()

    async def match(self, net, host, replies, saved, slots) -> Found | None:
        info = replies[self.probe]
        if not is_roku(info):
            return None
        return Found(self.kind, host, name=clean_name(info.get("name")) or self.label,
                     device_id=clean_id(info.get("deviceID")))

    async def read_id(self, net, host, slots) -> str | None:
        info = await self.probe(net, host, net.connect_timeout, slots)
        return clean_id(info.get("deviceID")) if is_roku(info) else None

    def paired(self, entry, protocol, identifier, credentials, saved) -> TvConfig:
        return dataclasses.replace(self.keyless(entry), airplay_credentials=credentials)


DEVICE = Roku()
