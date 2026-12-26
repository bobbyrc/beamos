"""The one TV search: started from the page, or by a cast whose TV did not answer. Results stay in memory for a short time."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any, Awaitable

from beamos_web import devices
from beamos_web.config import MAX_NETWORKS, ConfigError, TvConfig, network_of
from beamos_web.discovery import Found, Prober
from beamos_web.state import SavedState, StateUnavailable

log = logging.getLogger("beamos_web")


class NoNetworks(Exception):
    pass


class Finder:
    def __init__(self, state: SavedState, prober: Prober, *, in_use: Callable[[str], bool], saved: Callable[[], None],
                 push: Callable[[], Awaitable[Any]], clock=time.monotonic, search_timeout=20.0, cast_timeout=12.0,
                 keep=120.0, again_after=60.0, blocked: Callable[[], bool] | None = None, blocked_timeout=600.0) -> None:
        self._state = state
        self._prober = prober
        self._in_use = in_use
        self._saved = saved
        self._push = push
        self._clock = clock
        self._search_timeout = search_timeout
        self._cast_timeout = cast_timeout
        self._keep = keep
        self._again_after = again_after
        self._blocked = blocked
        self._blocked_timeout = blocked_timeout
        self._waiting = False  # the computer does not let the search out yet
        self._lock = asyncio.Lock()  # one sweep at a time
        self._task: asyncio.Task | None = None
        self._learning: dict[str, asyncio.Task] = {}
        self._located: dict[str, float] = {}  # tv id -> when its last locate started
        self._found: list[Found] = []
        self._state_name = "idle"
        self._partial = False
        self._done_at = 0.0
        self._closed = False

    def networks(self) -> list[str]:
        nets = [net for net in (network_of(tv.host) for tv in self._state.tvs) if net]
        return list(dict.fromkeys([*nets, *self._state.networks]))[:MAX_NETWORKS]

    def start(self) -> None:
        networks = self.networks()
        if not networks:
            raise NoNetworks()
        if self._closed or (self._task is not None and not self._task.done()):
            return
        self._found = []
        self._partial = self._waiting = False
        self._state_name = "searching"
        self._task = asyncio.create_task(self._run(networks))

    def view(self) -> dict:
        if self._state_name == "done" and self._clock() - self._done_at > self._keep:
            self._state_name, self._found, self._partial, self._waiting = "idle", [], False, False
        saved_nets = {network_of(tv.host) for tv in self._state.tvs}
        return {
            "state": self._state_name,
            "partial": self._partial,
            "networks": [{"network": net, "saved": net not in saved_nets} for net in self.networks()],
            "tvs": [{"host": f.host, "kind": f.kind, "name": f.name, "possible": f.possible,
                     "saved": self._saved_name(f), **self._switch(f)} for f in self._found if f.listed],
            **({"blocked": True} if self._waiting else {}),
        }

    async def confirm(self, tv: TvConfig) -> bool:
        """False only when the TV's own id is readable at its address and it is a different device.
        Not compared for a kind whose status check connects with keys that only its own TV accepts. Where the check needs
        no key, another TV of that kind at the address would pass it; the id is the only proof."""
        own = self._state.device_id(tv)
        if not devices.of(tv).compare_ids or own is None:
            return True
        try:
            async with asyncio.timeout(3):
                seen = await self._prober.read_id(tv.kind, tv.host)
        except TimeoutError:
            seen = None
        return seen is None or seen == own

    def learn(self, tv: TvConfig, fresh: bool = False) -> None:
        """Reads the TV's id unless one is known. fresh: read it again anyway, after a new pairing."""
        if (not fresh and devices.of(tv).compare_ids and self._state.device_id(tv) is not None) or tv.id in self._learning:
            return
        task = asyncio.create_task(self._learn(tv))
        self._learning[tv.id] = task
        task.add_done_callback(lambda _: self._learning.pop(tv.id, None))

    async def locate(self, tv: TvConfig) -> TvConfig | None:
        """Looks for a saved TV by its own id, and returns it with its new address if it moved."""
        networks = self.networks()
        if self._state.device_id(tv) is None or not networks:
            return None
        now = self._clock()
        last = self._located.get(tv.id)
        if last is not None and now - last < self._again_after:
            return None
        self._located[tv.id] = now
        log.info("tv=%s address=searching", tv.id)
        found: list[Found] = []
        try:
            async with asyncio.timeout(self._cast_timeout):
                if self._task is not None and not self._task.done() and self._state_name == "searching":
                    self._task.cancel()  # a cast has priority over a page search
                    await asyncio.wait({self._task})
                    if self._state_name == "searching":  # cancelled before it ever ran
                        self._finish()
                        self._partial = True
                async with self._lock:
                    await self._prober.sweep_ids(tv.kind, networks, found.append)
        except TimeoutError:
            return None
        except Exception:
            log.warning("tv search failed")
            return None
        if self._closed:
            return None
        self._apply(found, tv.id)
        fresh = next((t for t in self._state.tvs if t.id == tv.id), None)
        return fresh if fresh is not None and fresh.host != tv.host else None

    async def close(self) -> None:
        self._closed = True
        tasks = [t for t in (self._task, *self._learning.values()) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, networks: list[str]) -> None:
        try:
            if self._blocked is not None:
                async with asyncio.timeout(self._blocked_timeout):
                    while self._blocked():
                        self._waiting = True
                        await asyncio.sleep(1)
                self._waiting = False
            async with asyncio.timeout(self._search_timeout):  # waiting for the lock counts too
                async with self._lock:
                    await self._prober.sweep(networks, self._found.append,
                                             saved={tv.kind for tv in self._state.tvs})
        except TimeoutError:
            self._partial = True
        except asyncio.CancelledError:
            if self._closed:
                raise
            self._partial = True  # a locate took over: keep what was found so far
        except Exception:
            log.warning("tv search failed")
            self._partial = True
        # A partial list may miss the other copy of a duplicate id, so it only teaches ids.
        moved = self._apply(self._found, None, learn_only=self._partial)
        self._finish()
        if moved:
            try:
                await self._push()
            except Exception:
                log.warning("tv search push failed")
        log.info("tv search done found=%d partial=%s", len(self._found), self._partial)

    def _finish(self) -> None:
        self._state_name = "done"
        self._done_at = self._clock()

    async def _learn(self, tv: TvConfig) -> None:
        try:
            device_id = await self._prober.read_id(tv.kind, tv.host)
            if device_id is not None:
                self._state.set_device_id(tv.id, tv.host, device_id)
        except Exception:
            log.warning("tv id not learned")

    def _apply(self, found: Sequence[Found], casting: str | None, learn_only: bool = False) -> bool:
        """Moves saved TVs whose own id was found at exactly one other address, then learns missing ids."""
        tvs = self._state.tvs
        seen: dict[tuple[str, str], set[str]] = {}
        for f in found:
            if f.device_id is not None:
                seen.setdefault((f.kind, f.device_id), set()).add(f.host)
        targets: dict[str, str] = {}
        for tv in () if learn_only else tvs:
            hosts = seen.get((tv.kind, self._state.device_id(tv)), set())
            if len(hosts) == 1 and tv.host not in hosts and (tv.id == casting or not self._in_use(tv.id)):
                targets[tv.id] = next(iter(hosts))
        counts = Counter(targets.values())
        targets = {tv_id: host for tv_id, host in targets.items() if counts[host] == 1}
        while True:
            hosts = set(targets.values())
            displaced = [tv for tv in tvs if tv.id not in targets and tv.host in hosts]
            blocked = {tv.host for tv in displaced if self._in_use(tv.id)}
            if not blocked:
                break
            targets = {tv_id: host for tv_id, host in targets.items() if host not in blocked}
        # A displaced TV takes an address a moved TV has just left; its own id finds it at its next cast.
        free = [tv.host for tv in tvs if tv.id in targets and tv.host not in hosts]
        moves = {**targets, **{tv.id: host for tv, host in zip(displaced, free)}}

        changed = False
        if moves:
            try:
                self._state.move_tvs(moves)
            except (ConfigError, StateUnavailable, OSError):
                log.warning("tv address not saved")
            else:
                changed = True
                self._saved()
                for tv_id in targets:
                    log.info("tv=%s address=updated", tv_id)

        displaced_ids = {tv.id for tv in displaced}
        for tv in self._state.tvs:
            if tv.id in displaced_ids or self._state.device_id(tv) is not None:
                continue
            for f in found:
                if f.kind == tv.kind and f.host == tv.host and f.device_id is not None:
                    self._state.set_device_id(tv.id, tv.host, f.device_id)
                    break
        return changed

    def _switch(self, f: Found) -> dict:
        """The saved TV at this address that can switch to the found kind."""
        old = devices.find(f.kind).replaces
        return next(({"name": tv.name, "switch": tv.id} for tv in self._state.tvs if tv.host == f.host and tv.kind == old), {})

    def _saved_name(self, f: Found) -> str | None:
        for tv in self._state.tvs:
            if tv.host == f.host and devices.of(tv).replaces == f.kind:
                return tv.name  # already switched, and its app is closed
        tvs = [tv for tv in self._state.tvs if tv.kind == f.kind]
        for tv in tvs:
            if f.device_id is not None and self._state.device_id(tv) == f.device_id:
                return tv.name
        for tv in tvs:
            own = self._state.device_id(tv)
            if tv.host == f.host and (own is None or f.device_id is None or own == f.device_id):
                return tv.name
        return None
