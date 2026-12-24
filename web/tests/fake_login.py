"""A stand-in for GitHub's device sign-in endpoints, served on 127.0.0.1."""

from __future__ import annotations

from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer

# An answer is a JSON object (sent with status 200) or a (status, raw body) pair.
Answer = dict[str, Any] | tuple[int, str]


def _reply(answer: Answer) -> web.Response:
    if isinstance(answer, tuple):
        status, body = answer
        return web.Response(status=status, text=body, content_type="application/json")
    return web.json_response(answer)


class FakeLogin:
    def __init__(self) -> None:
        self.web = ""  # origin of the fake sign-in host, set by start()
        self.client_id = "Iv-test"
        self.answers: list[Answer] = [{"error": "authorization_pending"}]  # the last one repeats
        self.device: Answer = {
            "device_code": "dev_fake_1",
            "user_code": "ABCD-1234",
            "verification_uri": "https://github.com/login/device",
            "expires_in": 900,
            "interval": 5,
        }
        self.seen: list[tuple[str, dict[str, str]]] = []  # (path, form) of every request
        self._server: TestServer | None = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/login/device/code", self._device_code)
        app.router.add_post("/login/oauth/access_token", self._token)
        self._server = TestServer(app, host="127.0.0.1")
        await self._server.start_server()
        self.web = str(self._server.make_url("")).rstrip("/")

    async def stop(self) -> None:
        if self._server is not None:
            await self._server.close()

    async def _device_code(self, request: web.Request) -> web.Response:
        self.seen.append((request.path, dict(await request.post())))  # type: ignore[arg-type]
        return _reply(self.device)

    async def _token(self, request: web.Request) -> web.Response:
        self.seen.append((request.path, dict(await request.post())))  # type: ignore[arg-type]
        answer = self.answers[0] if len(self.answers) == 1 else self.answers.pop(0)
        return _reply(answer)
