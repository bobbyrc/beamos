"""AirPlay video, shared by Apple TV and Roku: always use pyatv's video-v2 player and report how playback ended.

The pinned pyatv (upstream pull request #2941) picks AirPlayVideoV2Player only when a TV lacks video v1, but
Apple TVs advertise both and the v1 path only shows a spinner. Importing this module fails loudly if a pyatv
bump removes what it patches, so the spinner can't come back silently."""
from __future__ import annotations

import asyncio, contextvars, io, ipaddress, logging, plistlib, re
from dataclasses import dataclass
from typing import Any
import aiohttp
import pyatv
import pyatv.exceptions as pyatv_exceptions
from pyatv.conf import AppleTV, ManualService
from pyatv.const import DeviceState, Protocol
from pyatv.core.mdns import decode_value
from pyatv.support.dns import parse_txt_dict
import pyatv.protocols.airplay as _airplay
from pyatv.support.http import HttpConnection
import pyatv.protocols.airplay.player as _player_module
from pyatv.protocols.airplay.utils import AirPlayFlags, parse_features

from beamos_web.devices.base import Device
from beamos_web.tv import AirPlayRefused, Playback, TvCommandFailed, TvConfig, TvUnreachable

log = logging.getLogger("beamos_web")

PYATV_ERRORS = tuple(
    obj
    for obj in vars(pyatv_exceptions).values()
    if isinstance(obj, type) and issubclass(obj, Exception)
)

def _require(ok: bool, what: str) -> None:
    if not ok:
        raise RuntimeError(f"pinned pyatv lacks {what}; Apple TV playback would fail (see requirements.in)")

_Base = getattr(_airplay, "AirPlayVideoV2Player", None)
_require(isinstance(_Base, type), "pyatv.protocols.airplay.AirPlayVideoV2Player")
_require(callable(getattr(_airplay, "_video_v2_only", None)), "pyatv.protocols.airplay._video_v2_only")
for _name in ("_handle_command", "_wait_for_media_to_end", "_send"):
    _require(callable(getattr(_Base, _name, None)), f"AirPlayVideoV2Player.{_name}")
_require(callable(getattr(_player_module, "_queue_item", None)), "pyatv.protocols.airplay.player._queue_item")
# play_url returns normally when this connection closes, whatever the reason; the hook keeps the reason pyatv drops.
_require(callable(getattr(HttpConnection, "connection_lost", None)), "pyatv.support.http.HttpConnection.connection_lost")

_NAME = re.compile(r"[A-Za-z]{1,40}")
# Seen on a real Apple TV during a relay freeze: loading/playbackBufferEmpty ... timeJumped, playing.
_RECEIVER_STATES = {
    ("playbackState", "loading"): "buffering",
    ("notification", "playbackBufferEmpty"): "buffering",
    ("playbackState", "playing"): "playing",
    ("playbackState", "paused"): "paused",
}
_MAX_EVENTS = 50

class Watch:
    """What one play_url call reports back: started once the TV took the play commands; left if the TV said playback stopped.
    player is the live pyatv player, so replay() can send commands on it; events are receiver command names since the last take."""
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.left = False
        self.player: _Player | None = None
        self.events: list[str] = []
        # The receiver's own playback state, from its commands in arrival order: "buffering" from playbackState:loading
        # or playbackBufferEmpty until playbackState:playing (or paused). playbackLikelyToKeepUp doesn't clear it: the TV
        # sends it just before BufferEmpty when a stall starts.
        self.receiver: str | None = None
        self.closed = False  # the TV connection closed (play_url then returns normally)
        self.close_error: str | None = None  # exception class name when it closed with an error
        self.removed = False  # the TV dropped our item from its queue; only a replay brings the video back (Roku)

    def take_events(self) -> tuple[str, ...]:
        names = tuple(dict.fromkeys(self.events))
        self.events.clear()
        return names

WATCH: contextvars.ContextVar[Watch | None] = contextvars.ContextVar("beamos_airplay_watch", default=None)

class _Player(_Base):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._watch = WATCH.get()
        if self._watch is not None:
            self._watch.player = self
            conn = getattr(self.rtsp, "connection", None)
            if conn is not None:
                original, watch = conn.connection_lost, self._watch

                def connection_lost(exc: Any) -> None:
                    watch.closed = True
                    watch.close_error = None if exc is None else type(exc).__name__
                    original(exc)

                conn.connection_lost = connection_lost  # asyncio calls the protocol's attribute, so pyatv still runs
    def _handle_command(self, command: dict) -> None:
        if self._watch is not None:
            kind, name = command.get("type"), command.get("name")
            if isinstance(kind, str) and isinstance(name, str) and _NAME.fullmatch(kind) and _NAME.fullmatch(name):
                self._watch.events.append(f"{kind}:{name}")
                del self._watch.events[:-_MAX_EVENTS]
            if (kind, name) == ("playbackState", "stopped"):
                self._watch.left = True
            if (kind, name) == ("notification", "itemRemoved"):
                self._watch.removed = True
            elif (kind, name) == ("playbackState", "playing"):
                self._watch.removed = False
            state = _RECEIVER_STATES.get((kind, name))
            if state is not None:
                self._watch.receiver = state
        super()._handle_command(command)
    async def _wait_for_media_to_end(self) -> None:
        if self._watch is not None:
            self._watch.started.set()
        await super()._wait_for_media_to_end()

async def replay(watch: Watch, url: str) -> None:
    """Send the play commands the pinned player sends in play_url, again, on the open session."""
    player = watch.player
    if player is None:
        raise RuntimeError("no player")
    await player._send({"type": "insertPlayQueueItem", "item": _player_module._queue_item(url, 0)})
    await player._send({"type": "setProperty", "property": "actionAtItemEnd", "value": 1})
    await player._send({"type": "setRate", "rate": 1.0})

def _video_v2(service: Any) -> bool:
    return AirPlayFlags.SupportsAirPlayVideoV2 in parse_features(service.properties.get("features", "0x0"))

_airplay._video_v2_only = _video_v2
_airplay.AirPlayVideoV2Player = _Player

# Apple TVs serve AirPlay on this fixed port; pyatv takes the port from the service, so no setting is needed.
PORT = 7000
_INFO_TIMEOUT = 5.0

def properties_from_info(info: Any) -> dict[str, str] | None:
    """The AirPlay service properties a scan would have found, from the TV's GET /info plist; None if unusable.

    txtAirPlay is the TV's own mDNS TXT record, so it is used as is. The top-level keys fill any gap,
    converted to the record's forms (features "0xLOW,0xHIGH", flags hex)."""
    if not isinstance(info, dict):
        return None
    props: dict[str, str] = {}
    txt = info.get("txtAirPlay")
    if isinstance(txt, bytes):
        try:
            props = {k.lower(): decode_value(v) for k, v in parse_txt_dict(io.BytesIO(txt), len(txt)).items()}
        except Exception:
            props = {}
    features = info.get("features")
    if "features" not in props and isinstance(features, int) and 0 <= features < 1 << 64:
        props["features"] = f"0x{features & 0xFFFFFFFF:X},0x{features >> 32:X}"
    flags = info.get("statusFlags")
    if "flags" not in props and isinstance(flags, int) and flags >= 0:
        props["flags"] = f"0x{flags:X}"
    for key, src in (("model", "model"), ("deviceid", "deviceID"), ("srcvers", "sourceVersion")):
        if key not in props and isinstance(info.get(src), str):
            props[key] = info[src]
    try:
        parse_features(props.get("features", ""))
    except ValueError:
        return None
    return props

async def fetch_info(host: str, port: int = PORT, timeout: float = _INFO_TIMEOUT) -> Any:
    """GET /info from the TV's AirPlay port; None if it can't be read. The TV refuses (403) a non-AirPlay User-Agent."""
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.get(f"http://{host}:{port}/info", headers={"User-Agent": "AirPlay/320.20"}) as resp:
                if resp.status != 200:
                    return None
                return plistlib.loads(await resp.read())
    except Exception:
        return None

async def config(host: str, scan: bool = True) -> AppleTV | None:
    """AirPlay config for the Apple TV at host: from a scan, or built from GET /info when a scan is skipped
    (a TV saved with companion_port, on another network segment) or finds nothing. None if neither works."""
    if scan:
        confs = await asyncio.wait_for(
            pyatv.scan(asyncio.get_running_loop(), hosts=[host], protocol=Protocol.AirPlay, timeout=5), 10)
        if confs:
            return confs[0]
    props = properties_from_info(await fetch_info(host))
    if props is None:
        return None
    conf = AppleTV(ipaddress.ip_address(host), host)
    conf.add_service(ManualService(props.get("deviceid") or host, Protocol.AirPlay, PORT, props))
    return conf


@dataclass
class _Play:
    task: asyncio.Task
    atv: Any
    watch: Watch
    closing: bool = False


def _viewer_ended(clean_close: bool, probe_ok: bool) -> bool:
    """A play session that ended without an error: the viewer ended it on the TV (Back, sleep, another app) only if
    the connection closed cleanly and the TV still answers. Anything else is a lost connection, to be reconnected.
    Verified on a real Apple TV: Back is a clean close from a TV that answers."""
    return clean_close and probe_ok


class AirPlayController:
    """AirPlay playback shared by Apple TV and Roku: one player session per TV, ended by the viewer or by us."""

    def __init__(self, connect_timeout: float = 10.0, play_wait: float = 15.0) -> None:
        self._connect_timeout = connect_timeout
        self._play_wait = play_wait
        self._plays: dict[str, _Play] = {}
        self._ended: dict[str, str] = {}  # last session's outcome per TV: "stopped" (viewer) or "gone"
        self._ending: dict[str, asyncio.Task] = {}  # a session that just closed, while its end is being classified
        self._closers: set[asyncio.Task] = set()

    async def _start_play(self, tv: TvConfig, playlist: str, scan: bool) -> None:
        """Play over AirPlay on its own connection; returns once the TV has taken the play commands."""
        loop = asyncio.get_running_loop()
        await self._stop_play(tv.id)
        began = loop.time()
        try:
            conf = await config(tv.host, scan=scan)
            located = loop.time()
            if conf is None:
                raise TvUnreachable("airplay service not found")
            if not conf.set_credentials(Protocol.AirPlay, tv.airplay_credentials):
                raise TvUnreachable("no airplay service")
            atv = await asyncio.wait_for(pyatv.connect(conf, loop), self._connect_timeout)
        except (*PYATV_ERRORS, OSError, asyncio.TimeoutError):
            raise TvUnreachable("airplay connect failed") from None

        connected = loop.time()
        watch = Watch()
        task: asyncio.Task | None = None
        try:
            token = WATCH.set(watch)
            try:
                task = loop.create_task(atv.stream.play_url(playlist))  # copies the context, so the player sees watch
            finally:
                WATCH.reset(token)
            waiter = loop.create_task(watch.started.wait())
            try:
                await asyncio.wait({task, waiter}, timeout=self._play_wait, return_when=asyncio.FIRST_COMPLETED)
            finally:
                waiter.cancel()
        except asyncio.CancelledError:
            await self._abandon(task, atv)
            raise
        except Exception:
            await self._abandon(task, atv)
            raise TvCommandFailed("launch failed") from None
        if not watch.started.is_set():
            # Read the reason before _abandon: an AuthenticationError means the TV no longer accepts our key.
            refused = (task.done() and not task.cancelled()
                       and isinstance(task.exception(), pyatv_exceptions.AuthenticationError))
            await self._abandon(task, atv)
            if refused:
                raise AirPlayRefused("launch failed")
            raise TvCommandFailed("launch failed")
        play = _Play(task, atv, watch)
        self._plays[tv.id] = play
        task.add_done_callback(lambda _: self._play_done(tv.id, tv.host, play))
        log.info("tv=%s airplay=playing locate=%.1f connect=%.1f accept=%.1f", tv.id,
                 located - began, connected - located, loop.time() - connected)

    async def _abandon(self, task: asyncio.Task | None, atv: Any) -> None:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self._close_atv(atv)

    def _play_done(self, tv_id: str, host: str, play: _Play) -> None:
        if self._plays.get(tv_id) is play:
            del self._plays[tv_id]
        failed = play.task.cancelled() or play.task.exception() is not None
        if play.closing:
            return
        self._spawn(self._close_atv(play.atv))
        if failed or play.watch.left:
            self._settle_end(tv_id, "stopped" if not failed else "gone", "left" if not failed else "failed")
            return
        # play_url returned normally: the TV ended the player, or the connection was lost. Probe before deciding.
        self._ending[tv_id] = asyncio.get_running_loop().create_task(self._classify_end(tv_id, host, play.watch))

    async def _classify_end(self, tv_id: str, host: str, watch: Watch) -> None:
        probe_ok = await fetch_info(host, timeout=3.0) is not None
        close = "none" if not watch.closed else "clean" if watch.close_error is None else f"error:{watch.close_error}"
        log.info("tv=%s airplay=closed close=%s probe=%s", tv_id, close, "ok" if probe_ok else "none")
        stopped = _viewer_ended(watch.closed and watch.close_error is None, probe_ok)
        self._ending.pop(tv_id, None)
        self._settle_end(tv_id, "stopped" if stopped else "gone", "left" if stopped else "dropped")

    def _settle_end(self, tv_id: str, outcome: str, word: str) -> None:
        self._ended[tv_id] = outcome
        log.info("tv=%s airplay=%s", tv_id, word)  # never log the exception: it can hold receiver data

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._closers.add(task)
        task.add_done_callback(self._closers.discard)

    async def _stop_play(self, tv_id: str) -> None:
        ending = self._ending.pop(tv_id, None)
        if ending is not None:
            ending.cancel()
        self._ended.pop(tv_id, None)
        play = self._plays.pop(tv_id, None)
        if play is None:
            return
        play.closing = True
        await self._close_atv(play.atv)  # closing our connection makes the TV leave the player
        play.task.cancel()
        await asyncio.wait({play.task}, timeout=5)
        log.info("tv=%s airplay=ended", tv_id)

    async def _close_atv(self, atv: Any) -> None:
        try:
            await asyncio.gather(*atv.close(), return_exceptions=True)
        except Exception:
            pass

    async def playback(self, tv: TvConfig, playlist: str) -> Playback:
        ending = self._ending.get(tv.id)
        if ending is not None:
            await asyncio.wait({ending})  # at most the 3 s probe; never raises, even if it was cancelled
        play = self._plays.get(tv.id)
        if play is None:
            return Playback(self._ended.get(tv.id, "gone"))
        events = play.watch.take_events()
        # The receiver's own state is the stall signal: during a relay freeze the remote-control channel kept
        # reporting Playing with a moving position while the TV sat in playbackState:loading.
        receiver_buffering = play.watch.receiver == "buffering"
        try:
            playing = await asyncio.wait_for(play.atv.metadata.playing(), 5)
        except Exception:  # no readable state: the policy treats a playing session as progressing
            return Playback("buffering" if receiver_buffering else "playing", None, events)
        position = None
        if playing.device_state is DeviceState.Paused:
            state = "paused"  # the viewer's pause wins, as before
        elif receiver_buffering or playing.device_state in (DeviceState.Loading, DeviceState.Seeking):
            state = "buffering"
        else:
            # Idle/Stopped may just mean the remote-control channel doesn't describe AirPlay video: no reading, not a stall.
            state = "playing"
            if playing.device_state is DeviceState.Playing and playing.position is not None:
                position = float(playing.position)
        return Playback(state, position, events)

    async def replay(self, tv: TvConfig, playlist: str) -> None:
        play = self._plays.get(tv.id)
        if play is None:
            raise TvCommandFailed("no session")
        try:
            await asyncio.wait_for(replay(play.watch, playlist), 10)
        except Exception:
            raise TvCommandFailed("replay failed") from None
        log.info("tv=%s airplay=replayed", tv.id)

    async def close(self) -> None:
        for tv_id in list(self._plays) + list(self._ending):
            await self._stop_play(tv_id)
        await asyncio.gather(*self._closers, return_exceptions=True)

    async def end(self, tv: TvConfig) -> None:
        await self._stop_play(tv.id)


async def probe(net: Any, host: str, timeout: float, slots: asyncio.Semaphore) -> dict | None:
    """The AirPlay /info reply of an address, when it names a model."""
    async with slots:
        body = await net.get("http", host, PORT, "/info", {"User-Agent": "AirPlay/320.20"}, timeout)
    try:
        info = plistlib.loads(body) if body else None
    except Exception:
        return None
    return info if isinstance(info, dict) and isinstance(info.get("model"), str) else None


class AirPlayDevice(Device):
    """What every kind that plays over AirPlay shares."""

    credential = "airplay_credentials"
    hooks = ("close",)
    ports = (PORT,)
    probe = staticmethod(probe)
