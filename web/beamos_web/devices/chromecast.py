"""Chromecast control over pychromecast. pychromecast is blocking, so each operation runs in a worker thread."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from typing import Any, Callable

import pychromecast
from pychromecast import dial, get_chromecast_from_cast_info
from pychromecast.config import APP_MEDIA_RECEIVER
from pychromecast.error import PyChromecastError
from pychromecast.models import CastInfo, HostServiceInfo

from beamos_web.devices.base import Device, Found, clean_id, clean_name
from beamos_web.tv import Playback, TvCheck, TvCommandFailed, TvState, TvUnreachable

log = logging.getLogger("beamos_web")

CAST_PORT = 8009
HLS_CONTENT_TYPE = "application/x-mpegURL"
MEDIA_RECEIVER_APP_ID = APP_MEDIA_RECEIVER  # the default media player; the only app this module ever quits
FAILED_LOAD_TYPES = ("LOAD_FAILED", "LOAD_CANCELLED", "INVALID_REQUEST")
NAME_TIMEOUT = 4  # the name read is a separate HTTP call; connect and name together stay inside the web layer's 16 s
EVENT_NAME = re.compile(r"[A-Z_]{1,30}")  # receiver signal names are logged; anything else is dropped
IDLE_STOPPED = ("CANCELLED", "INTERRUPTED")  # the viewer stopped it, or something replaced it
IDLE_ERROR = ("ERROR", "FINISHED")  # the player failed, or a live stream ended


def _disconnect(cast: Any) -> None:
    if cast is None:
        return
    try:
        cast.disconnect(timeout=5)
    except Exception:  # closing must never raise into the caller
        log.debug("chromecast disconnect failed")


def _connect(host: str, connect_timeout: float) -> Any:
    # No mDNS: the container cannot receive multicast, so the address is the whole identity.
    # cast_type "cast" skips pychromecast's HTTP probe, which would otherwise take 30 s.
    info = CastInfo({HostServiceInfo(host, CAST_PORT)}, None, None, None, host, CAST_PORT, "cast", None)
    cast = None
    try:
        cast = get_chromecast_from_cast_info(info, None, tries=1, timeout=connect_timeout, retry_wait=1)
        cast.wait(timeout=connect_timeout)
        return cast
    except (PyChromecastError, OSError, TimeoutError):
        _disconnect(cast)
        raise TvUnreachable("connect failed") from None


def _in_cast(host: str, connect_timeout: float, action: Callable[[Any], Any]) -> Any:
    """One connection per operation, always closed."""
    cast = _connect(host, connect_timeout)
    try:
        return action(cast)
    finally:
        _disconnect(cast)


def _classify(status: Any) -> tuple[TvCheck, str]:
    """Return the check and the app label ("none" or "other") for logging."""
    if status is None:
        return TvCheck(TvState.UNKNOWN, "unknown", None), "unknown"
    power = "off" if status.is_stand_by else "on"
    if status.app_id in (None, pychromecast.IDLE_APP_ID):
        return TvCheck(TvState.IDLE, power, None), "none"
    return TvCheck(TvState.BUSY, power, None), "other"


def _play(cast: Any, playlist: str, command_timeout: float) -> None:
    done = threading.Event()
    result: dict[str, bool] = {}

    def callback(ok: bool, response: Any) -> None:
        # pychromecast calls back for any reply with our request id, so a LOAD_FAILED still arrives with ok=True.
        failed = isinstance(response, dict) and response.get("type") in FAILED_LOAD_TYPES
        result["ok"] = bool(ok) and not failed
        done.set()

    try:
        cast.media_controller.play_media(
            playlist,
            HLS_CONTENT_TYPE,
            stream_type="LIVE",
            media_info={"hlsSegmentFormat": "ts"},
            callback_function=callback,
        )
        if done.wait(command_timeout) and result.get("ok"):
            return
    except Exception:
        pass
    try:
        _quit_if_ours(cast, command_timeout)  # a half-started player must not be left on the TV
    except Exception:
        log.debug("chromecast cleanup after failed launch failed")
    raise TvCommandFailed("launch failed")


def _quit_if_ours(cast: Any, command_timeout: float) -> None:
    status = cast.status
    if status is None or status.app_id != MEDIA_RECEIVER_APP_ID:
        return
    try:
        cast.quit_app(timeout=command_timeout)
    except Exception:
        raise TvCommandFailed("quit failed") from None


def _read_playback(cast: Any, playlist: str, command_timeout: float) -> Playback:
    status = cast.status
    if status is None:
        raise TvUnreachable("no status")
    if status.app_id != MEDIA_RECEIVER_APP_ID:
        # A Chromecast keeps playing without us, so leaving the media receiver is the viewer's choice.
        app = "app:other" if status.app_id not in (None, pychromecast.IDLE_APP_ID) else "app:none"
        return Playback("stopped", None, (app,))
    mc = cast.media_controller
    mc.block_until_active(timeout=command_timeout)
    done = threading.Event()
    mc.update_status(callback_function=lambda ok, response: done.set())
    if not done.wait(command_timeout):
        raise TvUnreachable("no media status")
    ms = mc.status
    if ms.content_id != playlist:  # never log content ids: they carry the stream token
        return Playback("stopped", None, ("media:other",))
    names = [("state", ms.player_state)]
    if ms.idle_reason:
        names.append(("idle", ms.idle_reason))
    events = tuple(f"{kind}:{name}" for kind, name in names if EVENT_NAME.fullmatch(str(name)))
    state = ms.player_state
    if state == "PLAYING":
        # current_time, not adjusted_current_time: the adjusted value extrapolates and would hide a stall.
        position = float(ms.current_time) if isinstance(ms.current_time, (int, float)) else None
        return Playback("playing", position, events)
    if state == "PAUSED":
        return Playback("paused", None, events)
    if state == "IDLE" and ms.idle_reason in IDLE_STOPPED:
        return Playback("stopped", None, events)
    if state == "IDLE" and ms.idle_reason in IDLE_ERROR:
        return Playback("error", None, events)
    return Playback("buffering", None, events)  # BUFFERING, UNKNOWN, or IDLE without a reason


def _friendly_name(host: str) -> str:
    info = dial.get_device_info(host, timeout=NAME_TIMEOUT)
    name = getattr(info, "friendly_name", None)
    if isinstance(name, str) and name.strip():
        return name.strip()[:40]
    return "Chromecast"


class ChromecastController:
    def __init__(self, connect_timeout: float = 10.0, command_timeout: float = 15.0) -> None:
        self._connect_timeout = connect_timeout
        self._command_timeout = command_timeout
        self._locks: dict[str, asyncio.Lock] = {}

    async def _run(self, tv_id: str, action: Callable[[], Any]) -> Any:
        lock = self._locks.setdefault(tv_id, asyncio.Lock())
        budget = self._connect_timeout + self._command_timeout + 5
        await lock.acquire()
        fut = asyncio.ensure_future(asyncio.to_thread(action))
        try:
            return await asyncio.wait_for(asyncio.shield(fut), budget)
        except asyncio.TimeoutError:
            raise TvUnreachable("timed out") from None
        finally:
            # A cancelled or timed-out worker thread keeps running, so the lock stays until it really finishes.
            if fut.done():
                lock.release()
            else:
                fut.add_done_callback(lambda f: (f.exception() if not f.cancelled() else None, lock.release()))

    async def _read(self, tv: Any) -> TvCheck:
        def action() -> TvCheck:
            check, app = _in_cast(tv.host, self._connect_timeout, lambda cast: _classify(cast.status))
            log.info("tv=%s state=%s power=%s app=%s", tv.id, check.state.value, check.power, app)
            return check

        return await self._run(tv.id, action)

    async def check(self, tv: Any) -> TvCheck:
        return await self._read(tv)

    async def playback(self, tv: Any, playlist: str) -> Playback:
        # shortcut: one connection per reading; a held connection would save a TLS handshake per poll, upgrade if polling proves heavy.
        def action() -> Playback:
            return _in_cast(tv.host, self._connect_timeout, lambda cast: _read_playback(cast, playlist, self._command_timeout))

        return await self._run(tv.id, action)

    async def replay(self, tv: Any, playlist: str) -> None:
        def action() -> None:
            _in_cast(tv.host, self._connect_timeout, lambda cast: _play(cast, playlist, self._command_timeout))

        await self._run(tv.id, action)
        log.info("tv=%s cast=replayed", tv.id)

    async def wake(self, tv: Any) -> None:
        """A Chromecast wakes itself when media is played, so there is nothing to send."""

    async def launch_if_idle(self, tv: Any, playlist: str) -> TvCheck:
        def action() -> TvCheck:
            def launch(cast: Any) -> TvCheck:
                check, app = _classify(cast.status)
                log.info("tv=%s state=%s power=%s app=%s", tv.id, check.state.value, check.power, app)
                if check.state is TvState.IDLE:
                    _play(cast, playlist, self._command_timeout)
                return check

            return _in_cast(tv.host, self._connect_timeout, launch)

        return await self._run(tv.id, action)

    async def home(self, tv: Any) -> None:
        await self._quit(tv)

    async def end(self, tv: Any) -> None:
        await self._quit(tv)

    async def _quit(self, tv: Any) -> None:
        def action() -> None:
            _in_cast(tv.host, self._connect_timeout, lambda cast: _quit_if_ours(cast, self._command_timeout))

        await self._run(tv.id, action)

    async def start_pairing(self, host: str, protocol: str = "companion") -> Any:
        raise TvUnreachable("nothing to pair")

    async def identify(self, host: str) -> str:
        def action() -> str:
            return _in_cast(host, self._connect_timeout, lambda cast: _friendly_name(host))

        return await self._run(host, action)


_TLS = 8443
_PLAIN = 8008
_EUREKA = "/setup/eureka_info?params=name,device_info,detail"


def _found(host: str, info: dict, **fields: Any) -> Found:
    return Found(Chromecast.kind, host, name=clean_name(info.get("name")) or Chromecast.label, **fields)


async def probe(net: Any, host: str, timeout: float, slots: asyncio.Semaphore) -> Found | None:
    async with slots:
        tls = await net.json("https", host, _TLS, _EUREKA, timeout)
        device = tls.get("device_info") if tls else None
        if isinstance(device, dict):
            caps = device.get("capabilities")
            display = caps.get("display_supported") if isinstance(caps, dict) else None
            return _found(host, tls, possible=display is not True and display is not False,
                          listed=display is not False, device_id=clean_id(device.get("ssdp_udn")))
        plain = await net.json("http", host, _PLAIN, _EUREKA, timeout)
        info = plain if plain is not None else tls
        return None if info is None else _found(host, info, possible=True)


class Chromecast(Device):
    kind = "chromecast"
    label = "Chromecast"
    add_timeout = 16  # connect 10 s + name 4 s + margin
    hooks = ("identify",)
    ports = (_TLS, _PLAIN)
    probe = staticmethod(probe)

    def controller(self, state_dir: str | None) -> ChromecastController:
        return ChromecastController()

    async def match(self, net, host, replies, saved, slots) -> Found | None:
        return replies[self.probe]

    async def read_id(self, net, host, slots) -> str | None:
        async with slots:
            info = await net.json("https", host, _TLS, _EUREKA, net.connect_timeout)
        device = info.get("device_info") if info else None
        return clean_id(device.get("ssdp_udn")) if isinstance(device, dict) else None


DEVICE = Chromecast()
