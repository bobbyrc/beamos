"""Fire TV control over ADB, the TV's developer port. Each operation opens one connection, runs a few fixed shell commands and closes it. The player page reports its own state to the relay; ADB only answers which app has focus and sends the sound key."""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Coroutine, NoReturn

from adb_shell.adb_device_async import AdbDeviceAsync
from adb_shell.auth import keygen
from adb_shell.exceptions import AdbTimeoutError, TcpTimeoutException
from adb_shell.transport.tcp_transport_async import TcpTransportAsync
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa, utils

from beamos_web.devices import airplay
from beamos_web.devices.base import Device, Found, PairStep
from beamos_web.files import write_private
from beamos_web.relay import RelayError
from beamos_web.tv import ApprovalError, KeyUnavailable, PairError, Playback, TvCheck, TvCommandFailed, TvNeedsPairing, TvState, TvUnreachable

log = logging.getLogger("beamos_web")
logging.getLogger("adb_shell").setLevel(logging.WARNING)  # it logs every packet, which includes the player URL

KEY_FILE = "adb-key"
ADB_PORT = 5555
APPROVAL_TTL = 90.0  # a pairing waits this long for Allow on the TV
CONNECT_TIMEOUT = 5.0
COMMAND_TIMEOUT = 5.0
CLOSE_TIMEOUT = 2.0
MAX_SERIAL_READ = 64 * 1024  # bytes a serial read may take from the TV; a serial is a few bytes
STALE_AFTER = 15.0
PAGE_WAIT = 18.0
LAUNCH_BUDGET = 25.0  # cast.py gives a launch 30 s; the page wait must end before that
WAKE_WAIT = 10.0
POLL = 0.5
SOUND_WAIT = 20.0
SOUND_ACK = 3.0
SOUND_GAP = 1.0  # a retry needs a report from at least this long after the press
SOUND_TRIES = 3
HOME_WAIT = 2.0
VERIFY_TRIES = 6
VERIFY_GAP = 1.0
LAUNCHER = "com.amazon.tv.launcher"
SILK = "com.amazon.cloud9"  # the browser the player opens in
IN_USE = {3, 4, 5, 6, 8, 9, 10, 11}  # PlaybackState codes that mean something is playing or loading
SOUND_STATES = ("playing", "buffering", "paused")
REPORT_STATES = ("loading", "playing", "buffering", "paused", "error", "left")

_STATE = "dumpsys power | grep mWakefulness=; echo beamos-1; dumpsys window | grep mCurrentFocus; echo beamos-2; dumpsys media_session"
_FOCUS = "dumpsys window | grep mCurrentFocus"
_WAKE = "input keyevent KEYCODE_WAKEUP"
_IF_SILK = "dumpsys window | grep mCurrentFocus | grep -q ' com.amazon.cloud9/' && {} && echo beamos-sent || echo beamos-skipped"
_OPEN = "am start -n com.amazon.cloud9/com.google.android.apps.chrome.IntentDispatcher -a android.intent.action.VIEW -d '{}'"
_PLAY_PAUSE = "input keyevent KEYCODE_MEDIA_PLAY_PAUSE"  # Enter does not reach the page after the TV has slept
_HOME = "input keyevent KEYCODE_HOME"
_SERIAL = "getprop ro.serialno"

_HOST = r"(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,252}))"
_PLAYLIST = re.compile(rf"(http://{_HOST}:([0-9]{{1,5}})/[0-9a-f]{{64}})/live\.m3u8")
_PLAYER = re.compile(rf"http://{_HOST}:([0-9]{{1,5}})/[0-9a-f]{{64}}/player")
_WAKEFULNESS = re.compile(r"^\s*mWakefulness=(\w+)", re.M)
_FOCUS_RE = re.compile(r"mCurrentFocus=Window\{\S+ u\d+ ([A-Za-z0-9_.]+)/")
_PACKAGE = re.compile(r"^\s*package=(\S+)", re.M)
_ACTIVE = re.compile(r"\bactive=(true|false)")
_NO_SESSIONS = re.compile(r"media session|have 0 sessions", re.I)
_PLAY_STATE = re.compile(r"state=PlaybackState \{state=(?:\w+\()?(\d+)")


def player_url(playlist: str) -> str:
    """The player page URL for a relay playlist; anything else is refused before it reaches the TV's shell."""
    m = _PLAYLIST.fullmatch(playlist)
    url = m.group(1) + "/player" if m else ""
    p = _PLAYER.fullmatch(url)
    if p is None or int(p.group(1)) > 65535:
        raise TvCommandFailed("playlist is not a relay URL")
    return url


class _KeyRefused(Exception):
    """The TV does not accept our key. Internal: callers see TvNeedsPairing."""


class _ApprovalTimeout(Exception):
    """Nobody chose Allow on the TV in time. Internal: callers see ApprovalError."""


class _Signer:
    """Signs the TV's ADB challenge with our RSA key, the way the adb tool does."""

    def __init__(self, path: Path) -> None:
        self._key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        self._public = base64.b64encode(keygen.encode_pubkey(str(path))) + b" beamos@beamos"

    def Sign(self, data: bytes) -> bytes:
        return self._key.sign(data, padding.PKCS1v15(), utils.Prehashed(hashes.SHA1()))

    def GetPublicKey(self) -> bytes:
        return self._public


def _new_key_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


class _Transport(TcpTransportAsync):
    def __init__(self, host: str, port: int = ADB_PORT, *, max_read: int | None = None) -> None:
        super().__init__(host, port)
        self._budget = max_read  # None: no limit on what the TV may send

    async def bulk_read(self, numbytes: int, transport_timeout_s: float) -> bytes:
        data = await super().bulk_read(numbytes, transport_timeout_s)
        if not data:  # the TV closed the socket; the library would spin on b'' and freeze the event loop
            raise ConnectionResetError("closed by the TV")
        if self._budget is not None:
            self._budget -= len(data)
            if self._budget < 0:
                raise ConnectionError("the TV sent more than the budget")
        return data


class _Session:
    def __init__(self, device: AdbDeviceAsync, transport: _Transport) -> None:
        self._device = device
        self._transport = transport

    async def shell(self, command: str) -> str:
        return await self._device.shell(command, transport_timeout_s=COMMAND_TIMEOUT, read_timeout_s=COMMAND_TIMEOUT)

    async def close(self) -> None:
        await _close_transport(self._transport)


async def _close_transport(transport: _Transport) -> None:
    try:
        await asyncio.wait_for(transport.close(), CLOSE_TIMEOUT)
    except Exception:  # closing must never raise into the caller
        pass


async def _adb_connect(
    host: str, signer: _Signer, on_prompt: Callable[[], None] | None, timeout: float, port: int = ADB_PORT,
    max_read: int | None = None,
) -> _Session:
    transport = _Transport(host, port, max_read=max_read)
    device = AdbDeviceAsync(transport, default_transport_timeout_s=CONNECT_TIMEOUT, banner=b"beamos")
    prompted = False

    def auth_callback(_: Any) -> None:
        nonlocal prompted
        if on_prompt is None:  # the library would now send our public key, which puts a prompt on the TV
            raise _KeyRefused()
        prompted = True
        on_prompt()

    auth_timeout = timeout if on_prompt is not None else CONNECT_TIMEOUT
    try:
        await device.connect(
            rsa_keys=[signer],
            transport_timeout_s=CONNECT_TIMEOUT,
            auth_timeout_s=auth_timeout,
            read_timeout_s=max(CONNECT_TIMEOUT, auth_timeout),  # shorter would cut the wait for Allow short
            auth_callback=auth_callback,
        )
    except (AdbTimeoutError, TcpTimeoutException):
        await _close_transport(transport)
        if prompted:
            raise _ApprovalTimeout() from None
        raise
    except BaseException:
        await _close_transport(transport)
        raise
    return _Session(device, transport)


class _Link:
    """Runs fixed commands on one open connection; any failure is a fixed TvUnreachable."""

    def __init__(self, session: Any) -> None:
        self._session = session

    async def run(self, command: str) -> str:
        try:
            return await self._session.shell(command)
        except Exception:
            raise TvUnreachable("adb command failed") from None


def _focus_name(text: str) -> str | None:
    m = _FOCUS_RE.search(text)
    return m.group(1) if m else None


def _sessions(text: str) -> list[tuple[str, bool, int | None]] | None:
    found = list(_PACKAGE.finditer(text))
    if not found:
        # no session lines: "0 sessions" or a media dump with no session is a real answer; anything else is unknown
        return [] if _NO_SESSIONS.search(text) else None
    out = []
    for i, m in enumerate(found):
        block = text[m.start() : found[i + 1].start() if i + 1 < len(found) else len(text)]
        active = _ACTIVE.search(block)
        play = _PLAY_STATE.search(block)
        out.append((m.group(1), bool(active and active.group(1) == "true"), int(play.group(1)) if play else None))
    return out


def _classify(text: str) -> tuple[TvCheck, str]:
    # _STATE prints: power, beamos-1, window focus, beamos-2, media session; each part is read only from its own section
    head, _, rest = text.partition("beamos-1")
    focus_part, _, media = rest.partition("beamos-2")
    word = _WAKEFULNESS.search(head)
    word = word.group(1) if word else ""
    power = "on" if word == "Awake" else "off" if word in ("Asleep", "Dozing", "Dreaming") else "unknown"
    focus = _focus_name(focus_part)
    sessions = _sessions(media)
    playing = [(pkg, st) for pkg, active, st in (sessions or []) if active and st in IN_USE]
    busy = (
        any(pkg != SILK for pkg, _ in playing)
        or (focus is not None and focus not in (LAUNCHER, SILK))
        or (focus == SILK and any(pkg == SILK for pkg, _ in playing))
    )
    if power == "off":
        state_ = TvState.ASLEEP
    elif power == "unknown":
        state_ = TvState.UNKNOWN
    elif busy:
        state_ = TvState.BUSY
    elif focus is None or sessions is None:
        state_ = TvState.UNKNOWN
    else:
        state_ = TvState.IDLE
    app = {LAUNCHER: "launcher", SILK: "silk"}.get(focus, "other" if focus else "unknown")
    return TvCheck(state_, power, None), app


@dataclass(frozen=True)
class _Report:
    peer: str
    page: float
    state: str
    position: float
    muted: bool
    visible: bool
    fullscreen: bool
    recoveries: int
    received: float  # controller clock when the page sent it


def _parse_report(player: Any, now: float) -> _Report | None:
    if not isinstance(player, dict):
        return None

    def num(v: Any) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

    peer, page, st = player.get("peer"), player.get("page"), player.get("state")
    position, age = player.get("position"), player.get("ageMs")
    muted, visible, fullscreen = player.get("muted"), player.get("visible"), player.get("fullscreen")
    recoveries = player.get("recoveries")
    if not (
        isinstance(peer, str)
        and num(page)
        and page > 0
        and st in REPORT_STATES
        and num(position)
        and position >= 0
        and isinstance(muted, bool)
        and isinstance(visible, bool)
        and isinstance(fullscreen, bool)
        and isinstance(recoveries, int)
        and not isinstance(recoveries, bool)
        and 0 <= recoveries <= 1_000_000
        and num(age)
        and age >= 0
    ):
        return None
    return _Report(peer, page, st, float(position), muted, visible, fullscreen, recoveries, now - age / 1000)


@dataclass
class _Opening:
    """A page we asked for: when its am start was sent, and whether Silk has been in front since."""
    at: float
    seen: bool = False


def _key_fault(reason: str) -> NoReturn:
    log.warning("adb key unavailable reason=%s", reason)
    raise KeyUnavailable()


_ANY = object()  # _send_home's default: no opening to check against


class FireTvController:
    def __init__(
        self,
        state_dir: str | None,
        *,
        connect: Callable[..., Awaitable[_Session]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        poll: float = POLL,
        page_wait: float = PAGE_WAIT,
        stale_after: float = STALE_AFTER,
        wake_wait: float = WAKE_WAIT,
        sound_wait: float = SOUND_WAIT,
        sound_ack: float = SOUND_ACK,
        home_wait: float = HOME_WAIT,
        approval_ttl: float = APPROVAL_TTL,
        verify_tries: int = VERIFY_TRIES,
        verify_gap: float = VERIFY_GAP,
    ) -> None:
        self._key_path = None if state_dir is None else Path(state_dir) / KEY_FILE
        self._connect = connect or _adb_connect
        self._clock = clock
        self._sleep = sleep
        self._poll = poll
        self._page_wait = page_wait
        self._stale_after = stale_after
        self._wake_wait = wake_wait
        self._sound_wait = sound_wait
        self._sound_ack = sound_ack
        self._home_wait = home_wait
        self._approval_ttl = approval_ttl
        self._verify_tries = verify_tries
        self._verify_gap = verify_gap
        self._current: Callable[[], Awaitable[Any]] | None = None
        self._blind = False
        self._relay_back_at: float | None = None
        self._seen: dict[str, _Report] = {}
        self._baseline: dict[str, float] = {}
        self._recoveries: dict[str, int] = {}
        self._ours: set[str] = set()
        self._refused: set[str] = set()  # hosts whose key the TV refused
        self._locks: dict[str, asyncio.Lock] = {}
        self._sounds: dict[str, asyncio.Task] = {}
        self._other_logged: set[str] = set()
        self._parked: set[str] = set()  # TVs whose player we closed and no page has reported since
        self._left_since: dict[str, float] = {}  # first time this process saw a left report on a TV it does not own
        self._opening: dict[str, _Opening] = {}  # pages we asked for and have not seen yet
        self._viewer_left: set[str] = set()  # the viewer left while we waited for a page: the cast is over
        self._first: set[str] = set()  # a cast's first launch since check(): cancelling it closes the page
        self._restored: set[str] = set()  # a cast resumed after a restart: a Stop may still close its page
        self._launch_tasks: set[asyncio.Task] = set()  # cleanup after a cancelled first launch, and Home after Back
        self._casts: dict[str, int] = {}  # counts check() calls: each new cast on a TV starts with one
        self._warned = False

    def use_relay(self, current: Callable[[], Awaitable[Any]]) -> None:
        self._current = current

    def needs_pairing(self, tv: Any) -> bool:
        return self._load_signer() is None or tv.host in self._refused

    def _load_signer(self) -> _Signer | None:
        if self._key_path is None:
            return None
        try:
            if not self._key_path.exists():
                return None
            return _Signer(self._key_path)
        except Exception:  # exists() itself raises for an unreadable directory
            if not self._warned:
                self._warned = True
                log.warning("adb key unreadable")
            return None

    async def _open(self, tv: Any) -> _Session:
        signer = self._load_signer()
        if signer is None:
            raise TvNeedsPairing("no adb key")
        try:
            session = await self._connect(tv.host, signer, None, CONNECT_TIMEOUT)
        except _KeyRefused:
            self._refused.add(tv.host)
            raise TvNeedsPairing("key refused") from None
        except Exception:
            raise TvUnreachable("no adb connection") from None
        self._refused.discard(tv.host)
        return session

    @asynccontextmanager
    async def _connection(self, tv: Any) -> AsyncIterator[_Link]:
        async with self._locks.setdefault(tv.id, asyncio.Lock()):
            session = await self._open(tv)
            try:
                yield _Link(session)
            finally:
                await session.close()

    async def serial(self, host: str) -> str | None:
        """The TV's serial, read with our existing key only: a device that refuses the signature is not ours and never sees our public key."""
        signer = self._load_signer()
        if signer is None:
            return None
        try:
            # no on_prompt: never send our public key; the budget stops a device that streams output forever
            session = await self._connect(host, signer, None, CONNECT_TIMEOUT, max_read=MAX_SERIAL_READ)
        except Exception:
            return None
        try:
            serial = (await session.shell(_SERIAL)).strip()
            return serial if 0 < len(serial) <= 80 else None
        except Exception:
            return None
        finally:
            await session.close()

    async def _body(self) -> dict:
        if self._current is None:
            raise TvUnreachable("no relay")
        try:
            body = await self._current()
        except RelayError:
            self._blind = True
            self._relay_back_at = None
            raise TvUnreachable("no relay") from None
        if self._blind:
            self._blind = False
            self._relay_back_at = self._clock()
        return body if isinstance(body, dict) else {}

    async def _report(self, tv: Any, playlist: str | None) -> _Report | None:
        body = await self._body()
        rep = _parse_report(body.get("player"), self._clock())
        if rep is not None and rep.peer != tv.host:
            if tv.id not in self._other_logged:
                self._other_logged.add(tv.id)
                log.info("tv=%s report=other_address", tv.id)
            rep = None
        elif rep is not None and playlist is not None and body.get("playlistUrl") not in (None, playlist):
            rep = None
        if rep is not None and rep.page <= self._baseline.get(tv.id, 0):
            rep = None
        if rep is not None:
            self._seen[tv.id] = rep
            return rep
        return self._seen.get(tv.id)

    async def _newest_page(self, tv: Any) -> float:
        rep = _parse_report((await self._body()).get("player"), self._clock())
        return rep.page if rep is not None and rep.peer == tv.host else 0

    async def _baseline_for(self, tv: Any) -> float:
        cached = self._seen.get(tv.id)
        newest = await self._newest_page(tv)
        return max(newest, cached.page if cached is not None else 0)

    def _forget(self, tv_id: str) -> None:
        self._seen.pop(tv_id, None)
        self._other_logged.discard(tv_id)
        self._recoveries.pop(tv_id, None)

    async def _wait_for(self, tv: Any, playlist: str, until: float, pred: Callable[[_Report], bool]) -> _Report | None:
        while True:
            try:
                rep = await self._report(tv, playlist)
            except TvUnreachable:
                rep = None
            if rep is not None and pred(rep):
                return rep
            if self._clock() >= until:
                return None
            await self._sleep(self._poll)

    async def _await_page(self, tv: Any, playlist: str, entry: float) -> bool:
        """Waits for the page we opened. False: the viewer left while it was opening, so the cast is over."""
        until = min(self._clock() + self._page_wait, entry + LAUNCH_BUDGET)
        while True:
            try:
                rep = await self._report(tv, playlist)
            except TvUnreachable:
                rep = None
            if rep is not None and rep.state in ("playing", "left"):
                self._settled(tv)
                return True  # "left": the viewer left while it opened; playback() then ends the cast
            if rep is not None and rep.state == "error":
                op = self._opening.get(tv.id)
                sent = await self._cleanup(tv)
                if sent is False and op is not None and op.seen and self._opening.get(tv.id) is op:
                    self._viewer_left_now(tv)  # the same rule as at the deadline
                    return False
                self._opening.pop(tv.id, None)
                raise TvCommandFailed("page error")
            if self._clock() >= until:
                if rep is not None:
                    self._settled(tv)
                    return True
                op = self._opening.get(tv.id)
                sent = await self._cleanup(tv)
                if sent is False and op is not None and op.seen and self._opening.get(tv.id) is op:
                    self._viewer_left_now(tv)  # Home between our last poll and this cleanup: the TV answered, Silk was seen
                    return False
                self._opening.pop(tv.id, None)
                raise TvCommandFailed("launch failed")
            if await self._viewer_left_while_opening(tv, until):
                return False
            await self._sleep(self._poll)

    def _settled(self, tv: Any) -> None:
        self._parked.discard(tv.id)
        self._opening.pop(tv.id, None)
        self._first.discard(tv.id)

    def _viewer_left_now(self, tv: Any) -> None:
        self._parked.discard(tv.id)
        self._ours.discard(tv.id)
        self._restored.discard(tv.id)
        self._opening.pop(tv.id, None)
        self._first.discard(tv.id)
        self._viewer_left.add(tv.id)
        log.info("tv=%s viewer_left=opening", tv.id)

    async def _viewer_left_while_opening(self, tv: Any, until: float) -> bool:
        """Silk seen in front, then the launcher or another app: the viewer left (Home, or another app) while we waited."""
        op = self._opening.get(tv.id)
        if op is None:
            return False
        try:
            focus = await asyncio.wait_for(self._focus(tv), max(0.1, until - self._clock()))
        except Exception:  # no information this poll: keep waiting
            return False
        if focus == SILK:
            op.seen = True
            return False
        if focus is None or not op.seen:
            return False
        self._viewer_left_now(tv)
        return True

    async def _send_home(self, tv: Any, expected: Any = _ANY) -> bool:
        """Closes our player with HOME. Only a sent HOME parks the TV: then its "left" report is ours, not the viewer's."""
        async with self._locks.setdefault(tv.id, asyncio.Lock()):
            if expected is not _ANY and self._opening.get(tv.id) is not expected:
                return False  # a newer launch took the TV while we waited for its lock: this HOME is stale
            session = await self._open(tv)  # cannot connect: HOME was not sent
            try:
                out = await _Link(session).run(_IF_SILK.format(_HOME))
            except BaseException:  # failed or cancelled once the command was out: it may have run
                self._maybe_home(tv)
                raise
            finally:
                await session.close()
        if "beamos-sent" not in out:
            return False
        cached = self._seen.get(tv.id)
        if cached is not None:
            self._baseline[tv.id] = max(self._baseline.get(tv.id, 0), cached.page)
        self._forget(tv.id)
        self._parked.add(tv.id)
        self._ours.discard(tv.id)
        self._opening.pop(tv.id, None)  # our own HOME must never look like the viewer leaving
        self._restored.discard(tv.id)
        return True

    def _maybe_home(self, tv: Any) -> None:
        """A HOME whose reply was lost may have closed our page: park the TV, so its left report is not the viewer's."""
        self._parked.add(tv.id)
        op = self._opening.get(tv.id)
        if op is not None:
            op.seen = False

    async def _cleanup(self, tv: Any) -> bool | None:
        """One guarded HOME: True sent, False the TV answered without sending it, None the TV could not be reached."""
        try:
            return await self._send_home(tv)
        except TvUnreachable:
            return None

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._launch_tasks.add(task)
        task.add_done_callback(self._launch_tasks.discard)

    async def _home_after_back(self, tv: Any, cast: int) -> None:
        """One guarded HOME after the viewer pressed Back on our page. The cast has ended, so a failure changes nothing."""
        try:
            async with self._connection(tv) as link:
                if self._casts.get(tv.id, 0) != cast:
                    return  # a newer cast started on this TV
                sent = "beamos-sent" in await link.run(_IF_SILK.format(_HOME))
        except TvUnreachable:
            log.info("tv=%s home=failed", tv.id)
            return
        log.info("tv=%s home=%s", tv.id, "sent" if sent else "skipped")

    async def _close_quietly(self, tv: Any) -> None:
        try:
            await self._close_page(tv)
        except TvUnreachable:
            pass

    async def _close_page(self, tv: Any) -> bool:
        """Closes a page of ours, even one still opening: right after am start Silk may not be in front yet."""
        op = self._opening.get(tv.id)
        while tv.id in self._ours or tv.id in self._restored:
            if self._opening.get(tv.id) is not op:  # a newer launch owns the TV now: this close is stale
                return False
            try:
                if await self._send_home(tv, op):
                    return True
            except TvUnreachable:
                if op is None or self._clock() >= op.at + self._page_wait:
                    raise
                await self._sleep(self._poll)  # still inside the opening window: the TV may answer next time
                continue
            if self._opening.get(tv.id) is not op:  # a newer launch took the TV while we waited for its lock
                return False
            if op is None or op.seen or self._clock() >= op.at + self._page_wait:
                return False
            focus = await self._focus_or_none(tv)
            if focus is not None and focus not in (LAUNCHER, SILK):
                return False
            await self._sleep(self._poll)
        return False

    async def _guarded(self, tv: Any, command: str) -> bool:
        """Runs the command only while Silk has focus; True when it was sent."""
        async with self._connection(tv) as link:
            return "beamos-sent" in await link.run(_IF_SILK.format(command))

    async def _focus(self, tv: Any) -> str | None:
        async with self._connection(tv) as link:
            return _focus_name(await link.run(_FOCUS))

    async def _focus_or_none(self, tv: Any) -> str | None:
        try:
            return await self._focus(tv)
        except TvUnreachable:
            return None

    async def check(self, tv: Any) -> TvCheck:
        self._casts[tv.id] = self._casts.get(tv.id, 0) + 1
        self._parked.discard(tv.id)  # a new cast or a move starts here; the recovery path never calls check()
        self._viewer_left.discard(tv.id)
        self._restored.discard(tv.id)
        self._opening.pop(tv.id, None)
        async with self._connection(tv) as link:
            check, app = _classify(await link.run(_STATE))
        log.info("tv=%s state=%s power=%s app=%s", tv.id, check.state.value, check.power, app)
        if check.state is TvState.IDLE:
            self._first.add(tv.id)
        else:
            self._first.discard(tv.id)
        return check

    def restored(self, tv: Any) -> None:
        """A cast resumed after a restart: a later Stop may still close the page it left behind."""
        self._restored.add(tv.id)

    async def wake(self, tv: Any) -> None:
        async with self._connection(tv) as link:
            await link.run(_WAKE)
        until = self._clock() + self._wake_wait
        while True:
            async with self._connection(tv) as link:
                check, app = _classify(await link.run(_STATE))
            if check.power == "on" and app != "unknown":
                return
            if self._clock() >= until:
                if check.power == "on":
                    return
                raise TvCommandFailed("wake failed")
            await self._sleep(self._poll)

    async def launch_if_idle(self, tv: Any, playlist: str) -> TvCheck:
        entry = self._clock()
        url = player_url(playlist)
        baseline = await self._baseline_for(tv)  # a relay call: kept out of the window between "idle" and am start
        try:
            async with self._connection(tv) as link:
                check, app = _classify(await link.run(_STATE))
                log.info("tv=%s state=%s power=%s app=%s", tv.id, check.state.value, check.power, app)
                if check.state is not TvState.IDLE:
                    return check
                self._forget(tv.id)
                self._baseline[tv.id] = baseline
                self._viewer_left.discard(tv.id)
                was = tv.id in self._ours
                self._ours.add(tv.id)  # set before am start: a dropped reply may still have opened the page
                self._opening[tv.id] = _Opening(self._clock())
                if "Error" in await link.run(_OPEN.format(url)):
                    self._opening.pop(tv.id, None)
                    if not was:
                        self._ours.discard(tv.id)
                    raise TvCommandFailed("launch failed")
            ok = await self._await_page(tv, playlist, entry)
        except (asyncio.CancelledError, TvUnreachable):  # after am start the page may have opened
            if tv.id in self._first and tv.id in self._opening:  # a first launch: nothing else closes that page
                self._first.discard(tv.id)
                self._spawn(self._close_quietly(tv))  # a recovery relaunch keeps its page: the restart picks it up
            raise
        if ok:
            self._start_sound(tv, playlist)
        return check

    async def replay(self, tv: Any, playlist: str) -> None:
        entry = self._clock()
        url = player_url(playlist)
        baseline = await self._baseline_for(tv)  # a relay call: kept out of the TV lock
        async with self._connection(tv) as link:
            self._forget(tv.id)
            self._baseline[tv.id] = baseline
            self._viewer_left.discard(tv.id)
            self._ours.add(tv.id)  # an older page may still be there, so a skipped replay never discards it
            self._opening[tv.id] = _Opening(self._clock())
            out = await link.run(_IF_SILK.format(_OPEN.format(url)))
            if "beamos-sent" not in out or "Error" in out:
                self._opening.pop(tv.id, None)
                raise TvCommandFailed("replay skipped")
        if await self._await_page(tv, playlist, entry):
            self._start_sound(tv, playlist)

    async def playback(self, tv: Any, playlist: str) -> Playback:
        if tv.id in self._viewer_left:
            return Playback("stopped", None)
        cast = self._casts.get(tv.id, 0)
        rep = await self._report(tv, playlist)
        now = self._clock()
        events: tuple[str, ...] = ()
        if rep is not None:
            if rep.recoveries > self._recoveries.get(tv.id, 0):
                events = (f"page_recoveries:{rep.recoveries}",)
            self._recoveries[tv.id] = rep.recoveries
        fresh = rep is not None and now - rep.received <= self._stale_after
        if tv.id in self._parked and fresh and rep.visible and rep.state != "left":
            self._parked.discard(tv.id)  # a page of ours is back on the screen
        if tv.id in self._parked:
            focus = await self._focus(tv)
            if focus is None:
                raise TvUnreachable("focus unknown")
            op = self._opening.get(tv.id)  # a reopen that a time limit cut off, still waiting for its page
            if op is not None:
                if focus == SILK:
                    op.seen = True
                elif op.seen:
                    self._viewer_left_now(tv)
                    return Playback("stopped", None, events)
            state = "gone" if focus in (LAUNCHER, SILK) else "stopped"
        elif rep is not None and rep.state == "loading" and not rep.visible:
            state = "buffering"  # the page is still opening
        elif rep is not None and (rep.state == "left" or not rep.visible):
            if tv.id in self._ours:
                state = "stopped"
            else:  # not ours (after a restart): a page may still be reopening, so only focus decides
                focus = await self._focus(tv)
                if focus is None:
                    raise TvUnreachable("focus unknown")
                if focus == SILK:
                    first = self._left_since.setdefault(tv.id, now)
                    if now - first < self._stale_after:
                        raise TvUnreachable("page may be reopening")
                state = "stopped"
            if rep.state == "left" and rep.visible:  # Back on our page: it stays in front, and cannot close itself
                self._spawn(self._home_after_back(tv, cast))
        elif rep is not None and now - rep.received <= self._stale_after:
            if rep.state == "playing":
                state = "playing"
            else:
                focus = await self._focus_or_none(tv)
                if focus is not None and focus != SILK:
                    state = "stopped"
                else:
                    state = {"error": "error", "paused": "paused"}.get(rep.state, "buffering")
        else:
            if self._relay_back_at is not None and now - self._relay_back_at < self._stale_after:
                raise TvUnreachable("no report yet")
            focus = await self._focus(tv)
            if focus is None:
                raise TvUnreachable("focus unknown")
            state = "gone" if focus == SILK else "stopped"
        if rep is not None and rep.visible and rep.state != "left":
            self._left_since.pop(tv.id, None)  # a live page: any earlier left report is history
        if state == "stopped":
            self._left_since.pop(tv.id, None)
            self._ours.discard(tv.id)
            self._restored.discard(tv.id)
            self._cancel_sound(tv.id)
        elif rep is not None and tv.id not in self._parked:
            self._ours.add(tv.id)
        return Playback(state, rep.position if rep is not None else None, events)

    async def end(self, tv: Any) -> None:
        await self._leave(tv)

    async def home(self, tv: Any) -> None:
        await self._leave(tv)

    async def _leave(self, tv: Any) -> None:
        self._cancel_sound(tv.id)
        if tv.id not in self._ours and tv.id not in self._restored:
            return
        op = self._opening.get(tv.id)
        # after the stream has stopped only the cached report is left, at most one monitor poll old
        if tv.id in self._ours and op is None:
            try:
                rep = await self._report(tv, None)
            except TvUnreachable:
                rep = self._seen.get(tv.id)
            if rep is not None and not rep.visible and rep.state != "loading":
                if self._opening.get(tv.id) is op:
                    self._done(tv)  # our page is already gone: nothing to close
                log.info("tv=%s home=skipped", tv.id)
                return
        sent = await self._close_page(tv)
        if self._opening.get(tv.id) is op:  # a launch that started meanwhile keeps its marks
            self._done(tv)
        if sent:
            until = self._clock() + self._home_wait
            while True:
                focus = await self._focus_or_none(tv)
                if focus is not None and focus != SILK:
                    break
                if self._clock() >= until:
                    break
                await self._sleep(self._poll)
        log.info("tv=%s home=%s", tv.id, "sent" if sent else "skipped")

    def _done(self, tv: Any) -> None:
        self._ours.discard(tv.id)
        self._restored.discard(tv.id)
        self._opening.pop(tv.id, None)

    def _start_sound(self, tv: Any, playlist: str) -> None:
        self._cancel_sound(tv.id)
        self._sounds[tv.id] = asyncio.create_task(self._sound(tv, playlist))

    def _cancel_sound(self, tv_id: str) -> None:
        task = self._sounds.pop(tv_id, None)
        if task is not None:
            task.cancel()

    async def _sound(self, tv: Any, playlist: str) -> None:
        try:
            await self._sound_steps(tv, playlist)
        except Exception:  # nobody awaits this task, so its error must not surface
            log.warning("tv=%s sound=failed", tv.id)

    async def _sound_steps(self, tv: Any, playlist: str) -> None:
        fresh = self._stale_after
        rep = await self._wait_for(
            tv,
            playlist,
            self._clock() + self._sound_wait,
            lambda r: r.visible and r.state in SOUND_STATES and self._clock() - r.received <= fresh,
        )
        if rep is None:
            log.warning("tv=%s sound=failed", tv.id)
            return
        if not rep.muted:
            return
        for _ in range(SOUND_TRIES):
            try:
                sent = await self._guarded(tv, _PLAY_PAUSE)
            except TvUnreachable:
                sent = True  # the press may have run: only a report decides, because a second press with sound on is pause
            if not sent:
                log.info("tv=%s sound=skipped", tv.id)
                return
            at = self._clock()
            # a muted report only counts if it came from after the press, and a second press needs it SOUND_GAP later
            rep = await self._wait_for(
                tv,
                playlist,
                at + self._sound_ack,
                lambda r: r.received > at and (not r.muted or r.received >= at + SOUND_GAP),
            )
            if rep is None:
                break
            if not rep.muted:
                log.info("tv=%s sound=on", tv.id)
                return
        log.warning("tv=%s sound=failed", tv.id)

    async def start_pairing(self, host: str, protocol: str = "adb") -> AdbPairing:
        if self._key_path is None:
            _key_fault("no_state_dir")
        try:
            exists = self._key_path.exists()
        except OSError:
            _key_fault("unreadable")
        if not exists:
            try:
                write_private(self._key_path, await asyncio.to_thread(_new_key_pem))
            except OSError:
                _key_fault("unwritable")
        elif self._load_signer() is None:
            _key_fault("unreadable")  # never overwrite a key we cannot read
        signer = _Signer(self._key_path)
        prompted = asyncio.Event()
        task = asyncio.ensure_future(self._connect(host, signer, prompted.set, self._approval_ttl))
        waiter = asyncio.ensure_future(prompted.wait())
        try:
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            task.cancel()
            if task.done() and not task.cancelled() and task.exception() is None:
                await task.result().close()
            raise
        finally:
            waiter.cancel()
        if not prompted.is_set() and task.done() and (task.cancelled() or task.exception() is not None):
            raise TvUnreachable("no Fire TV answered")
        return AdbPairing(self, host, signer, task)

    async def close(self) -> None:
        for tv_id in list(self._sounds):
            self._cancel_sound(tv_id)
        pending = set(self._launch_tasks)
        if pending:
            _, pending = await asyncio.wait(pending, timeout=5)
            for task in pending:
                task.cancel()


class AdbPairing:
    """One pairing: waits for Allow on the TV, then proves the TV remembers our key."""

    identifier = ""

    def __init__(self, ctl: FireTvController, host: str, signer: _Signer, task: asyncio.Task) -> None:
        self._ctl = ctl
        self._host = host
        self._signer = signer
        self._task = task
        self._verify: asyncio.Task | None = None

    async def approved(self) -> bool:
        if self._verify is None:
            if not self._task.done():
                return False
            if self._task.cancelled():
                raise ApprovalError("pairing_not_approved")
            exc = self._task.exception()
            if isinstance(exc, _ApprovalTimeout):
                raise ApprovalError("pairing_not_approved")
            if exc is not None:
                raise ApprovalError("pairing_refused")
            session = self._task.result()
            await session.close()
            self._verify = asyncio.ensure_future(self._verify_key())
            return False
        if not self._verify.done():
            return False
        if self._verify.cancelled():
            raise ApprovalError("pairing_not_approved")
        self._verify.result()  # raises ApprovalError("pairing_not_remembered")
        return True

    async def _verify_key(self) -> bool:
        for attempt in range(self._ctl._verify_tries):
            if attempt:
                await self._ctl._sleep(self._ctl._verify_gap)  # the TV saves the key a moment after Allow
            try:
                session = await self._ctl._connect(self._host, self._signer, None, CONNECT_TIMEOUT)
            except Exception:
                continue
            await session.close()
            self._ctl._refused.discard(self._host)
            return True
        raise ApprovalError("pairing_not_remembered")

    async def close(self) -> None:
        try:
            for task in (self._task, self._verify):
                if task is not None and not task.done():
                    task.cancel()
            if self._task.done() and not self._task.cancelled() and self._task.exception() is None:
                await self._task.result().close()
            if self._verify is not None and self._verify.done() and not self._verify.cancelled():
                self._verify.exception()  # retrieved here, so asyncio never logs it as unretrieved
        except Exception:  # closing must never raise into the caller
            pass


_NOT_FIRE_TV = ("Mac", "iMac", "AudioAccessory")  # AirPlay models that never run Fire OS


async def probe(net: Any, host: str, timeout: float, slots: asyncio.Semaphore) -> bool:
    async with slots:
        return await net.open(host, ADB_PORT, timeout)


class FireTv(Device):
    """Its key is in the state directory, not in the TVs file."""

    kind = "firetv"
    label = "Fire TV"
    pairing = (PairStep("adb", approval=True, ttl=APPROVAL_TTL),)
    messages = {
        "tv_unreachable": "No Fire TV answered at that address. Check that it is on and that ADB Debugging is turned on.",
        "pairing_not_remembered": ("The TV allowed Beamos only once. Start again and tick Always allow from this "
                                   "computer."),
    }
    hooks = ("use_relay", "restored", "needs_pairing", "serial", "close")
    ports = (ADB_PORT,)
    probe = staticmethod(probe)
    search_unpaired = True

    def controller(self, state_dir: str | None) -> FireTvController:
        return FireTvController(state_dir)

    async def match(self, net, host, replies, saved, slots) -> Found | None:
        info = replies[airplay.probe]
        if not replies[self.probe] or (info is not None and info["model"].startswith(_NOT_FIRE_TV)):
            return None
        # Reading the serial is a whole ADB session, so only when it can recognise a saved Fire TV.
        device_id = await net.serial_id(host, slots) if saved else None
        return Found(self.kind, host, name=self.label, possible=True, device_id=device_id)

    async def read_id(self, net, host, slots) -> str | None:
        if net.reads_serial and await self.probe(net, host, net.connect_timeout, slots):
            return await net.serial_id(host, slots)
        return None


DEVICE = FireTv()
