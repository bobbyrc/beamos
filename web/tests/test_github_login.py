"""GitHub device sign-in, run against a fake GitHub on 127.0.0.1 with no real network."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest import IsolatedAsyncioTestCase

from aiohttp import web
from aiohttp.test_utils import TestServer

from beamos_web.github_login import GitHubLogin
from beamos_web.plugin_fetch import PluginRefused
from tests.fake_login import FakeLogin

OLD = {"access": "ghu_fake_access_1", "refresh": "ghr_fake_refresh_1", "expiresAt": None, "login": "octo"}
ANSWER_OK = {"access_token": "ghu_fake_access_2", "refresh_token": "ghr_fake_refresh_2", "expires_in": 28800}
REFRESH_FORM = "refresh_token"
SLUG_URL = "https://github.com/apps/beamos-test/installations/new"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay


class StubState:
    def __init__(self) -> None:
        self.can_save = True
        self.github: Any = None
        self.failing = False  # True makes every save fail with OSError
        self.saves: list[Any] = []  # every value passed to save_github, in order

    def save_github(self, value: Any) -> None:
        if self.failing:
            raise OSError("disk full")
        self.github = value
        self.saves.append(value)


class StubGitHub:
    def __init__(self) -> None:
        self.broken = False

    async def login(self, token: str) -> str:
        if self.broken:
            raise RuntimeError("boom")
        if token.startswith("ghu_fake_access_"):
            return "octo"
        raise PluginRefused(502, "github_unauthorized", "GitHub no longer accepts this token.")


class GitHubLoginTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.server = FakeLogin()
        await self.server.start()
        self.addAsyncCleanup(self.server.stop)
        self.clock = Clock()
        self.state = StubState()
        self.github = StubGitHub()

    def make(self, saved: Any = None, slug: str = "beamos-test") -> GitHubLogin:
        self.state.github = saved
        return GitHubLogin(self.server.client_id, slug, self.state, self.github,
                           web=self.server.web, clock=self.clock, sleep=self.clock.sleep)

    async def settle(self, login: GitHubLogin) -> dict[str, Any]:
        for _ in range(500):
            status = login.status()
            if status["state"] != "pending":
                return status
            await asyncio.sleep(0.01)
        self.fail("the sign-in is still pending")

    async def sign_in(self, answers: list[Any]) -> tuple[GitHubLogin, dict[str, Any]]:
        login = self.make()
        self.server.answers = answers
        await login.start()
        return login, await self.settle(login)

    def token_forms(self) -> list[dict[str, str]]:
        return [form for path, form in self.server.seen if path == "/login/oauth/access_token"]

    async def use(self, login: GitHubLogin) -> tuple[str, str]:
        async def call(token: str) -> str:
            return token

        return await login.using(call)

    async def test_unconfigured_app_refuses_to_start(self) -> None:
        login = self.make(slug="")
        self.assertFalse(login.summary()["available"])
        with self.assertRaises(PluginRefused) as caught:
            await login.start()
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "github_not_set_up"))
        with self.assertRaises(PluginRefused) as caught:
            await self.use(login)
        self.assertEqual(caught.exception.code, "github_signed_out")

    async def test_start_returns_the_code_and_sends_only_the_client_id(self) -> None:
        login = self.make()
        self.server.answers = [{"error": "authorization_pending"}]
        result = await login.start()
        self.assertEqual(result, {"userCode": "ABCD-1234", "verificationUri": "https://github.com/login/device",
                                  "expiresIn": 900})
        self.assertEqual(self.server.seen[0], ("/login/device/code", {"client_id": "Iv-test"}))
        await login.close()

    async def test_bad_device_answers_are_refused(self) -> None:
        valid = dict(self.server.device)
        bad = [
            {"verification_uri": "https://evil.example/login"},
            {"user_code": "ab"},
            {"device_code": " x"},
            {"expires_in": True},
            {"interval": 0},
            {"error": "bad"},
        ]
        for change in bad:
            with self.subTest(change=change):
                self.server.device = {**valid, **change}
                with self.assertRaises(PluginRefused) as caught:
                    await self.make().start()
                self.assertEqual(caught.exception.code, "github_error")

    async def test_unreachable_device_endpoint(self) -> None:
        self.server.device = (500, "oops")
        with self.assertRaises(PluginRefused) as caught:
            await self.make().start()
        self.assertEqual((caught.exception.status, caught.exception.code), (502, "github_unreachable"))

    async def test_poll_errors_end_the_sign_in(self) -> None:
        cases = [
            ([{"error": "expired_token"}], "expired"),
            ([{"error": "access_denied"}], "denied"),
            ([{"error": "device_flow_disabled"}], "failed"),
            ([{"error": "incorrect_client_credentials"}], "failed"),
            ([{"access_token": ""}], "failed"),
        ]
        for answers, state in cases:
            with self.subTest(answers=answers):
                _, status = await self.sign_in(answers)
                self.assertEqual(status["state"], state)
                self.assertIsNotNone(status["error"])
                self.assertFalse(self.state.saves)

    async def test_temporary_poll_errors_keep_polling(self) -> None:
        login, status = await self.sign_in([(500, "oops"), (200, "not json"), ANSWER_OK])
        self.assertEqual(status, {"state": "signed_in", "error": None})
        self.assertEqual(len(self.clock.sleeps), 3)

    async def test_slow_down_changes_the_wait(self) -> None:
        await self.sign_in([{"error": "slow_down", "interval": 9}, {"error": "authorization_pending"}, ANSWER_OK])
        self.assertEqual(self.clock.sleeps, [5, 9, 9])
        self.clock.sleeps.clear()
        await self.sign_in([{"error": "slow_down"}, ANSWER_OK])
        self.assertEqual(self.clock.sleeps, [5, 10])

    async def test_expiry_while_pending(self) -> None:
        self.server.device = {**self.server.device, "expires_in": 20}
        _, status = await self.sign_in([{"error": "authorization_pending"}])
        self.assertEqual(status, {"state": "expired", "error": "The code expired. Start again."})
        self.assertEqual(self.clock.sleeps, [5, 5, 5, 5])

    async def test_starting_again_replaces_the_first_sign_in(self) -> None:
        login = self.make()
        self.server.answers = [{"error": "authorization_pending"}]
        await asyncio.gather(login.start(), login.start())
        self.server.answers = [ANSWER_OK]
        self.assertEqual((await self.settle(login))["state"], "signed_in")
        self.assertEqual(sum(1 for path, _ in self.server.seen if path == "/login/device/code"), 2)

    async def test_sign_out_while_pending_saves_nothing(self) -> None:
        login = self.make()
        self.server.answers = [{"error": "authorization_pending"}]
        await login.start()
        await login.sign_out()
        self.server.answers = [ANSWER_OK]
        await asyncio.sleep(0.05)
        self.assertEqual(login.status(), {"state": "none", "error": None})
        self.assertEqual(self.state.saves, [None])
        self.assertFalse(login.summary()["signedIn"])

    async def test_close_while_pending_saves_nothing(self) -> None:
        login = self.make()
        self.server.answers = [{"error": "authorization_pending"}]
        await login.start()
        await login.close()
        self.assertEqual(self.state.saves, [])

    async def test_sign_in_saves_the_pair_with_expiry(self) -> None:
        start = self.clock.now
        login, status = await self.sign_in([ANSWER_OK])
        self.assertEqual(status, {"state": "signed_in", "error": None})
        self.assertEqual(self.state.saves, [{"access": "ghu_fake_access_2", "refresh": "ghr_fake_refresh_2",
                                             "expiresAt": start + 5 + 28800, "login": "octo"}])
        self.assertEqual(login.summary(), {"available": True, "signedIn": True, "login": "octo",
                                           "chooseReposUrl": SLUG_URL})

    async def test_sign_in_without_expiry_or_refresh(self) -> None:
        await self.sign_in([{"access_token": "ghu_fake_access_2"}])
        self.assertEqual(self.state.saves, [{"access": "ghu_fake_access_2", "refresh": None,
                                             "expiresAt": None, "login": "octo"}])

    async def test_unexpected_error_ends_in_failed(self) -> None:
        self.github.broken = True
        self.assertEqual((await self.sign_in([ANSWER_OK]))[1]["state"], "failed")

    async def test_save_failure_at_sign_in(self) -> None:
        self.state.failing = True
        _, status = await self.sign_in([ANSWER_OK])
        self.assertEqual(status, {"state": "failed", "error": "Couldn't save the sign-in on this server."})

    async def test_reload_from_state(self) -> None:
        login = self.make(saved=OLD)
        self.assertEqual(login.summary(), {"available": True, "signedIn": True, "login": "octo",
                                           "chooseReposUrl": SLUG_URL})
        self.assertEqual(login.status(), {"state": "signed_in", "error": None})

    async def test_wrong_shape_in_state_counts_as_signed_out(self) -> None:
        self.assertFalse(self.make(saved={"access": 5}).summary()["signedIn"])

    async def test_refresh_saves_the_new_pair_before_the_call_sees_it(self) -> None:
        login = self.make(saved={**OLD, "expiresAt": self.clock.now + 10})
        self.server.answers = [ANSWER_OK]
        seen: list[tuple[str, Any]] = []

        async def call(token: str) -> str:
            seen.append((token, self.state.github["access"]))
            return token

        _, token = await login.using(call)
        self.assertEqual(token, "ghu_fake_access_2")
        self.assertEqual(seen, [("ghu_fake_access_2", "ghu_fake_access_2")])
        self.assertEqual(self.state.github["login"], "octo")
        self.assertEqual(self.token_forms()[-1]["grant_type"], REFRESH_FORM)

    async def test_two_uses_at_once_make_one_refresh(self) -> None:
        login = self.make(saved={**OLD, "expiresAt": self.clock.now + 10})
        self.server.answers = [ANSWER_OK]
        results = await asyncio.gather(self.use(login), self.use(login))
        self.assertEqual([token for _, token in results], ["ghu_fake_access_2", "ghu_fake_access_2"])
        self.assertEqual(sum(1 for form in self.token_forms() if form.get("grant_type") == REFRESH_FORM), 1)

    async def test_rejected_refresh_signs_out(self) -> None:
        login = self.make(saved={**OLD, "expiresAt": self.clock.now + 10})
        self.server.answers = [{"error": "bad_refresh_token"}]
        with self.assertRaises(PluginRefused) as caught:
            await self.use(login)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "github_signed_out"))
        self.assertIsNone(self.state.saves[-1])
        self.assertFalse(login.summary()["signedIn"])

    async def test_no_refresh_token_signs_out_without_asking(self) -> None:
        login = self.make(saved={**OLD, "refresh": None, "expiresAt": self.clock.now + 10})
        with self.assertRaises(PluginRefused) as caught:
            await self.use(login)
        self.assertEqual(caught.exception.code, "github_signed_out")
        self.assertEqual(self.server.seen, [])

    async def test_unreachable_refresh_keeps_the_pair(self) -> None:
        login = self.make(saved={**OLD, "expiresAt": self.clock.now + 10})
        self.server.answers = [(500, "oops")]
        with self.assertRaises(PluginRefused) as caught:
            await self.use(login)
        self.assertEqual(caught.exception.code, "github_unreachable")
        self.assertEqual(self.state.saves, [])
        self.assertTrue(login.summary()["signedIn"])

    async def test_unauthorized_then_refresh_then_ok(self) -> None:
        login = self.make(saved=OLD)
        self.server.answers = [ANSWER_OK]

        async def call(token: str) -> str:
            if token == "ghu_fake_access_1":
                raise PluginRefused(502, "github_unauthorized", "rejected")
            return token

        self.assertEqual(await login.using(call), ("ghu_fake_access_2", "ghu_fake_access_2"))

    async def test_unauthorized_twice_signs_out(self) -> None:
        login = self.make(saved=OLD)
        self.server.answers = [ANSWER_OK]

        async def call(token: str) -> str:
            raise PluginRefused(502, "github_unauthorized", "rejected")

        with self.assertRaises(PluginRefused) as caught:
            await login.using(call)
        self.assertEqual(caught.exception.code, "github_signed_out")
        self.assertIsNone(self.state.saves[-1])
        self.assertFalse(login.summary()["signedIn"])

    async def test_save_failure_during_refresh_then_recovery(self) -> None:
        login = self.make(saved={**OLD, "expiresAt": self.clock.now + 10})
        self.server.answers = [ANSWER_OK]
        self.state.failing = True
        with self.assertRaises(PluginRefused) as caught:
            await self.use(login)
        self.assertEqual(caught.exception.code, "state_unavailable")
        self.state.failing = False
        self.assertEqual(await self.use(login), ("ghu_fake_access_2", "ghu_fake_access_2"))
        self.assertEqual(self.state.github["access"], "ghu_fake_access_2")
        self.assertEqual(sum(1 for form in self.token_forms() if form.get("grant_type") == REFRESH_FORM), 1)

    async def token_server(self, body: bytes, pause: float = 0.0, split: int = 0) -> GitHubLogin:
        async def token(request: web.Request) -> web.StreamResponse:
            resp = web.StreamResponse(headers={"Content-Type": "application/json"})
            await resp.prepare(request)
            if split:
                await resp.write(body[:split])
                await asyncio.sleep(pause)
                await resp.write(body[split:])
            else:
                await resp.write(body)
            await resp.write_eof()
            return resp

        app = web.Application()
        app.router.add_post("/login/oauth/access_token", token)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.state.github = {**OLD, "expiresAt": self.clock.now + 10}
        return GitHubLogin(self.server.client_id, "beamos-test", self.state, self.github,
                           web=str(server.make_url("")).rstrip("/"), clock=self.clock, sleep=self.clock.sleep)

    async def test_refresh_answer_arriving_in_two_parts_is_read_whole(self) -> None:
        body = json.dumps(ANSWER_OK).encode()
        login = await self.token_server(body, pause=0.05, split=10)
        self.assertEqual(await self.use(login), ("ghu_fake_access_2", "ghu_fake_access_2"))

    async def test_oversized_refresh_answer_is_temporary(self) -> None:
        body = b" " * (70 * 1024) + json.dumps(ANSWER_OK).encode()
        login = await self.token_server(body)
        with self.assertRaises(PluginRefused) as caught:
            await self.use(login)
        self.assertEqual(caught.exception.code, "github_unreachable")
        self.assertEqual(self.state.saves, [])

    async def test_rate_limit_answer_on_refresh_keeps_the_pair(self) -> None:
        self.state.github = {**OLD, "expiresAt": self.clock.now + 10}
        self.server.answers = [(403, '{"message": "API rate limit exceeded"}')]
        login = self.make(saved=self.state.github)
        with self.assertRaises(PluginRefused) as caught:
            await self.use(login)
        self.assertEqual(caught.exception.code, "github_unreachable")
        self.assertEqual(self.state.saves, [])
        self.assertTrue(login.summary()["signedIn"])

    async def test_sign_out_during_start_creates_no_poll(self) -> None:
        login = self.make()
        self.server.answers = [ANSWER_OK]
        device_sent = asyncio.Event()
        release = asyncio.Event()
        real_post = login._post

        async def slow_post(path: str, form: dict[str, str]) -> dict[str, Any]:
            if path == "/login/device/code":
                device_sent.set()
                await release.wait()
            return await real_post(path, form)

        login._post = slow_post  # hold start() in its device request
        start = asyncio.create_task(login.start())
        await device_sent.wait()
        leave = asyncio.create_task(login.sign_out())
        await asyncio.sleep(0.01)
        release.set()
        await start
        await leave
        await asyncio.sleep(0.05)
        self.assertEqual(login.status(), {"state": "none", "error": None})
        self.assertEqual(self.state.saves, [None])

    async def test_second_refusal_does_not_delete_a_sign_in_made_meanwhile(self) -> None:
        login = self.make(saved=OLD)
        self.server.answers = [ANSWER_OK]

        async def call(token: str) -> str:
            if token == "ghu_fake_access_2":
                # a new sign-in lands while this refused call is in flight
                login._pair = {**OLD, "access": "ghu_fake_access_3"}
            raise PluginRefused(502, "github_unauthorized", "rejected")

        with self.assertRaises(PluginRefused) as caught:
            await login.using(call)
        self.assertEqual(caught.exception.code, "github_signed_out")
        self.assertNotIn(None, self.state.saves)  # the sign-in made meanwhile is not deleted
        self.assertTrue(login.summary()["signedIn"])

    async def test_sign_out_failure_stays_signed_in(self) -> None:
        login = self.make(saved=OLD)
        self.state.failing = True
        with self.assertRaises(PluginRefused) as caught:
            await login.sign_out()
        self.assertEqual((caught.exception.status, caught.exception.code), (503, "state_unavailable"))
        self.assertTrue(login.summary()["signedIn"])

    async def test_secrets_stay_out_of_results_and_logs(self) -> None:
        login = self.make()
        self.server.answers = [ANSWER_OK]
        with self.assertLogs(level="DEBUG") as logs:
            await login.start()
            status = await self.settle(login)
            summary = login.summary()
        text = repr(status) + repr(summary) + "\n".join(logs.output)
        for secret in ("dev_fake_1", "ghu_fake_access_2", "ghr_fake_refresh_2"):
            self.assertNotIn(secret, text)
        self.assertEqual(set(self.server.seen[0][1]), {"client_id"})
        self.assertEqual(set(self.token_forms()[0]), {"client_id", "device_code", "grant_type"})
