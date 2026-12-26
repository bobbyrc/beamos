"""Offline stand-ins: a synthetic relay (aiohttp app) and a scripted TV controller."""

from __future__ import annotations

import asyncio
import os
import secrets
import socket
import stat
import tempfile
import time
from pathlib import Path

from aiohttp import web

from beamos_web.tv import ApprovalError, KeyUnavailable, PairError, Playback, TvCheck, TvCommandFailed, TvNeedsPairing, TvState, TvUnreachable

TOKEN = "test-token"


def unused_origin() -> str:
    """An origin with nothing listening: connections are refused."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


def is_private(path: str | Path, mode: int = 0o600) -> bool:
    """On Windows the state folder's own permissions keep others out, and a file's mode says nothing."""
    return os.name == "nt" or stat.S_IMODE(os.stat(path).st_mode) == mode


def short_socket_dir() -> str:
    """Unix socket paths are limited to ~104 bytes on macOS, so keep the directory short."""
    return tempfile.mkdtemp(dir="/tmp", prefix="bw-")


async def serve_unix(app: web.Application, path: str) -> web.AppRunner:
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.UnixSite(runner, path).start()
    return runner


FIXTURES = Path(__file__).parents[2] / "fixtures" / "tvplayer"  # 1 s MPEG-TS segments


def _new_stream_id() -> str:
    return "s-" + secrets.token_hex(6)


class SyntheticRelay:
    """Implements the service contract. The stream for a browser: device_supported (False: a relay without its
    routes), device_state, device_id, device_error, device_screen, device_sources (the bodies of its POSTs), device_media (the names
    asked for). It becomes ready at the first poll and plays FIXTURES, one a second. Controls: ready_after, fail_with, start_status,
    replace_after, fail_polls (GET polls answered 500), next_response ((status, text) for the next call),
    clients / clients_status / clients_puts (GET and PUT /clients: the allowed-devices list),
    buffer / buffer_status / buffer_puts (the same for /buffer; status 404 is a relay without the route),
    early (a starting stream has an earlyPlaylistUrl), screen (the `screen` of GET /streams/current),
    player (a dict the GET /streams/current body reports as `player`, None for none).
    Plugins: plugin_store (its installed/ folders with relay.cjs are the stream halves), plugin_errors
    (name -> error), reloads (accepted reloads), builtin_plugins (names)."""

    def __init__(self, token: str = TOKEN, live_clock=time.monotonic, segment_seconds: float = 2.0):
        self.token = token
        self.live_clock = live_clock  # the live source's clock: advances while a cast is paused
        self.segment_seconds = segment_seconds
        self.first_sequences: list[int] = []  # per POST: the live-edge segment the new stream starts at
        self.ready_after = 0
        self.fail_with: str | None = None
        self.start_status: int | None = None
        self.replace_after: int | None = None
        self.fail_polls = 0
        self.start_delay = 0.0  # seconds POST waits before answering (the stream is already created)
        self.playlist_override: str | None = None  # playlist URL to report instead of a /live.m3u8 one
        self.next_response: tuple[int, str] | None = None
        self.stop_requests: list[str | None] = []
        self.received_urls: list[str] = []
        self.received_choice_ids: list[str] = []
        self.clients: list[str] | None = None  # the relay's allowed-devices list; None means no restriction
        self.clients_status: int | None = None  # forced status for both /clients methods
        self.clients_puts: list = []  # the clients value of each PUT /clients body
        self.buffer: int | None = None
        self.buffer_status: int | None = None
        self.buffer_puts: list = []
        self.bits_per_second: int | None = None
        self.player: dict | None = None
        self.early = False
        self.waiting = False  # the relay waits for the app to download a browser
        self.screen: str | None = None
        self.playlists: list[str] = []
        self.plugin_store: Path | None = None
        self.plugin_errors: dict[str, str] = {}
        self.reloads = 0
        self.builtin_plugins: list[str] = []
        self._loaded: list[dict] | None = None  # the loaded set; changes only at a reload
        self.device_supported = True
        self.device_state = "idle"
        self.device_id: str | None = None
        self.device_error: str | None = None
        self.device_screen: str | None = None
        self.device_sources: list[dict] = []
        self.device_media: list[str] = []
        self._device_edge = 0
        self.stream_id: str | None = None
        self._state = "idle"
        self._error: str | None = None
        self._polls = 0
        self._replaced = False
        self._playlist: str | None = None

    def _edge(self) -> int:
        return int(self.live_clock() // self.segment_seconds)

    def playlist_window(self, n: int = 3) -> list[int]:
        """Media sequence numbers the current stream would serve now: the last n at the live edge,
        never below the segment the stream started at."""
        if self.stream_id is None or not self.first_sequences:
            return []
        edge = self._edge()
        return list(range(max(edge - n + 1, self.first_sequences[-1]), edge + 1))

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/streams", self._post)
        app.router.add_get("/streams/current", self._get)
        app.router.add_delete("/streams/current", self._delete)
        app.router.add_route("*", "/streams/device", self._device)
        app.router.add_get("/streams/device/{id}/{name}", self._device_file)
        app.router.add_get("/clients", self._get_clients)
        app.router.add_put("/clients", self._put_clients)
        app.router.add_get("/buffer", self._buffer)
        app.router.add_put("/buffer", self._buffer)
        app.router.add_get("/plugins", self._plugins)
        app.router.add_post("/plugins/reload", self._reload)
        return app

    async def _device(self, request: web.Request) -> web.Response:
        if (denied := self._gate(request)) is not None:
            return denied
        if not self.device_supported:
            return web.json_response({"error": "not_found"}, status=404)
        status = 200
        live = self.device_state in ("starting", "ready", "recovering")
        if request.method == "POST":
            if live:
                return web.json_response({"error": "busy"}, status=409)
            self.device_sources.append(await request.json())
            self.device_id, self.device_state, self.device_error = secrets.token_hex(12), "starting", None
            self._device_edge = int(time.monotonic()) - 6
            status = 202
        elif request.method == "DELETE":
            if live and request.query.get("streamId") != self.device_id:
                return web.json_response({"error": "stream_changed"}, status=409)
            self.device_id, self.device_state, self.device_error = None, "idle", None
        elif self.device_state == "starting":
            self.device_state = "ready"
        body = {"state": self.device_state, "error": self.device_error}
        if self.device_id is not None:
            body["streamId"] = self.device_id
        if self.device_screen is not None:
            body["screen"] = self.device_screen
        if self.waiting:
            body["waitingFor"] = "browser"
        return web.json_response(body, status=status)

    async def _device_file(self, request: web.Request) -> web.Response:
        if (denied := self._gate(request)) is not None:
            return denied
        name = request.match_info["name"]
        self.device_media.append(name)
        if request.match_info["id"] != self.device_id or self.device_state in ("idle", "failed"):
            return web.json_response({"error": "not_found"}, status=404)
        if name != "live.m3u8":
            seq = int(name.removesuffix(".ts"))
            return web.Response(body=(FIXTURES / f"{seq % 20:02d}.ts").read_bytes(), content_type="video/mp2t")
        last = int(time.monotonic()) - self._device_edge
        first = max(0, last - 60)
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:1", f"#EXT-X-MEDIA-SEQUENCE:{first}",
                 f"#EXT-X-DISCONTINUITY-SEQUENCE:{max(0, (first - 1) // 20)}"]
        for seq in range(first, last):
            lines += ["#EXT-X-DISCONTINUITY"] if seq and seq % 20 == 0 else []
            lines += ["#EXTINF:1.000,", f"{seq}.ts"]
        return web.Response(text="\n".join([*lines, ""]), content_type="application/vnd.apple.mpegurl")

    def _scan(self) -> list[dict]:
        entries = [{"name": name, "source": "built-in", "loaded": True, "error": None}
                   for name in self.builtin_plugins]
        installed = self.plugin_store / "installed" if self.plugin_store is not None else None
        if installed is not None and installed.is_dir():
            for folder in sorted(installed.iterdir()):
                relay = folder / "relay.cjs"
                if not relay.is_file():
                    continue
                error = self.plugin_errors.get(folder.name)
                if error is None and "THROW" in relay.read_text(encoding="utf-8"):
                    error = "Error: hello can't start"
                entries.append({"name": folder.name, "source": "installed", "loaded": error is None, "error": error})
        return entries

    async def _plugins(self, request: web.Request) -> web.Response:
        if (denied := self._gate(request)) is not None:
            return denied
        if self._loaded is None:
            self._loaded = self._scan()
        return web.json_response({"plugins": self._loaded})

    async def _reload(self, request: web.Request) -> web.Response:
        if (denied := self._gate(request)) is not None:
            return denied
        if self._state not in ("idle", "failed") or self.device_state not in ("idle", "failed"):
            return web.json_response({"error": "busy"}, status=409)
        self.reloads += 1
        self._loaded = self._scan()
        return web.json_response({"plugins": self._loaded})

    async def _get_clients(self, request: web.Request) -> web.Response:
        if (denied := self._gate(request)) is not None:
            return denied
        if self.clients_status is not None:
            return web.json_response({"error": "forced"}, status=self.clients_status)
        return web.json_response({"clients": self.clients})

    async def _put_clients(self, request: web.Request) -> web.Response:
        if (denied := self._gate(request)) is not None:
            return denied
        body = await request.json()
        self.clients_puts.append(body["clients"])
        if self.clients_status is not None:
            return web.json_response({"error": "forced"}, status=self.clients_status)
        self.clients = body["clients"]
        return web.json_response({"clients": self.clients})

    async def _buffer(self, request: web.Request) -> web.Response:
        if (denied := self._gate(request)) is not None:
            return denied
        size = (await request.json())["megabytes"] if request.method == "PUT" else self.buffer
        if request.method == "PUT":
            self.buffer_puts.append(size)
        if self.buffer_status is not None:
            return web.json_response({"error": "forced"}, status=self.buffer_status)
        if size is not None and not 64 <= size <= 512:
            return web.json_response({"error": "invalid_request"}, status=400)
        self.buffer = size
        return web.json_response({"megabytes": size, "inUse": size or 256, "automatic": 256, "min": 64, "max": 512,
                                  "automaticSeconds": 120, "maxSeconds": 1800, "bitsPerSecond": self.bits_per_second,
                                  "unlistedSeconds": self.bits_per_second and 24})

    def _gate(self, request: web.Request) -> web.Response | None:
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return web.json_response({"error": "auth"}, status=401)
        if self.next_response is not None:
            status, text = self.next_response
            self.next_response = None
            return web.Response(status=status, text=text, content_type="application/json")
        return None

    def _body(self, state: str) -> dict:
        body: dict = {"state": state, "error": self._error if state == "failed" else None}
        if state != "idle":
            body["streamId"] = self.stream_id
        if state == "ready":
            body["playlistUrl"] = self._playlist
        if state == "starting" and self.waiting:
            body["waitingFor"] = "browser"
        elif state == "starting" and self.early:
            body["earlyPlaylistUrl"] = self._playlist
        if self.screen is not None:
            body["screen"] = self.screen
        if self.player is not None:
            body["player"] = self.player
        return body

    async def _post(self, request: web.Request) -> web.Response:
        if (denied := self._gate(request)) is not None:
            return denied
        body = await request.json()
        if self.start_status is not None:
            return web.json_response({"error": "refused"}, status=self.start_status)
        if self.stream_id is not None and self._state != "failed":
            return web.json_response({"error": "busy"}, status=409)
        if "choiceId" in body:
            self.received_choice_ids.append(body["choiceId"])
        else:
            self.received_urls.append(body["url"])
        self.stream_id = _new_stream_id()
        self._playlist = self.playlist_override or f"http://192.0.2.5:18763/{secrets.token_hex(8)}/live.m3u8"
        self.playlists.append(self._playlist)
        self.first_sequences.append(self._edge())
        self._polls = 0
        self._replaced = False
        self._state = "starting"
        self._error = None
        if self.start_delay:
            await asyncio.sleep(self.start_delay)
        return web.json_response(self._body("starting"), status=202)

    async def _get(self, request: web.Request) -> web.Response:
        if (denied := self._gate(request)) is not None:
            return denied
        self._polls += 1
        if self.fail_polls > 0:
            self.fail_polls -= 1
            return web.json_response({"error": "boom"}, status=500)
        if self._state not in ("idle", "failed"):  # a failed stream stays failed until a new start
            if self.replace_after is not None and self._polls > self.replace_after and not self._replaced:
                self.stream_id = _new_stream_id()
                self._replaced = True
            if self.fail_with is not None:
                self._state, self._error = "failed", self.fail_with
            elif self._polls > self.ready_after:
                self._state = "ready"
        return web.json_response(self._body(self._state))

    async def _delete(self, request: web.Request) -> web.Response:
        if (denied := self._gate(request)) is not None:
            return denied
        stream_id = request.query.get("streamId")
        self.stop_requests.append(stream_id)
        if self.stream_id is not None and stream_id != self.stream_id:
            return web.json_response({"error": "stream_changed"}, status=409)
        self.stream_id = None
        self._state = "idle"
        self._error = None
        return web.json_response(self._body("idle"))


class FakeTv:
    """Scripted TvController. Each check or launch_if_idle consumes one state; the last repeats.
    playback() reads `playbacks` the same way (the last reading repeats; empty means playing with no position).
    replay() is recorded in `replays`; with replay_heals the next reading is playing at a new position.
    Fire TV: start_pairing(host, "adb") gives a FakeApproval (approve_after polls, None never approves;
    approval_error is raised instead); needs_pairing(tv) is true for ids in needs_pairing_ids, and such a TV
    raises TvNeedsPairing from check, wake and launch_if_idle. use_relay() records the callable it is given."""

    def __init__(self, states: list[TvState], *, unreachable: bool = False,
                 launch_raises: bool = False, delay: float = 0.0, busy_tvs: set[str] | None = None,
                 home_raises: bool = False, pair_pin: str = "1234", pair_unreachable: bool = False,
                 cast_names: dict[str, str] | None = None, airplay_pin: str = "5678",
                 drop_after: float | None = None, recover_fails: int = 0, replay_heals: bool = False,
                 approve_after: int | None = 3, approval_error: str | None = None,
                 needs_pairing_ids: set[str] | None = None):
        self._states = list(states)
        self.unreachable = unreachable
        self.launch_raises = launch_raises
        self.delay = delay
        self.busy_tvs = set(busy_tvs or ())  # TV ids that always report BUSY and never launch
        self.home_raises = home_raises
        self.pair_pin = pair_pin
        self.airplay_pin = airplay_pin
        self.pair_unreachable = pair_unreachable
        self.key_unavailable = False
        self.cast_names = dict(cast_names or {})  # host -> Chromecast friendly name
        self.drop_after = drop_after  # seconds after the first successful launch when the AirPlay session drops
        self.recover_fails = recover_fails  # launch calls that raise TvUnreachable right after a drop
        self.closed = False
        self.playbacks: list[Playback] = []  # readings the player reports, consumed like the states
        self.playback_unreachable = False
        self.replay_heals = replay_heals
        self.replays: list[str] = []  # tv ids, one per replay call
        self.readings = 0
        self._dropped = False
        self._gone = False  # set by a drop, cleared by the next successful launch
        self._fails_left = 0
        self.launched: list[tuple[str, str]] = []  # (tv id, plain playlist URL)
        self.launch_calls = 0
        self.homed: list[str] = []
        self.ended: list[str] = []
        self.identified: list[str] = []
        self.pairings: list[FakePairing] = []
        self.approve_after = approve_after
        self.approval_error = approval_error
        self.needs_pairing_ids = set(needs_pairing_ids or ())
        self.approvals: list[FakeApproval] = []
        self.relay_sources: list = []
        self.wake_calls = 0
        self.check_calls = 0

    def _drop(self) -> None:
        """Simulates the TV's AirPlay session ending without Beamos ending it."""
        self._gone = True
        self.playbacks = [Playback("gone")]

    async def close(self) -> None:
        self.closed = True

    def _next(self) -> TvState:
        return self._states.pop(0) if len(self._states) > 1 else self._states[0]

    @staticmethod
    def _check(state: TvState) -> TvCheck:
        flags = {TvState.IDLE: 0, TvState.BUSY: 2}.get(state)
        return TvCheck(state=state, power="off" if state is TvState.ASLEEP else "on", flags=flags)

    async def _pause(self) -> None:
        if self.unreachable:
            raise TvUnreachable("unreachable")
        if self.delay:
            await asyncio.sleep(self.delay)

    def _key_check(self, tv) -> None:
        if tv.id in self.needs_pairing_ids:
            raise TvNeedsPairing("The TV no longer accepts our key.")

    def use_relay(self, current) -> None:
        self.relay_sources.append(current)

    def needs_pairing(self, tv) -> bool:
        return tv.id in self.needs_pairing_ids

    async def check(self, tv) -> TvCheck:
        self.check_calls += 1
        self._key_check(tv)
        await self._pause()
        if tv.id in self.busy_tvs:
            return self._check(TvState.BUSY)
        return self._check(self._next())

    async def wake(self, tv) -> None:
        self._key_check(tv)
        await self._pause()
        self.wake_calls += 1

    async def launch_if_idle(self, tv, playlist: str) -> TvCheck:
        self._key_check(tv)
        await self._pause()
        self.launch_calls += 1
        if self._fails_left > 0:
            self._fails_left -= 1
            raise TvUnreachable("dropped")
        if tv.id in self.busy_tvs:
            return self._check(TvState.BUSY)
        state = self._next()
        if state is TvState.IDLE:
            if self.launch_raises:
                raise TvCommandFailed("launch")
            self.launched.append((tv.id, playlist))
            if self._gone:  # a successful relaunch after a drop: playing again
                self._gone = False
                self.playbacks = []
            if self.drop_after is not None and not self._dropped:
                self._dropped = True
                self._fails_left = self.recover_fails
                asyncio.get_running_loop().call_later(self.drop_after, self._drop)
        return self._check(state)

    async def playback(self, tv, playlist: str) -> Playback:
        self.readings += 1
        if self.playback_unreachable:
            raise TvUnreachable("unreachable")
        if not self.playbacks:
            return Playback("playing", None)
        if len(self.playbacks) > 1:
            return self.playbacks.pop(0)
        return self.playbacks[0]

    async def replay(self, tv, playlist: str) -> None:
        await self._pause()
        self.replays.append(tv.id)
        if self.replay_heals:
            self.playbacks = [Playback("playing", 1000.0 + len(self.replays))]

    async def home(self, tv) -> None:
        await self._pause()
        if self.home_raises:
            raise TvCommandFailed("home")
        self.homed.append(tv.id)

    async def end(self, tv) -> None:
        await self._pause()
        self.ended.append(tv.id)

    async def identify(self, host: str) -> str:
        self.identified.append(host)
        await self._pause()
        if host not in self.cast_names:
            raise TvUnreachable("no cast device")
        return self.cast_names[host]

    async def start_pairing(self, host: str, protocol: str = "companion") -> FakePairing | FakeApproval:
        if self.key_unavailable:
            raise KeyUnavailable()
        if self.pair_unreachable:
            raise PairError("No Fire TV answered at that address." if protocol == "adb"
                            else "No Apple TV answered at that address.")
        await self._pause()
        if protocol == "adb":
            approval = FakeApproval(f"adb-{host}", self.approve_after, self.approval_error)
            self.approvals.append(approval)
            return approval
        pin = self.pair_pin if protocol == "companion" else self.airplay_pin
        pairing = FakePairing(identifier=f"id-{host}", pin=pin, protocol=protocol)
        self.pairings.append(pairing)
        return pairing


class FakeApproval:
    """An adb pairing: approved from the approve_after-th poll on (None: never). error is raised instead."""

    def __init__(self, identifier: str, approve_after: int | None, error: str | None = None):
        self.identifier = identifier
        self.approve_after = approve_after
        self.error = error
        self.polls = 0
        self.closed = False

    async def approved(self) -> bool:
        self.polls += 1
        if self.error is not None:
            raise ApprovalError(self.error)
        return self.approve_after is not None and self.polls >= self.approve_after

    async def close(self) -> None:
        self.closed = True


class FakePairing:
    """A pairing session: finish(pin) succeeds only with the TV's PIN."""

    def __init__(self, identifier: str, pin: str, protocol: str = "companion"):
        self.identifier = identifier
        self.pin = pin
        self.protocol = protocol
        self.closed = False
        self.finished = False
        self.credentials = "FAKE-CREDS-" + secrets.token_hex(8)

    async def finish(self, pin: str) -> str:
        if pin != self.pin:
            raise PairError("Pairing was not accepted by the TV.")
        self.finished = True
        return self.credentials

    async def close(self) -> None:
        self.closed = True
