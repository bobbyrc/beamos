"""Test doubles for beamos_web.firetv: FakeFireTv sits behind the connect seam, FakeAdbd speaks real ADB packets on 127.0.0.1 so the default adb-shell path is exercised."""

from __future__ import annotations

import asyncio
import os
import re
import struct
from typing import Any, Callable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, utils

from beamos_web.devices import firetv
from beamos_web.relay import RelayError

PLAYER_URL = re.compile(r"http://[0-9.]+:[0-9]{1,5}/[0-9a-f]{64}/player")


def player(peer: str, page: float, state: str = "playing", *, position: float = 12.0, muted: bool = False,
           visible: bool = True, fullscreen: bool = True, recoveries: int = 0) -> dict[str, Any]:
    """One player report as the relay's GET /streams/current carries it (age is added by the fake relay)."""
    return {"peer": peer, "page": page, "state": state, "position": position, "muted": muted,
            "visible": visible, "fullscreen": fullscreen, "recoveries": recoveries}


class FakeFireTv:
    """A scripted Fire TV. Commands are the exact strings from firetv.py; anything else is recorded in `unexpected`."""

    def __init__(self, host: str = "192.0.2.50", clock: Callable[[], float] = lambda: 0.0) -> None:
        self.host = host
        self.clock = clock
        self.wakefulness = "Awake"
        self.wake_works = True
        self.focus: str | None = firetv.LAUNCHER
        self.sessions: list[tuple[str, bool, int]] | None = [(firetv.LAUNCHER, False, 1)]  # None: empty media section
        self.key_ok = True
        self.serial = "FAKE0001"
        self.remember = True
        self.prompt = "silent"  # what the TV does when a new key is shown: "allow" | "refuse" | "silent"
        self.allow_after = 0.01
        self.unreachable = False
        self.press_unmutes = True
        self.unmute_after_press: int | None = None  # relay polls until the page unmutes, counted from the press
        self.unmute_after_press_pending: int | None = None
        self.open_error = False
        self.hold_opens = False  # an am start sends no reply; it takes effect at land_at, if the test sets one
        self.land_at: float | None = None
        self.pending_open: str | None = None
        self.open_drops = 0  # that many am starts are accepted and open nothing
        self.drop_open_replies = 0  # that many am starts run, but their reply is lost
        self.drop_home_replies = 0  # that many HOMEs run, but their reply is lost
        self.drop_press_replies = 0  # that many sound presses run, but their reply is lost
        self.page: dict[str, Any] | None = None
        self.page_at = 0.0
        self.live = True  # a live page reports age 0 on every poll; a dead one ages on the clock
        self.relay_down = False
        self.on_open: Callable[[str], None] | None = None
        self.keys: list[str] = []
        self.opened: list[str] = []
        self.commands: list[str] = []
        self.unexpected: list[str] = []
        self.connects = 0
        self.prompts = 0
        guard = firetv._IF_SILK.split("{}")
        self._guard_prefix, self._guard_suffix = guard[0], guard[1]

    def set_page(self, **kwargs: Any) -> None:
        self.page = player(kwargs.pop("peer", self.host), **kwargs)
        self.page_at = self.clock()

    async def relay_current(self) -> dict[str, Any]:
        if self.relay_down:
            raise RelayError("unavailable")
        if self.page is None:
            return {}
        if self.unmute_after_press is not None:
            self.unmute_after_press -= 1
            if self.unmute_after_press <= 0:
                self.page = dict(self.page, muted=False)
                self.unmute_after_press = None
        body = dict(self.page)
        body["ageMs"] = 0 if self.live else round((self.clock() - self.page_at) * 1000)
        return {"player": body}

    async def connect(self, host: str, signer: Any, on_prompt: Callable[[], None] | None, timeout: float,
                      max_read: int | None = None) -> "FakeSession":
        self.connects += 1
        if self.unreachable or host != self.host:
            raise OSError("no answer")
        if self.key_ok:
            return FakeSession(self)
        if on_prompt is None:
            raise firetv._KeyRefused()
        self.prompts += 1
        on_prompt()
        if self.prompt == "allow":
            await asyncio.sleep(self.allow_after)
            self.key_ok = self.remember
            return FakeSession(self)
        if self.prompt == "refuse":
            await asyncio.sleep(self.allow_after)
            raise ConnectionResetError("closed by the TV")
        await asyncio.sleep(timeout)
        raise firetv._ApprovalTimeout()

    def state_text(self) -> str:
        media = ""
        if self.sessions is not None:
            media = "Sessions Stack - have 1 sessions:\r\n"
            for pkg, active, st in self.sessions:
                media += (f"  package={pkg}\r\n  active={'true' if active else 'false'}\r\n"
                          f"  state=PlaybackState {{state={st}(X), position=1000, buffering=false}}\r\n")
        return (f"    mWakefulness={self.wakefulness}\r\nbeamos-1\r\n{self.focus_line()}beamos-2\r\n{media}")

    def focus_line(self) -> str:
        if self.focus is None:
            return ""
        return f"  mCurrentFocus=Window{{2f1d3a7 u0 {self.focus}/{self.focus}.Main}}\r\n"

    def _land(self) -> None:
        if self.pending_open is not None and self.land_at is not None and self.clock() >= self.land_at:
            command, self.pending_open, self.land_at = self.pending_open, None, None
            self._open(command)

    def run(self, command: str) -> str:
        self._land()
        self.commands.append(command)
        if command == firetv._STATE:
            return self.state_text()
        if command == firetv._FOCUS:
            return self.focus_line()
        if command == firetv._SERIAL:
            return self.serial + "\r\n"
        if command == firetv._WAKE:
            if self.wake_works:
                self.wakefulness = "Awake"
            return ""
        if command.startswith("am start"):
            return self._open(command)
        if command.startswith(self._guard_prefix) and command.endswith(self._guard_suffix):
            inner = command[len(self._guard_prefix): len(command) - len(self._guard_suffix)]
            if self.focus is None or f"{firetv.SILK}/" not in self.focus_line():
                return "beamos-skipped\r\n"
            return self._inner(inner) + "beamos-sent\r\n"
        self.unexpected.append(command)
        return ""

    def _inner(self, inner: str) -> str:
        if inner == firetv._PLAY_PAUSE:
            self.keys.append("PLAY_PAUSE")
            if self.page is not None and not self.page["muted"]:
                self.page = dict(self.page, state="paused")  # the real page: a press with the sound on is pause
            elif self.press_unmutes and self.page is not None:
                self.page = dict(self.page, muted=False)
            if self.unmute_after_press_pending:
                self.unmute_after_press = self.unmute_after_press_pending
            return ""
        if inner == firetv._HOME:
            self.keys.append("HOME")
            if self.page is not None and self.page["state"] != "left":  # the real page posts "left" once, in the background
                self.page = dict(self.page, state="left", visible=False)
            self.focus = firetv.LAUNCHER
            return ""
        if inner.startswith("am start"):
            return self._open(inner)
        self.unexpected.append(inner)
        return ""

    def _open(self, command: str) -> str:
        m = re.search(r"-d '([^']*)'$", command)
        url = m.group(1) if m else ""
        if not PLAYER_URL.fullmatch(url) or command != firetv._OPEN.format(url):
            self.unexpected.append(command)
            return ""
        if self.open_error:
            return "Error: Activity class does not exist.\n"
        if self.open_drops:
            self.open_drops -= 1
            return "Starting: Intent { cmp=com.amazon.cloud9/.Main }\n"
        self.opened.append(url)
        self.focus = firetv.SILK
        if self.on_open is not None:
            self.on_open(url)
        return "Starting: Intent { cmp=com.amazon.cloud9/.Main }\n"


class FakeSession:
    def __init__(self, tv: FakeFireTv) -> None:
        self._tv = tv
        self.closed = False

    async def shell(self, command: str) -> str:
        if self._tv.unreachable:
            raise OSError("gone")
        if command.startswith("am start") and self._tv.hold_opens:
            self._tv.commands.append(command)
            self._tv.pending_open = command
            await asyncio.Event().wait()  # the reply never comes: the controller must cancel this call
        if command.startswith("am start") and self._tv.drop_open_replies:
            self._tv.drop_open_replies -= 1
            self._tv.run(command)
            raise OSError("reply lost")
        if command == firetv._IF_SILK.format(firetv._HOME) and self._tv.drop_home_replies:
            self._tv.drop_home_replies -= 1
            self._tv.run(command)
            raise OSError("reply lost")
        if command == firetv._IF_SILK.format(firetv._PLAY_PAUSE) and self._tv.drop_press_replies:
            self._tv.drop_press_replies -= 1
            self._tv.run(command)
            raise OSError("reply lost")
        return self._tv.run(command)

    async def close(self) -> None:
        self.closed = True


# ---- real ADB packets -------------------------------------------------------

CNXN, AUTH, OPEN, OKAY, WRTE, CLSE = b"CNXN", b"AUTH", b"OPEN", b"OKAY", b"WRTE", b"CLSE"


def pack(cmd: bytes, arg0: int = 0, arg1: int = 0, data: bytes = b"") -> bytes:
    c = struct.unpack("<I", cmd)[0]
    return struct.pack("<6I", c, arg0, arg1, len(data), sum(data) & 0xFFFFFFFF, c ^ 0xFFFFFFFF) + data


async def read_packet(reader: asyncio.StreamReader) -> tuple[bytes, int, int, bytes]:
    head = await reader.readexactly(24)
    c, arg0, arg1, n, _, _ = struct.unpack("<6I", head)
    data = await reader.readexactly(n) if n else b""
    return struct.pack("<I", c), arg0, arg1, data


class FakeAdbd:
    """Tiny device on 127.0.0.1. `accept` is the public key it trusts; `prompt` is what it does for an unknown key:
    "allow" (CNXN after a moment), "refuse" (closes the socket), "silent" (never answers)."""

    def __init__(self, *, accept: Any = None, prompt: str = "allow", remember: bool = True, output: str = "",
                 close_after_open: bool = False, endless: bool = False) -> None:
        self.accept = accept
        self.endless = endless  # a shell that never stops printing

        self.prompt = prompt
        self.remember = remember
        self.output = output
        self.close_after_open = close_after_open
        self.remembered = False
        self.public_keys = 0  # public keys the device received; must stay 0 outside pairing
        self.port = 0
        self._server: asyncio.AbstractServer | None = None
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self) -> None:
        for writer in self._writers:
            writer.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def _verified(self, token: bytes, sig: bytes) -> bool:
        if self.accept is None:
            return False
        try:
            self.accept.verify(sig, token, padding.PKCS1v15(), utils.Prehashed(hashes.SHA1()))
        except InvalidSignature:
            return False
        return True

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        try:
            await self._session(reader, writer)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def _session(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        cmd, *_ = await read_packet(reader)
        if cmd != CNXN:
            return
        token = os.urandom(20)
        writer.write(pack(AUTH, 1, 0, token))
        await writer.drain()
        _, arg0, _, sig = await read_packet(reader)
        if self.remembered or (arg0 == 2 and self._verified(token, sig)):
            writer.write(pack(CNXN, 0x01000000, 1024 * 1024, b"device::beamos-fake\0"))
        else:
            writer.write(pack(AUTH, 1, 0, os.urandom(20)))  # not ours: ask again, the client then sends its public key
            await writer.drain()
            _, arg0, _, _ = await read_packet(reader)  # EOF here means the client gave up without a key
            if arg0 != 3:
                return
            self.public_keys += 1
            if self.prompt == "refuse":
                return
            if self.prompt == "silent":
                await reader.read()
                return
            await asyncio.sleep(0.02)
            self.remembered = self.remember
            writer.write(pack(CNXN, 0x01000000, 1024 * 1024, b"device::beamos-fake\0"))
        await writer.drain()
        await self._shell(reader, writer)

    async def _shell(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            cmd, local, _, _ = await read_packet(reader)  # OPEN carries the client's local id in arg0
            if cmd != OPEN:
                continue  # the client's OKAY and CLSE acknowledgements
            writer.write(pack(OKAY, 1, local))
            await writer.drain()
            if self.close_after_open:
                writer.close()
                return
            if self.endless:
                try:
                    while True:
                        writer.write(pack(WRTE, 1, local, b"x" * 4096))
                        await writer.drain()
                except OSError:  # the client gave up and closed the socket
                    return
            writer.write(pack(WRTE, 1, local, self.output.encode()))
            writer.write(pack(CLSE, 1, local))
            await writer.drain()
