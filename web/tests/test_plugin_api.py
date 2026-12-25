"""The plugin browser API end to end: a real app, a synthetic relay and a fake GitHub on local ports."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import shutil
import tempfile
import time
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from beamos_web.app import PLUGIN_ADMIN, create_app
from beamos_web.plugin_admin import PluginAdmin
from beamos_web.plugin_fetch import GitHub, PluginRefused
from beamos_web.plugin_store import PluginStore
from beamos_web.relay import RelayClient, RelayError
from beamos_web.tv import TvState
from tests import test_app as ta
from tests.fake_github import FakeGitHub, hello_files, make_archive
from tests.fake_login import FakeLogin
from tests.fakes import TOKEN, FakeTv, SyntheticRelay, unused_origin

SHA_A, SHA_B, SHA_C = "a" * 40, "b" * 40, "c" * 40
ORIGIN = ta.ORIGIN
PASSWORD = ta.PASSWORD
LINK = {"repo": "https://github.com/octo/hello"}
SECRET_LINK = {"repo": "https://github.com/octo/secret-hello"}
ACCESS = "ghu_fake_access_1"
THROW = "// THROW\n"
WEB_RAISES = 'API_VERSION = 1\n\n\ndef setup(api):\n    raise RuntimeError("hello can\'t start")\n'
BUILTIN_DEMO = ('from aiohttp import web\n\nAPI_VERSION = 1\n\n\ndef setup(api):\n'
                '    async def demo(request):\n        return web.json_response({"demo": True})\n\n'
                '    api.add_route("GET", "/api/demo-builtin", demo)\n')


def clashing(name: str, route: str) -> dict[str, str]:
    """A plugin called `name` that answers on `route`."""
    files = hello_files("other")
    files["beamos-plugin.json"] = json.dumps({"name": name, "title": name.title(), "description": "",
                                              "apiVersion": 1})
    files["web/plugin.py"] = (f'from aiohttp import web\n\nAPI_VERSION = 1\n\n\ndef setup(api):\n'
                              f'    async def other(request):\n        return web.json_response({{}})\n\n'
                              f'    api.add_route("GET", "{route}", other)\n')
    files.pop("web/static/hello.js")
    return files


class Crash(BaseException):
    """Stands in for a process that dies in the middle of a change."""


class PluginApiTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="bw-plugin-api-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    async def start(self, *, store: bool = True, check_ttl: float = 600.0, builtin: bool = False,
                    api_url: str | None = None, login: bool = False) -> TestClient:
        self.relay = SyntheticRelay()
        self.relay.plugin_store = self.root / "store" if store else None
        relay_server = TestServer(self.relay.app())
        await relay_server.start_server()
        self.addAsyncCleanup(relay_server.close)
        relay_url = str(relay_server.make_url("")).rstrip("/")

        builtin_dir = None
        if builtin:
            builtin_dir = self.root / "builtin"
            (builtin_dir / "demo" / "web").mkdir(parents=True)
            (builtin_dir / "demo" / "web" / "plugin.py").write_text(BUILTIN_DEMO, encoding="utf-8")
            self.relay.builtin_plugins = ["demo"]

        self.github = FakeGitHub()
        await self.github.start()
        self.addAsyncCleanup(self.github.stop)
        self.github.commits[("octo/hello", "HEAD")] = SHA_A
        self.github.archives[SHA_A] = make_archive(hello_files("one"))

        config = ta.make_config(api_url or relay_url)
        sign_in = None
        if login:
            sign_in = FakeLogin()
            await sign_in.start()
            self.addAsyncCleanup(sign_in.stop)
            sign_in.device["interval"] = 1
            (self.root / "state").mkdir()
            config = dataclasses.replace(config, state_dir=str(self.root / "state"),
                                         github_client_id="Iv-test", github_app_slug="beamos-test")
        relay_session = aiohttp.ClientSession()
        self.addAsyncCleanup(relay_session.close)
        app = create_app(
            config, FakeTv([TvState.IDLE]), relay_session=relay_session, ready_timeout=0.5, poll_interval=0.01,
            github=GitHub(api=self.github.api, download=self.github.download), plugins_dir=builtin_dir,
            github_login_web=sign_in.web if sign_in else "http://127.0.0.1:9", check_ttl=check_ttl,
            plugin_store=self.root / "store" if store else None,
        )
        self.sign_in = sign_in
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        self.client = client
        self.cookie, self.csrf = await self.sign_in_browser()
        return client

    async def restart(self, **options) -> TestClient:
        """A new program on the same folders: the state a crash or restart leaves behind."""
        return await self.start(**options)

    async def sign_in_browser(self) -> tuple[str, str]:
        resp = await self.client.post("/api/login", json={"password": PASSWORD}, headers={"Origin": ORIGIN})
        self.assertEqual(resp.status, 204)
        cookie = resp.headers["Set-Cookie"].split(";")[0]
        session = await self.client.get("/api/session", headers={"Cookie": cookie})
        return cookie, (await session.json())["csrfToken"]

    def auth(self) -> dict[str, str]:
        return {"Cookie": self.cookie, "Origin": ORIGIN, "X-CSRF-Token": self.csrf}

    def publish(self, commit: str, files: dict[str, str], repo: str = "octo/hello") -> None:
        self.github.commits[(repo, "HEAD")] = commit
        self.github.archives[commit] = make_archive(files)

    async def check(self, repo: dict = LINK) -> dict:
        resp = await self.client.post("/api/plugins/check", json=repo, headers=self.auth())
        self.assertEqual(resp.status, 200, await resp.text())
        return await resp.json()

    async def install(self, check: dict, **extra: str) -> aiohttp.ClientResponse:
        return await self.client.post("/api/plugins/install", json={"checkId": check["checkId"], **extra},
                                      headers=self.auth())

    async def install_hello(self) -> dict:
        resp = await self.install(await self.check())
        self.assertEqual(resp.status, 200, await resp.text())
        return await resp.json()

    async def error_of(self, resp: aiohttp.ClientResponse, status: int, code: str) -> str:
        self.assertEqual(resp.status, status, await resp.text())
        body = await resp.json()
        self.assertEqual(body["error"]["code"], code)
        return body["error"]["message"]

    async def listing(self) -> dict[str, dict]:
        resp = await self.client.get("/api/plugins", headers={"Cookie": self.cookie})
        return {p["name"]: p for p in (await resp.json())["plugins"]}

    async def route_text(self, path: str) -> str:
        resp = await self.client.get(path, headers={"Cookie": self.cookie})
        return await resp.text()

    # Without a store

    async def test_without_store_nothing_can_be_installed(self) -> None:
        await self.start(store=False)
        resp = await self.client.get("/api/plugins", headers={"Cookie": self.cookie})
        body = await resp.json()
        self.assertFalse(body["canInstall"])
        self.assertEqual(body["plugins"], [])
        await self.error_of(await self.client.post("/api/plugins/check", json=LINK, headers=self.auth()),
                            503, "plugins_unavailable")

    # Listing

    async def test_built_in_and_installed_plugins_are_listed(self) -> None:
        await self.start(builtin=True)
        plugins = await self.listing()
        self.assertEqual(plugins["demo"]["source"], "built-in")
        self.assertIsNone(plugins["demo"]["repo"])
        await self.install_hello()
        plugins = await self.listing()
        self.assertEqual(plugins["hello"]["source"], "installed")
        self.assertEqual(plugins["hello"]["commit"], SHA_A)
        self.assertEqual(await self.route_text("/api/demo-builtin"), '{"demo": true}')

    # Install, update, remove

    async def test_install_then_route_static_and_page_work_at_once(self) -> None:
        await self.start()
        check = await self.check()
        self.assertEqual((check["name"], check["commit"], check["replaces"]), ("hello", SHA_A, None))
        view = await (await self.install(check)).json()
        hello = next(p for p in view["plugins"] if p["name"] == "hello")
        self.assertEqual((hello["source"], hello["loaded"], hello["error"], hello["private"]),
                         ("installed", True, None, False))
        self.assertEqual(await self.route_text("/api/hello"), '{"version": "one"}')
        self.assertIn("helloVersion", await self.route_text("/plugins/hello/hello.js"))
        self.assertIn('src="/plugins/hello/hello.js"', await self.route_text("/"))
        self.assertEqual(self.relay.reloads, 1)
        self.assertTrue((self.root / "store" / "installed" / "hello" / "beamos-plugin.json").is_file())

    async def test_update_runs_new_code_and_drops_removed_static(self) -> None:
        await self.start()
        await self.install_hello()
        self.assertTrue(await self.check_update_hello_is_up_to_date())
        v2 = hello_files("two")
        v2.pop("web/static/hello.js")
        v2["web/plugin.py"] = v2["web/plugin.py"].replace('    api.add_js("hello.js")\n', "")
        self.publish(SHA_B, v2)
        check = await (await self.client.post("/api/plugins/hello/check", json={}, headers=self.auth())).json()
        self.assertEqual(check["replaces"], {"commit": SHA_A})
        resp = await self.install(check)
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual(await self.route_text("/api/hello"), '{"version": "two"}')
        self.assertEqual((await self.client.get("/plugins/hello/hello.js")).status, 404)

    async def check_update_hello_is_up_to_date(self) -> bool:
        resp = await self.client.post("/api/plugins/hello/check", json={}, headers=self.auth())
        self.assertEqual(resp.status, 200, await resp.text())
        return (await resp.json()) == {"upToDate": True}

    async def test_remove_takes_route_file_and_tag(self) -> None:
        await self.start()
        await self.install_hello()
        resp = await self.client.delete("/api/plugins/hello", headers=self.auth())
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertNotIn("hello", await self.listing())
        self.assertEqual((await self.client.get("/api/hello", headers={"Cookie": self.cookie})).status, 404)
        self.assertEqual((await self.client.get("/plugins/hello/hello.js")).status, 404)
        self.assertNotIn("/plugins/hello/", await self.route_text("/"))
        self.assertFalse((self.root / "store" / "installed" / "hello").exists())

    # Security

    async def test_api_key_alone_is_refused_everywhere(self) -> None:
        await self.start()
        await self.install_hello()
        bearer = {"Authorization": f"Bearer {TOKEN}"}
        for method, path in (("GET", "/api/plugins"), ("POST", "/api/plugins/check"),
                             ("POST", "/api/plugins/install"), ("DELETE", "/api/plugins/hello"),
                             ("GET", "/api/hello"), ("GET", "/api/plugins/github"),
                             ("POST", "/api/plugins/hello/check")):
            resp = await self.client.request(method, path, json=LINK, headers=bearer)
            self.assertEqual(resp.status, 401, f"{method} {path}")

    async def test_unsafe_routes_check_session_origin_and_csrf(self) -> None:
        await self.start()
        await self.install_hello()
        cookie_only = {"Cookie": self.cookie}
        wrong_origin = {"Cookie": self.cookie, "Origin": "http://evil.example", "X-CSRF-Token": self.csrf}
        no_csrf = {"Cookie": self.cookie, "Origin": ORIGIN}
        for method, path in (("POST", "/api/plugins/check"), ("POST", "/api/plugins/install"),
                             ("DELETE", "/api/plugins/hello"), ("POST", "/api/plugins/github"),
                             ("DELETE", "/api/plugins/github"), ("POST", "/api/plugins/hello/check")):
            resp = await self.client.request(method, path, json=LINK, headers={})
            self.assertEqual(resp.status, 401, f"no session {method} {path}")
            resp = await self.client.request(method, path, json=LINK, headers=wrong_origin)
            self.assertEqual(resp.status, 403, f"wrong origin {method} {path}")
            resp = await self.client.request(method, path, json=LINK, headers=no_csrf)
            self.assertEqual(resp.status, 403, f"no csrf {method} {path}")
        resp = await self.client.get("/api/plugins", headers=cookie_only)
        self.assertEqual(resp.status, 200)

    async def test_a_password_from_an_older_page_is_ignored(self) -> None:
        await self.start()
        resp = await self.install(await self.check(), password="wrong password")
        self.assertEqual(resp.status, 200, await resp.text())

    async def test_a_missing_or_unknown_check_id_is_refused_and_keeps_the_real_one(self) -> None:
        await self.start()
        check = await self.check()
        for body in ({}, {"checkId": None}, {"checkId": 1}, {"checkId": [check["checkId"]]}):
            resp = await self.client.post("/api/plugins/install", json=body, headers=self.auth())
            await self.error_of(resp, 400, "bad_request")
        await self.error_of(await self.install({"checkId": "unknown"}), 410, "check_expired")
        self.assertEqual(await self.listing(), {})
        self.assertEqual((await self.install(check)).status, 200)

    async def test_a_refused_install_with_a_real_check_installs_nothing(self) -> None:
        await self.start()
        check = await self.check()
        cookie, origin, csrf = {"Cookie": self.cookie}, {"Origin": ORIGIN}, {"X-CSRF-Token": self.csrf}
        for headers, status in (({**origin, **csrf}, 401), ({**cookie, **origin}, 403),
                                ({**cookie, **csrf, "Origin": "http://evil.example"}, 403)):
            resp = await self.client.post("/api/plugins/install", json={"checkId": check["checkId"]}, headers=headers)
            self.assertEqual(resp.status, status, headers)
        self.assertEqual(await self.listing(), {})

    async def test_installing_the_same_check_twice_installs_once(self) -> None:
        await self.start()
        check = await self.check()
        first, second = await asyncio.gather(self.install(check), self.install(check))
        self.assertEqual([first.status, second.status].count(200), 1)
        self.assertEqual(self.relay.reloads, 1)

    async def test_casting_refuses_install_and_changes_nothing(self) -> None:
        await self.start()
        check = await self.check()
        self.relay.stream_id = "s-elsewhere"
        self.relay._state = "ready"
        self.relay._playlist = "http://192.0.2.5:18763/x/live.m3u8"
        await self.error_of(await self.install(check), 409, "casting")
        self.assertFalse((self.root / "store" / "installed" / "hello").exists())
        self.assertEqual(self.relay.reloads, 0)

    # Failures

    async def test_relay_half_that_fails_leaves_nothing_on_first_install(self) -> None:
        await self.start()
        files = hello_files("one")
        files["relay.cjs"] = THROW
        self.publish(SHA_C, files)
        message = await self.error_of(await self.install(await self.check()), 422, "plugin_failed")
        self.assertIn("didn't start, so it wasn't installed", message)
        self.assertNotIn("hello", await self.listing())
        self.assertFalse((self.root / "store" / "installed" / "hello").exists())
        self.assertEqual((await self.client.get("/api/hello", headers={"Cookie": self.cookie})).status, 404)

    async def test_web_half_that_fails_leaves_the_old_version_answering(self) -> None:
        await self.start()
        await self.install_hello()
        reloads = self.relay.reloads
        files = hello_files("two")
        files["web/plugin.py"] = WEB_RAISES
        self.publish(SHA_B, files)
        check = await (await self.client.post("/api/plugins/hello/check", json={}, headers=self.auth())).json()
        message = await self.error_of(await self.install(check), 422, "plugin_failed")
        self.assertIn("The new version of Hello didn't start, so the old one is back.", message)
        self.assertEqual(await self.route_text("/api/hello"), '{"version": "one"}')
        self.assertEqual(self.relay.reloads, reloads + 2)
        self.assertEqual((await self.listing())["hello"]["commit"], SHA_A)

    async def test_route_clashes_with_core_and_with_another_plugin(self) -> None:
        await self.start()
        self.publish(SHA_C, clashing("core-clash", "/api/status"), repo="octo/core")
        await self.error_of(await self.install(await self.check({"repo": "https://github.com/octo/core"})),
                            422, "plugin_failed")
        await self.install_hello()
        self.publish(SHA_B, clashing("other", "/api/hello"), repo="octo/other")
        await self.error_of(await self.install(await self.check({"repo": "https://github.com/octo/other"})),
                            422, "plugin_failed")
        self.assertEqual(await self.route_text("/api/hello"), '{"version": "one"}')
        self.assertNotIn("other", await self.listing())

    async def test_relay_unreachable_changes_nothing(self) -> None:
        await self.start(api_url=unused_origin())
        message = await self.error_of(await self.install(await self.check()), 502, "relay_unreachable")
        self.assertTrue(message.endswith("If this keeps happening, restart the streaming service."), message)
        self.assertFalse((self.root / "store" / "installed" / "hello").exists())

    async def test_reserved_name_github_is_refused(self) -> None:
        await self.start()
        self.publish(SHA_C, hello_files("one", name="github"))
        message = await self.error_of(await self.client.post("/api/plugins/check", json=LINK, headers=self.auth()),
                                      409, "name_taken")
        self.assertIn("The name github is reserved", message)

    async def test_busy_relay_changes_nothing_and_is_not_reloaded_twice(self) -> None:
        await self.start()
        check = await self.check()
        admin = self.client.app[PLUGIN_ADMIN]
        with patch.object(RelayClient, "reload_plugins", side_effect=RelayError("relay_busy")) as reload:
            with self.assertRaises(PluginRefused) as caught:
                await admin.install(check["checkId"])
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "casting"))
        self.assertEqual(reload.call_count, 1)
        self.assertFalse((self.root / "store" / "installed" / "hello").exists())

    async def test_commit_write_failure_puts_the_old_version_back(self) -> None:
        await self.start()
        await self.install_hello()
        self.publish(SHA_B, hello_files("two"))
        check = await (await self.client.post("/api/plugins/hello/check", json={}, headers=self.auth())).json()
        with patch.object(PluginStore, "commit", side_effect=OSError("disk full")):
            await self.error_of(await self.install(check), 503, "store_unavailable")
        self.assertEqual(await self.route_text("/api/hello"), '{"version": "one"}')
        self.assertEqual((await self.listing())["hello"]["commit"], SHA_A)

    async def test_crash_mid_change_is_undone_at_next_start(self) -> None:
        await self.start()
        await self.install_hello()
        self.publish(SHA_B, hello_files("two"))
        check = await (await self.client.post("/api/plugins/hello/check", json={}, headers=self.auth())).json()
        with patch.object(RelayClient, "reload_plugins", side_effect=Crash()):
            with self.assertRaises(Crash):
                await self.client.app[PLUGIN_ADMIN].install(check["checkId"])
        await self.restart()
        self.assertEqual(await self.route_text("/api/hello"), '{"version": "one"}')
        for _ in range(100):
            if self.relay.reloads:
                break
            await asyncio.sleep(0.02)
        self.assertGreaterEqual(self.relay.reloads, 1)

    async def test_broken_installed_plugin_does_not_stop_startup(self) -> None:
        await self.start()
        await self.install_hello()
        (self.root / "store" / "installed" / "hello" / "web" / "plugin.py").write_text(WEB_RAISES, encoding="utf-8")
        await self.restart()
        plugins = await self.listing()
        error = plugins["hello"]["error"]
        self.assertIn("hello can't start", error)
        self.assertNotIn(str(self.root), error)
        self.assertFalse(plugins["hello"]["loaded"])
        self.assertEqual((await self.client.get("/", headers={"Cookie": self.cookie})).status, 200)

    async def test_name_clash_with_built_in(self) -> None:
        await self.start(builtin=True)
        self.relay.builtin_plugins = ["demo", "hello"]
        files = hello_files("one")
        self.publish(SHA_A, files)
        await self.error_of(await self.client.post("/api/plugins/check", json=LINK, headers=self.auth()),
                            409, "name_taken")
        self.assertEqual((await self.listing())["hello"]["source"], "built-in")

    async def test_check_expires(self) -> None:
        await self.start(check_ttl=0.05)
        check = await self.check()
        await asyncio.sleep(0.2)
        await self.error_of(await self.install(check), 410, "check_expired")

    async def test_second_check_while_one_runs_is_refused(self) -> None:
        await self.start()
        gate = asyncio.Event()
        original = GitHub.download

        async def slow(github, link, commit, token, to):
            await gate.wait()
            return await original(github, link, commit, token, to)

        with patch.object(GitHub, "download", slow):
            first = asyncio.create_task(self.check())
            for _ in range(100):
                if self.client.app[PLUGIN_ADMIN]._lock.locked():
                    break
                await asyncio.sleep(0.01)
            await self.error_of(await self.client.post("/api/plugins/check", json=LINK, headers=self.auth()),
                                409, "plugins_busy")
            gate.set()
            self.assertEqual((await first)["name"], "hello")

    # Private repositories and sign-in

    async def test_private_repository_sign_in_and_install(self) -> None:
        await self.start(login=True)
        self.github.private["octo/secret-hello"] = ACCESS
        self.github.users[ACCESS] = "octo-tester"
        self.github.commits[("octo/secret-hello", "HEAD")] = SHA_C
        self.github.archives[SHA_C] = make_archive(hello_files("secret", web=False, name="quiet", title="Quiet"))
        message = await self.error_of(await self.client.post("/api/plugins/check", json=SECRET_LINK,
                                                             headers=self.auth()), 404, "repo_not_found")
        self.assertIn("sign in to GitHub first", message)

        self.sign_in.answers = [{"access_token": ACCESS}]
        with self.assertLogs("beamos_web", level="INFO") as logs:
            resp = await self.client.post("/api/plugins/github", json={}, headers=self.auth())
            self.assertEqual(resp.status, 200, await resp.text())
            self.assertEqual((await resp.json())["userCode"], "ABCD-1234")
            state = {}
            for _ in range(200):
                state = await (await self.client.get("/api/plugins/github",
                                                     headers={"Cookie": self.cookie})).json()
                if state["state"] != "pending":
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(state["state"], "signed_in")
            check = await self.check(SECRET_LINK)
            install = await self.install(check)
            self.assertEqual(install.status, 200, await install.text())
            plugins = await self.listing()
        self.assertTrue(plugins["quiet"]["private"])
        self.assertEqual(plugins["quiet"]["repo"], "https://github.com/octo/secret-hello")
        for line in logs.output:
            self.assertNotIn(ACCESS, line)
        for path in (self.root / "store").rglob("*"):
            if path.is_file():
                self.assertNotIn(ACCESS, path.read_text(encoding="utf-8", errors="ignore"), str(path))
        self.assertEqual((await self.client.delete("/api/plugins/github", headers=self.auth())).status, 204)
        self.assertEqual((await self.client.get("/api/plugins/github",
                                                headers={"Cookie": self.cookie})).status, 200)

    # Sign-out, rate limits, path masking and the reload that retries

    async def sign_in_github(self) -> None:
        self.github.users[ACCESS] = "octo-tester"
        self.sign_in.answers = [{"access_token": ACCESS}]
        resp = await self.client.post("/api/plugins/github", json={}, headers=self.auth())
        self.assertEqual(resp.status, 200, await resp.text())
        state: dict = {}
        for _ in range(200):
            state = await (await self.client.get("/api/plugins/github", headers={"Cookie": self.cookie})).json()
            if state["state"] != "pending":
                break
            await asyncio.sleep(0.05)
        self.assertEqual(state["state"], "signed_in")

    async def test_sign_out_failure_is_503_and_still_signed_in(self) -> None:
        await self.start(login=True)
        await self.sign_in_github()
        with patch("beamos_web.state.os.unlink", side_effect=PermissionError("denied")):
            resp = await self.client.delete("/api/plugins/github", headers=self.auth())
        await self.error_of(resp, 503, "state_unavailable")
        plugins = await (await self.client.get("/api/plugins", headers={"Cookie": self.cookie})).json()
        self.assertTrue(plugins["github"]["signedIn"])

    async def test_rate_limited_anonymous_lookup_retries_with_token_only_when_signed_in(self) -> None:
        await self.start(login=True)
        await self.sign_in_github()
        self.github.private["octo/secret-hello"] = ACCESS
        self.github.commits[("octo/secret-hello", "HEAD")] = SHA_C
        self.github.archives[SHA_C] = make_archive(hello_files("secret", web=False, name="quiet", title="Quiet"))
        original = GitHub.commit

        async def limited(github, link, token):
            if token is None:
                raise PluginRefused(503, "github_rate_limited", "GitHub is rate limiting this address.")
            return await original(github, link, token)

        with patch.object(GitHub, "commit", limited):
            check = await self.check(SECRET_LINK)
            self.assertEqual(check["name"], "quiet")
            resp = await self.install(check)
            self.assertEqual(resp.status, 200, await resp.text())
            self.assertFalse((await self.listing())["quiet"]["private"])  # rate limit is not "not found"
            resp = await self.client.delete("/api/plugins/github", headers=self.auth())
            self.assertEqual(resp.status, 204)
            await self.error_of(await self.client.post("/api/plugins/check", json=SECRET_LINK, headers=self.auth()),
                                503, "github_rate_limited")

    async def test_paths_in_errors_are_masked_but_routes_and_urls_stay(self) -> None:
        await self.start()
        admin = self.client.app[PLUGIN_ADMIN]
        cases = [
            ("file:///var/lib/x/secret.db", "a file on the server"),
            ("'/srv/My Data/x/k'", "a file on the server"),
            ("/secrets", "a file on the server"),
            ("/var/lib/x/secret.db", "a file on the server"),
            ("ENOENT:/srv/app/key", "ENOENT:a file on the server"),
            ("/api/hello", "/api/hello"),
            ("https://github.com/octo/hello", "https://github.com/octo/hello"),
        ]
        for text, expected in cases:
            self.assertEqual(admin._public("hello", text), expected, text)

    def fast_retry(self) -> None:
        original = PluginAdmin.__init__

        def init(admin, *args, **kwargs):
            original(admin, *args, **kwargs)
            admin._reload_retry = 0.01

        self.enterContext(patch.object(PluginAdmin, "__init__", init))

    def scripted_reloads(self, *answers: str) -> list[int]:
        """reload_plugins answers in turn: "ok" runs the real call, any other word is a RelayError code."""
        real = RelayClient.reload_plugins
        calls: list[int] = []

        async def fake(relay_client, *args, **kwargs):
            calls.append(1)
            answer = answers[min(len(calls), len(answers)) - 1]
            if answer == "ok":
                return await real(relay_client, *args, **kwargs)
            raise RelayError(answer)

        self.enterContext(patch.object(RelayClient, "reload_plugins", fake))
        return calls

    async def wait_for_calls(self, calls: list[int], count: int) -> None:
        for _ in range(300):
            if len(calls) >= count:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)  # a further call, if any, would show up here
        self.assertEqual(len(calls), count)

    async def test_undo_reload_that_is_busy_is_retried_until_the_relay_takes_it(self) -> None:
        self.fast_retry()
        await self.start()
        await self.install_hello()
        files = hello_files("two")
        files["web/plugin.py"] = WEB_RAISES
        self.publish(SHA_B, files)
        check = await (await self.client.post("/api/plugins/hello/check", json={}, headers=self.auth())).json()
        reloads = self.relay.reloads
        calls = self.scripted_reloads("ok", "relay_busy", "ok")
        message = await self.error_of(await self.install(check), 422, "plugin_failed")
        self.assertTrue(message.endswith("Beamos keeps trying to put the old one back."), message)
        await self.wait_for_calls(calls, 3)
        self.assertEqual(self.relay.reloads, reloads + 2)  # the first reload and the retry; the busy one changed nothing
        self.assertEqual(await self.route_text("/api/hello"), '{"version": "one"}')

    async def test_startup_recovery_retries_when_the_relay_is_busy_first(self) -> None:
        self.fast_retry()
        await self.start()
        await self.install_hello()
        self.publish(SHA_B, hello_files("two"))
        check = await (await self.client.post("/api/plugins/hello/check", json={}, headers=self.auth())).json()
        with patch.object(RelayClient, "reload_plugins", side_effect=Crash()):
            with self.assertRaises(Crash):
                await self.client.app[PLUGIN_ADMIN].install(check["checkId"])
        calls = self.scripted_reloads("relay_busy", "ok")
        await self.restart()
        await self.wait_for_calls(calls, 2)
        self.assertEqual(await self.route_text("/api/hello"), '{"version": "one"}')

    async def test_close_ends_a_waiting_reload_promptly(self) -> None:
        await self.start()  # the default retry is 30 s, so only close() can end the wait quickly
        await self.install_hello()
        files = hello_files("two")
        files["web/plugin.py"] = WEB_RAISES
        self.publish(SHA_B, files)
        check = await (await self.client.post("/api/plugins/hello/check", json={}, headers=self.auth())).json()
        self.scripted_reloads("ok", "relay_busy")
        await self.error_of(await self.install(check), 422, "plugin_failed")
        admin = self.client.app[PLUGIN_ADMIN]
        self.assertIsNotNone(admin._task)
        self.assertFalse(admin._task.done())
        started = time.monotonic()
        await self.client.close()
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertTrue(admin._task.cancelled() or admin._task.done())

