"""Fire TV through the Beamos app on it: orders by firetv/PROTOCOL.md, and DIAL, the TV's own way to open an app by name.
The app shows the relay's player page and closes after each video, so between casts nothing answers on its port.

Not in DEVICES yet: a kind is registered together with its panel in Settings."""

import asyncio
import logging
import time
from collections.abc import Callable, Mapping
from typing import Any

import aiohttp

from beamos_web.devices import firetvlink as link
from beamos_web.devices.base import Device
from beamos_web.devices.firetv import STALE_AFTER, parse_report, player_url
from beamos_web.relay import RelayError
from beamos_web.tv import Playback, TvAppClosed, TvCheck, TvCommandFailed, TvConfig, TvNeedsPairing, TvState, TvUnreachable

log = logging.getLogger("beamos_web")

_DIAL_PORT = 8009
_APP = "/apps/Beamos"
_KEY_SIZES = (16, 32, 32)  # pairing, order, answer


def credentials(keys: link.Keys) -> str:
    """The keys as the TVs file has them. The TV's own id is the entry's identifier."""
    return (keys.pairing + keys.order + keys.answer).hex()


def _keys(tv: TvConfig) -> link.Keys:
    try:
        tv_id, raw = bytes.fromhex(tv.identifier), bytes.fromhex(tv.credentials)
    except ValueError:
        tv_id = raw = b""
    if (len(tv_id), len(raw)) != (16, sum(_KEY_SIZES)):
        raise TvNeedsPairing("the saved keys are not valid")
    return link.Keys(tv_id, raw[:16], raw[16:48], raw[48:])


def _direct(host: str, port: int) -> tuple[str, int]:
    return host, port


class FireTvAppController:
    def __init__(self, dial: Any = _direct, clock: Callable[[], float] = time.monotonic, poll: float = 0.5,
                 open_wait: float = 20.0, page_wait: float = 15.0, stale_after: float = STALE_AFTER) -> None:
        self._dial = dial  # maps (host, port) to the address to dial; tests point it at loopback
        self._clock = clock
        self._poll = poll
        self._open_wait = open_wait
        self._page_wait = page_wait
        self._stale_after = stale_after
        self._current: Any = None
        self._locks: dict[str, asyncio.Lock] = {}
        self._asked: set[str] = set()  # a person's cast or move that has not played yet: only these call check()
        self._baseline: dict[str, float] = {}  # reports of this page and older ones are not from our last play
        self._refused: dict[str, str] = {}  # TV id -> the keys it refused

    def use_relay(self, current: Any) -> None:
        self._current = current

    def needs_pairing(self, tv: TvConfig) -> bool:
        return self._refused.get(tv.id) == tv.credentials

    async def _opens(self, host: str, method: str) -> bool:
        """GET: whether the TV can open apps by name. POST: opens ours; it carries no data, so nobody can use it to play."""
        ip, port = self._dial(host, _DIAL_PORT)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=link.TIMEOUT)) as session:
                async with session.request(method, f"http://{ip}:{port}{_APP}", allow_redirects=False) as resp:
                    return resp.status in (200, 201)
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            return False

    async def _closed(self, host: str) -> bool:
        """The TV is there and the app is not open. One lost answer is not enough to say so."""
        if not await self._opens(host, "GET"):
            return False
        try:
            await link.hello(*self._dial(host, link.PORT))
        except TvUnreachable:
            return True
        return False

    async def _order(self, tv: TvConfig, path: str, form: Mapping[str, str] | None = None,
                     quick: bool = False) -> tuple[int, dict[str, str]] | None:
        """The TV's proved answer; None when the app is not open. quick: one lost answer is enough to say so, because
        Windows needs seconds to find a port closed."""
        host, port = self._dial(tv.host, link.PORT)
        try:
            async with self._locks.setdefault(tv.id, asyncio.Lock()):
                answer = await link.order(host, _keys(tv), path, form, port)
        except TvNeedsPairing:
            self._refused[tv.id] = tv.credentials
            raise
        except TvUnreachable as failure:
            quick = quick and isinstance(failure, link.NoAnswer)
            if await (self._opens(tv.host, "GET") if quick else self._closed(tv.host)):
                return None
            raise
        self._refused.pop(tv.id, None)
        return answer

    async def _playing(self, tv: TvConfig, quick: bool = False) -> str | None:
        """What the app plays: none, yours or other. None when the app is not open."""
        answer = await self._order(tv, "/v1/state", quick=quick)
        if answer is None:
            return None
        if answer[1].get("playing") not in ("none", "yours", "other"):
            raise TvUnreachable("the TV's answer is not valid")
        return answer[1]["playing"]

    async def check(self, tv: TvConfig) -> TvCheck:
        """A closed app counts as asleep, so that what may wake a TV, a person's cast or move, is also what opens the app."""
        self._asked.add(tv.id)
        playing = await self._playing(tv, quick=True)  # a mistake only opens an app that is open already
        log.info("tv=%s app=%s", tv.id, playing or "closed")
        return TvCheck(TvState.ASLEEP, "unknown", None) if playing is None else TvCheck(TvState.IDLE, "on", None)

    async def wake(self, tv: TvConfig) -> None:
        """Opens the app, over whatever is on the screen."""
        until = self._clock() + self._open_wait
        opened = await self._opens(tv.host, "POST")
        log.info("tv=%s app=%s", tv.id, "opening" if opened else "not_opened")
        while opened and self._clock() < until:
            try:
                seen = await link.hello(*self._dial(tv.host, link.PORT))
            except TvUnreachable:
                await asyncio.sleep(self._poll)
                continue
            if seen.tv != _keys(tv).tv:
                raise TvUnreachable("another TV has this address")
            return
        raise TvAppClosed("the app did not open")

    async def _report(self, tv: TvConfig) -> Any:
        """The newest report of the player page on this TV; None when there is none since our last play."""
        if self._current is None:
            raise TvUnreachable("no relay")
        try:
            body = await self._current()
        except RelayError:
            raise TvUnreachable("no relay") from None
        report = parse_report(body.get("player"), self._clock())
        return report if report is not None and report.peer == tv.host and report.page > self._baseline.get(tv.id, 0) else None

    async def _play(self, tv: TvConfig, playlist: str) -> tuple[int, dict[str, str]] | None:
        url = player_url(playlist)
        before = await self._report(tv)
        if before is not None:
            self._baseline[tv.id] = before.page
        return await self._order(tv, "/v1/play", {"url": url, "takeover": "1" if tv.id in self._asked else "0"})

    async def launch_if_idle(self, tv: TvConfig, playlist: str) -> TvCheck:
        answer = await self._play(tv, playlist)
        if answer is None:
            return TvCheck(TvState.ASLEEP, "unknown", None)
        status, form = answer
        if (status, form.get("error")) == (409, "busy"):
            return TvCheck(TvState.BUSY, "on", None)
        if status != 200:
            raise TvCommandFailed("the app refused the video")
        self._asked.discard(tv.id)
        until = self._clock() + self._page_wait
        while await self._report(tv) is None and self._clock() < until:
            if await self._playing(tv) != "yours":  # it closes when the page does not load
                raise TvCommandFailed("the player page did not open")
            await asyncio.sleep(self._poll)
        return TvCheck(TvState.IDLE, "on", None)

    async def replay(self, tv: TvConfig, playlist: str) -> None:
        answer = await self._play(tv, playlist)
        if answer is None or answer[0] != 200:
            raise TvCommandFailed("replay refused")

    async def playback(self, tv: TvConfig, playlist: str) -> Playback:
        try:
            playing = await self._playing(tv)
        except TvNeedsPairing:
            return Playback("stopped")  # somebody removed this Beamos on the TV, which ends its video
        if playing != "yours":
            return Playback("stopped")  # Back, Home, sleep or another Beamos
        report = await self._report(tv)
        if report is None or self._clock() - report.received > self._stale_after:
            return Playback("buffering")
        state = report.state if report.state in ("playing", "paused", "error") else "buffering"
        return Playback(state, report.position)

    async def end(self, tv: TvConfig) -> None:
        await self._order(tv, "/v1/stop")  # ends only what this Beamos plays; the app then closes by itself

    async def home(self, tv: TvConfig) -> None:
        await self.end(tv)


class FireTvApp(Device):
    kind = "firetvapp"
    label = "Fire TV"
    required = ("id", "name", "host", "identifier", "credentials", "kind")
    cast_messages = {"tv_app_closed": "Open Beamos on <TV>, then cast again."}
    resume_wakes = True
    hooks = ("use_relay", "needs_pairing")
    compare_ids = False

    def controller(self, state_dir: str | None) -> FireTvAppController:
        return FireTvAppController()
