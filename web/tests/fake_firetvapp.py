"""Loopback stand-in for the Beamos app on a TV: the TV's side of firetv/PROTOCOL.md, without its limits on
connections. The tests change its attributes to make it answer wrongly."""

from __future__ import annotations

import hmac
import secrets
import time
from collections.abc import Callable
from urllib.parse import urlencode

from aiohttp import web
from cryptography.hazmat.primitives.asymmetric import ec

from beamos_web.devices import firetvlink as link


class FakeFireTvApp:
    def __init__(self, code: str = "K7MP4XQR", name: str = "Living Room TV", clock: Callable[[], float] = time.monotonic) -> None:
        self.code: str | None = code
        self.name = name
        self.tv = secrets.token_bytes(16)
        self.keys: dict[bytes, link.Keys] = {}
        self.names: dict[bytes, str] = {}
        self.playing: tuple[bytes, str] | None = None  # which pairing plays, and what
        self.accepted: list[str] = []  # the paths of the orders it carried out
        self.wrong = 0
        self.lose_finish = False  # it pairs, but the answer never arrives
        self.edit: Callable[[str, int, bytes], tuple[int, bytes]] = lambda path, status, body: (status, body)  # after the proof
        self._clock = clock
        self._attempts: dict[bytes, tuple[bytes, link.Keys]] = {}
        self._proved: dict[bytes, link.Keys] = {}  # not paired before their first proved order
        self._last: dict[bytes, tuple[bytes, int, bytes]] = {}  # the last order of a pairing: proof, status, answer
        self._numbers: list[tuple[bytes, float]] = []  # the newest first, with the time each was made

    async def start(self) -> int:
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._answer)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        return self._runner.addresses[0][1]

    async def stop(self) -> None:
        await self._runner.cleanup()

    def number(self) -> bytes:
        if not self._numbers or self._clock() - self._numbers[0][1] >= 10:
            self._numbers = [(secrets.token_bytes(16), self._clock()), *self._numbers[:1]]
        return self._numbers[0][0]

    async def _answer(self, request: web.Request) -> web.Response:
        body = await request.read()
        if request.headers.get("X-Beamos") != "1":
            return web.Response(status=403)
        if request.method == "GET" and request.path == "/v1/hello":
            return self._form(200, tv=self.tv.hex(), name=self.name, number=self.number().hex(), code="1" if self.code else "0")
        if request.path == "/v1/pair/start":
            return self._start(link.read_form(body))
        if request.path == "/v1/pair/finish":
            return self._finish(request, link.read_form(body))
        return self._order(request, body)

    def _form(self, status: int, **form: str) -> web.Response:
        return web.Response(status=status, body=urlencode(form).encode())

    def _start(self, form: dict[str, str]) -> web.Response:
        if self.code is None:
            return web.Response(status=410)
        own, attempt, other = ec.generate_private_key(ec.SECP256R1()), secrets.token_bytes(16), link.read_hex(form, "key", 65)
        public, name = link.public_bytes(own), link.read_name(form)
        h = link.transcript(other, name, public, self.tv, attempt, self.name)
        self._attempts[attempt] = link.derive(link.shared_secret(own, other), self.code, h, self.tv)
        self.names[self._attempts[attempt][1].pairing] = name
        return self._form(200, key=public.hex(), tv=self.tv.hex(), attempt=attempt.hex(), name=self.name)

    def _finish(self, request: web.Request, form: dict[str, str]) -> web.Response:
        found = self._attempts.pop(link.read_hex(form, "attempt", 16), None)
        if found is None:
            return web.Response(status=410)
        expected, keys = found
        if not hmac.compare_digest(link.read_hex(form, "proof", 32), expected):
            self.wrong += 1
            return web.Response(status=403)
        self._proved[keys.pairing] = keys
        if self.lose_finish:
            request.transport.abort()
        return web.Response(status=200)

    def _order(self, request: web.Request, body: bytes) -> web.Response:
        given = {name: bytes.fromhex(request.headers["X-Beamos-" + name]) for name in ("Pairing", "Number", "Nonce", "Proof")}
        pairing, order = given["Pairing"], given["Proof"]
        keys = self.keys.get(pairing) or self._proved.get(pairing)
        if keys is None or not hmac.compare_digest(
                order, link.order_proof(keys, request.method, request.path, given["Number"], given["Nonce"], body)):
            return web.Response(status=401)
        if self._proved.pop(pairing, None):
            self.keys[pairing], self.code = keys, None
        if pairing in self._last and self._last[pairing][0] == order:
            _, status, answer = self._last[pairing]
        elif not any(given["Number"] == number and self._clock() - made < 20 for number, made in self._numbers):
            status, answer = 409, urlencode({"error": "number", "number": self.number().hex()}).encode()
        else:
            self._numbers = []
            self.accepted.append(request.path)
            status, form = self._do(request.path, pairing, link.read_form(body))
            answer = urlencode(form).encode()
            self._last[pairing] = order, status, answer
        proof = link.answer_proof(keys, order, status, answer)
        status, answer = self.edit(request.path, status, answer)
        return web.Response(status=status, body=answer, headers={"X-Beamos-Proof": proof.hex()})

    def _do(self, path: str, pairing: bytes, form: dict[str, str]) -> tuple[int, dict[str, str]]:
        whose = "none" if self.playing is None else "yours" if self.playing[0] == pairing else "other"
        if path == "/v1/state":
            return 200, {"playing": whose, "app": "1"}
        if path == "/v1/play":
            if whose == "other" and form["takeover"] != "1":
                return 409, {"error": "busy"}
            self.playing = (pairing, form["url"])
        elif path == "/v1/stop" and whose == "yours":
            self.playing = None
        elif path == "/v1/forget":
            del self.keys[pairing]
            if whose == "yours":
                self.playing = None
        return 200, {}
