"""TV list rules and the one-at-a-time TV pairing flow used by the browser settings API."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from beamos_web.config import needs_airplay
from beamos_web.devices import pairing_step
from beamos_web.devices.base import PairStep
from beamos_web.tv import ApprovalError, KeyUnavailable, PairingSession, TvController

if TYPE_CHECKING:
    from collections.abc import Sequence

    from beamos_web.config import TvConfig

log = logging.getLogger("beamos_web")

MAX_TVS = 8
PAIRING_TTL = 120.0
_APPROVAL_MARGIN = 15  # an approval session ends itself at its step's ttl; our timer only cleans up after it
_START_TIMEOUT = 30
_ID_MAX = 32


class SettingsError(Exception):
    """A settings request was refused; `status` is the HTTP status and `code` the stable error code."""

    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def derive_id(name: str, taken: set[str]) -> str:
    """A URL-safe TV id from its name, unique among `taken`."""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:_ID_MAX].rstrip("-") or "tv"
    if base not in taken:
        return base
    n = 2
    while True:
        suffix = f"-{n}"
        candidate = base[: _ID_MAX - len(suffix)].rstrip("-") + suffix
        if candidate not in taken:
            return candidate
        n += 1


def public_tvs(tvs: Sequence[TvConfig], needs_pairing: Callable[[TvConfig], bool] = lambda tv: False) -> list[dict]:
    """The TV list as the browser may see it: no credentials, no companion port."""
    # A TV needs pairing until it has its credentials, or when its controller has seen it refuse our key.
    return [{"id": t.id, "name": t.name, "host": t.host, "kind": t.kind,
             "needsPairing": needs_airplay(t) or needs_pairing(t)} for t in tvs]


@dataclass
class _Pending:
    id: str
    entry: dict
    step: PairStep
    session: PairingSession
    deadline: float
    timer: asyncio.TimerHandle | None = None


class Pairings:
    """Holds at most one open pairing; its session stays open until finish, cancel, expiry or close."""

    def __init__(self, tv: TvController, clock: Callable[[], float] = time.monotonic,
                 ttl: float = PAIRING_TTL):
        self._tv = tv
        self._clock = clock
        self._ttl = ttl
        self._lock = asyncio.Lock()
        self._closed = False
        self._tv_id: str | None = None  # from the start of start() until the session has closed
        self._pending: _Pending | None = None
        self._tasks: set[asyncio.Task] = set()

    async def start(self, entry: dict, protocol: str = "companion", ttl: float | None = None) -> str:
        if self._closed or self._tv_id is not None:
            raise SettingsError(409, "pairing_in_progress")
        self._tv_id = entry["id"]
        try:
            return await self._open(entry, protocol, ttl)
        except BaseException:
            self._tv_id = None
            raise

    async def _open(self, entry: dict, protocol: str, ttl: float | None) -> str:
        _, step = pairing_step(protocol)
        if ttl is None:
            ttl = self._ttl if step.ttl is None else step.ttl + _APPROVAL_MARGIN
        try:
            session = await asyncio.wait_for(
                self._tv.start_pairing(entry["host"], protocol), _START_TIMEOUT)
        except KeyUnavailable:
            raise SettingsError(503, "pairing_key_unavailable") from None
        except Exception:  # a scan or pyatv error must never surface as a 500
            raise SettingsError(502, "tv_unreachable") from None
        if self._closed:
            await session.close()
            raise SettingsError(502, "tv_unreachable")
        pairing_id = secrets.token_urlsafe(18)
        pending = _Pending(pairing_id, entry, step, session, self._clock() + ttl)
        pending.timer = asyncio.get_running_loop().call_later(ttl, self._on_timer, pending)
        self._pending = pending
        log.info("pairing started")
        return pairing_id

    async def finish(self, pairing_id: str, pin: str) -> tuple[dict, str, str, str]:
        """Returns (entry, protocol, identifier, credentials) for the TV that was paired."""
        async with self._lock:
            pending = self._match(pairing_id)
            if pending is None:
                raise SettingsError(404, "pairing_not_found")
            if pending.step.approval:  # approved on the TV, not with a PIN
                raise SettingsError(400, "bad_pin")
            if self._clock() >= pending.deadline:
                log.info("pairing expired")
                await self._close()
                raise SettingsError(404, "pairing_not_found")
            if not isinstance(pin, str) or not (len(pin) <= 40 if pending.step.code else re.fullmatch(r"\d{4}", pin)):
                raise SettingsError(400, "bad_pin")
            try:
                credentials = await asyncio.wait_for(pending.session.finish(pin), _START_TIMEOUT)
            except ApprovalError as failure:  # the TV still shows a code: the viewer can type it again
                log.info("pairing not accepted tv=%s code=%s", pending.entry["id"], failure.code)
                raise SettingsError(400 if failure.code == "bad_pin" else 409, failure.code) from None
            except Exception:
                log.info("pairing failed tv=%s", pending.entry["id"])
                await self._close()
                raise SettingsError(409, "pairing_failed") from None
            identifier = pending.session.identifier
            log.info("pairing finished tv=%s", pending.entry["id"])
            await self._close()
            return pending.entry, pending.step.protocol, identifier, credentials

    async def approve(self, pairing_id: str) -> dict | None:
        """Returns the TV's entry once the TV has allowed us (None while it waits), and closes the pairing."""
        async with self._lock:
            pending = self._match(pairing_id)
            if pending is None or not pending.step.approval:
                raise SettingsError(404, "pairing_not_found")
            if self._clock() >= pending.deadline:
                log.info("pairing expired")
                await self._close()
                raise SettingsError(404, "pairing_not_found")
            try:
                approved = await asyncio.wait_for(pending.session.approved(), _START_TIMEOUT)
            except ApprovalError as failure:
                log.info("pairing not approved tv=%s code=%s", pending.entry["id"], failure.code)
                await self._close()
                raise SettingsError(409, failure.code) from None
            except Exception:
                log.info("pairing failed tv=%s", pending.entry["id"])
                await self._close()
                raise SettingsError(409, "pairing_refused") from None
            if not approved:
                return None
            log.info("pairing approved tv=%s", pending.entry["id"])
            await self._close()
            return pending.entry

    @property
    def tv_id(self) -> str | None:
        """The TV id of a pairing that is starting, open or closing: such a TV must not be deleted or re-addressed."""
        return self._tv_id

    @property
    def protocol(self) -> str | None:
        """The protocol of the open pairing."""
        return None if self._pending is None else self._pending.step.protocol

    async def cancel(self, pairing_id: str) -> None:
        async with self._lock:
            if self._match(pairing_id) is not None:
                log.info("pairing cancelled")
                await self._close()

    async def close(self) -> None:
        self._closed = True
        async with self._lock:
            await self._close()

    def _match(self, pairing_id: str) -> _Pending | None:
        pending = self._pending
        if pending is None or not isinstance(pairing_id, str):
            return None
        if not secrets.compare_digest(pending.id.encode(), pairing_id.encode()):
            return None
        return pending

    def _on_timer(self, pending: _Pending) -> None:
        task = asyncio.get_running_loop().create_task(self._expire(pending))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _expire(self, pending: _Pending) -> None:
        async with self._lock:
            if self._pending is pending:
                log.info("pairing expired")
                await self._close()

    async def _close(self) -> None:
        pending, self._pending = self._pending, None
        if pending is None:
            return
        if pending.timer is not None:
            pending.timer.cancel()
        try:
            await pending.session.close()
        finally:
            self._tv_id = None
