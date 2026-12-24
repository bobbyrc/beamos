"""Loopback stand-in for a Roku: its ECP server (port 8060) and an AirPlay receiver that runs the real hooked pyatv
player (beamos_web.devices.airplay._Player). Nothing here dials a real address: the ECP server listens on 127.0.0.1 and
dial() maps only this fake's host to it."""

from __future__ import annotations

import asyncio
import socket
from types import SimpleNamespace
from typing import Any

from aiohttp import web
import pyatv.exceptions as pyatv_exceptions
from pyatv.const import Protocol
from pyatv.protocols.airplay.utils import AirPlayFlags

import beamos_web.devices.airplay as airplay

HOME_SCREEN = '<app id="562859" type="home">Roku Dynamic Menu</app>'  # measured on a Roku
AIRPLAY_APP = '<app id="586995" type="appl" version="1.0">AirPlay</app>'  # left on screen after our session closes


async def _no_remote_control() -> None:
    raise pyatv_exceptions.NotSupportedError("a Roku has no remote-control channel")


class _Connection:
    """The RTSP connection pyatv hands the player; the hook wraps connection_lost on it."""

    local_ip = "127.0.0.1"

    def __init__(self) -> None:
        self.transport: object | None = object()
        self.lost: list[Any] = []

    def connection_lost(self, exc: Any) -> None:
        self.lost.append(exc)


class _Protocol:
    """The AirPlay video stream protocol: records commands; the first setRate starts the play."""

    def __init__(self, fake: "FakeRoku") -> None:
        self.fake = fake
        self.url: str | None = None
        self.started = False

    async def setup_video_stream(self, port: int, receiver_id: str, handler: Any) -> None:
        self.fake._handler = handler
        if not self.fake.airplay_starts:
            await asyncio.Event().wait()  # setup never finishes

    async def send_video_command(self, command: dict) -> SimpleNamespace:
        self.fake.commands.append(command)
        if command["type"] == "insertPlayQueueItem":
            self.url = command["item"]["Content-Location"]
        if command["type"] == "setRate" and self.started:
            self.fake.emit("playbackState", "playing")  # a replay brings the video back
        if command["type"] == "setRate" and not self.started:
            self.started = True
            self.fake.plays.append(self.url)
            self.fake.plays_at.append(asyncio.get_running_loop().time())
            self.fake.app = AIRPLAY_APP
            if self.fake.airplay_wakes:
                self.fake.power = "PowerOn"
            index = len(self.fake.plays)
            if (index == 1 and self.fake.startup_kills) or (index == 2 and self.fake.startup_kills_again):
                asyncio.get_running_loop().call_later(self.fake.startup_delay, self.fake.startup, self.fake._current)
        return SimpleNamespace(code=200)


class _Session:
    """What pyatv.connect returns for the AirPlay service."""

    def __init__(self, fake: "FakeRoku", conf: Any) -> None:
        self.fake = fake
        self.conf = conf
        self.conn = _Connection()
        self.protocol = _Protocol(fake)
        self.rtsp = SimpleNamespace(connection=self.conn)
        self.closed = False
        self.metadata = SimpleNamespace(playing=_no_remote_control)
        self.stream = SimpleNamespace(play_url=self.play_url)

    async def play_url(self, url: str) -> None:
        if self.conf.get_service(Protocol.AirPlay).credentials != self.fake.credentials:
            raise pyatv_exceptions.AuthenticationError("not authenticated")
        player = airplay._Player(self.rtsp, self.protocol, "rid")  # reads the watch from the context
        await player.play_url(url)

    def close(self) -> list[asyncio.Future]:
        if not self.closed:
            self.closed = True
            self.fake.sessions_open -= 1
            if self.conn.transport is not None:  # a connection the TV already dropped reports nothing new
                self.conn.transport = None
                self.conn.connection_lost(None)  # a clean close from our side
        done = asyncio.get_running_loop().create_future()
        done.set_result(None)
        return [done]


class FakeRoku:
    def __init__(self) -> None:
        self.host = "192.0.2.50"
        self.power: str | None = "PowerOn"  # None omits the power-mode element
        self.app = HOME_SCREEN  # raw XML of the active app element
        self.screensaver = False
        self.network_access = False  # False: key presses answer 403, as in the default "limited" mode
        self.airplay_wakes = True  # a started AirPlay play sets power to PowerOn
        self.device_info_status = 200
        self.active_app_status = 200
        self.replies: dict[str, bytes] = {}  # path -> raw body that replaces ours (DTDs, bad XML, big bodies)
        self.info: dict[str, Any] = {
            "name": "65in TCL Roku TV",
            "model": "J102X",
            "manufacturer": "TCL",
            "integrator": "Roku",
            "operatingSystem": "RokuOS",
            "deviceID": "AA:BB:CC:00:00:50",
            "features": int(AirPlayFlags.SupportsAirPlayVideoV2),
        }
        self.info_answers = True
        self.credentials = "ROKU-AIRPLAY-SECRET"
        self.airplay_starts = True  # False: the AirPlay setup never finishes
        self.startup_kills = False  # the first play ends with the TV's own start-up (Back-like stop)
        self.startup_kills_again = False  # the second play does
        self.startup_app = HOME_SCREEN  # what the TV shows after its start-up
        self.startup_delay = 0.05
        self.keys: list[str] = []
        self.requests: list[str] = []  # "GET /query/device-info" and so on, for every request
        self.plays: list[str] = []  # playlist URLs the TV started
        self.plays_at: list[float] = []  # loop time each play started
        self.commands: list[dict] = []  # video commands received on the AirPlay session
        self.sessions_open = 0
        self.port = 0
        self._handler: Any = None  # the current player's command handler
        self._current: _Session | None = None
        self._runner: web.AppRunner | None = None

    # ECP

    def _answer(self, path: str, status: int, body: str) -> web.Response:
        raw = self.replies.get(path, body.encode())
        headers = {"Location": "/query/device-info"} if 300 <= status < 400 else None
        return web.Response(status=status, body=raw, content_type="text/xml", headers=headers)

    async def _device_info(self, request: web.Request) -> web.Response:
        self.requests.append("GET /query/device-info")
        power = "" if self.power is None else f"<power-mode>{self.power}</power-mode>"
        body = f"<device-info><model-name>65in TCL Roku TV</model-name>{power}</device-info>"
        return self._answer("/query/device-info", self.device_info_status, body)

    async def _active_app(self, request: web.Request) -> web.Response:
        self.requests.append("GET /query/active-app")
        inner = '<screensaver id="1" type="screensaver">Screensaver</screensaver>' if self.screensaver else self.app
        return self._answer("/query/active-app", self.active_app_status, f"<active-app>{inner}</active-app>")

    async def _keypress(self, request: web.Request) -> web.Response:
        key = request.match_info["key"]
        self.keys.append(key)
        self.requests.append(f"POST /keypress/{key}")
        if not self.network_access:
            return web.Response(status=403)
        if key == "PowerOn":
            self.power = "PowerOn"
        elif key == "Home":
            self.app = HOME_SCREEN
        return web.Response(status=200)

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/query/device-info", self._device_info)
        app.router.add_get("/query/active-app", self._active_app)
        app.router.add_post("/keypress/{key}", self._keypress)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        await web.SockSite(self._runner, sock).start()

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    def dial(self, host: str, port: int) -> tuple[str, int] | None:
        return ("127.0.0.1", self.port) if (host, port) == (self.host, 8060) else None

    # AirPlay /info

    async def fetch_info(self, host: str, port: int = 7000, timeout: float = 5.0) -> dict | None:
        return dict(self.info) if host == self.host and self.info_answers else None

    # AirPlay session (patch "pyatv.connect" with connect)

    async def connect(self, conf: Any, loop: Any) -> _Session:
        session = _Session(self, conf)
        self.sessions_open += 1
        self._current = session
        return session

    def emit(self, type_: str, name: str) -> None:
        self._handler({"type": type_, "name": name})

    def freeze_drop(self) -> None:
        """A relay freeze as the Roku reports it: buffering, then the TV throws our item away."""
        self.emit("playbackState", "loading")
        self.emit("notification", "itemRemoved")

    def startup(self, session: _Session) -> None:
        """The TV's start-up: it switches to startup_app whatever is open; an open session of ours ends as Back does."""
        self.app = self.startup_app
        if session is self._current and not session.closed:
            self.emit("playbackState", "stopped")
            self.close_session()

    def close_session(self, exc: BaseException | None = None) -> None:
        """The TV closes the connection: clean with no exc, an error otherwise."""
        assert self._current is not None
        self._current.conn.connection_lost(exc)
        self._current.conn.transport = None
