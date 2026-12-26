"""The stream that plays in a browser ("This device"), separate from the TV cast in cast.py.

The relay holds the stream and its state. Kept here is only which item it plays, so that a second browser
asking for the same one joins it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from beamos_web.cast import MESSAGES, STREAM_ERRORS
from beamos_web.relay import RelayClient, RelayError

LIVE = frozenset({"starting", "ready", "recovering"})


class DeviceBusy(Exception):
    """Something else plays in a browser, and the caller did not name that stream to be replaced."""


class DeviceUnsupported(Exception):
    """The relay is older than this feature."""


class DeviceStream:
    def __init__(self, relay: RelayClient, clock: Callable[[], float]):
        self._relay = relay
        self._clock = clock
        self._item: str | dict[str, str] | None = None
        self._stream_id: str | None = None
        self._lock = asyncio.Lock()
        self._value: dict[str, Any] | None = None
        self._at: float | None = None

    async def view(self) -> dict[str, Any] | None:
        """What the page is told, read at most once a second. None: the relay cannot do this."""
        if self._at is None or self._clock() - self._at >= 1.0:
            try:
                value = _view(await self._relay.device())
            except RelayError as failure:
                value = {"state": None, "streamId": None, "error": MESSAGES.get(failure.code), "screen": None, "waitingFor": None}
            self._value, self._at = value, self._clock()
        return self._value

    async def playing(self) -> bool:
        self._at = None
        view = await self.view()
        return view is not None and view["state"] in LIVE

    async def start(self, item: str | dict[str, str], replace: str | None) -> dict[str, Any]:
        async with self._lock:
            try:
                now = await self._relay.device()
                if now is None:
                    raise DeviceUnsupported()
                if now["state"] in LIVE:
                    if now["streamId"] == self._stream_id and item == self._item:
                        return _view(now)
                    if replace != now["streamId"]:
                        raise DeviceBusy()
                    await self._relay.stop(replace, device=True)
                started = await self._relay.start(item, device=True)
            finally:
                self._at = None
            self._item, self._stream_id = item, started["streamId"]
            return _view(started)

    async def stop(self, stream_id: str) -> dict[str, Any]:
        async with self._lock:
            try:
                return _view(await self._relay.stop(stream_id, device=True))
            finally:
                self._at = None


def _view(body: dict[str, Any] | None) -> dict[str, Any] | None:
    if body is None:
        return None
    error, screen = body.get("error"), body.get("screen")
    return {"state": body["state"], "streamId": body.get("streamId"),
            "error": STREAM_ERRORS.get(error) if isinstance(error, str) else None,
            "screen": screen if screen in ("starting", "reconnecting") else None,
            "waitingFor": "browser" if body.get("waitingFor") == "browser" else None}
