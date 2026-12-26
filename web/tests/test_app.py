import asyncio
import dataclasses
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, skipIf
from unittest.mock import AsyncMock, Mock, call, patch

import aiohttp
from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

from beamos_web import app as app_module, auth
from beamos_web.app import CAST, RELAY_STATUS, STATIC, create_app
from beamos_web.config import Config, TvConfig, tvs_to_json
from beamos_web.devices import KINDS
from beamos_web.tv import PairError, Playback, TvState
from tests import fakes
from tests.fakes import FakeTv, SyntheticRelay, is_private, serve_unix, short_socket_dir

ORIGIN = "http://127.0.0.1:8080"
PASSWORD = "correct horse battery"
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self'; media-src blob:; font-src 'self'; manifest-src 'self'; form-action 'self'; base-uri 'none'; "
    "frame-ancestors 'none'"
)
TVS = (
    TvConfig("living-room", "Living Room", "192.0.2.10", "id-lr", "cred-lr", airplay_credentials="ap-lr"),
    TvConfig("office", "Alex’s Office", "192.0.2.11", "id-of", "cred-of", airplay_credentials="ap-of"),
)
CAST_BODY = {"tv": "living-room", "url": "https://example.com/show"}


def make_config(api_url: str, api_socket: str | None = None) -> Config:
    return Config(
        api_url=api_url,
        token=fakes.TOKEN,
        origin=ORIGIN,
        password_hash=auth.hash_password(PASSWORD),
        tvs=TVS,
        host="127.0.0.1",
        port=8080,
        api_socket=api_socket,
    )


async def wait_for(check, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


class AppTests(IsolatedAsyncioTestCase):
    async def start(self, tv, *, relay=None, api_url=None, ready_timeout=0.5, clock=time.monotonic, app_keys=None, **options):
        self.relay = relay or SyntheticRelay()
        relay_server = TestServer(self.relay.app())
        await relay_server.start_server()
        self.addAsyncCleanup(relay_server.close)
        self.relay_url = str(relay_server.make_url("")).rstrip("/")
        relay_session = aiohttp.ClientSession()
        self.addAsyncCleanup(relay_session.close)
        config = make_config(api_url or self.relay_url)
        app = create_app(
            config, tv, relay_session=relay_session, clock=clock, ready_timeout=ready_timeout, poll_interval=0.01,
            app_keys=app_keys,
            **options,
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_app_window_signs_in_once_with_a_key_and_no_password(self):
        now = [1000.0]
        keys = auth.OneTimeKeys(clock=lambda: now[0])
        client = await self.start(FakeTv([TvState.IDLE]), clock=lambda: now[0], app_keys=keys)
        self.assertEqual(await (await client.get("/api/session")).json(), {"authenticated": False, "app": True})
        key = keys.create()
        self.assertEqual((await client.head(f"/app/open?key={key}")).status, 405)  # must not use the key up
        resp = await client.get(f"/app/open?key={key}")
        self.assertEqual((resp.status, resp.headers["Referrer-Policy"], resp.headers["Cache-Control"]), (200, "no-referrer", "no-store"))
        self.assertNotIn(key, await resp.text())
        cookie, *attributes = resp.headers["Set-Cookie"].split("; ")
        self.assertTrue(cookie.startswith("beamos="))
        self.assertEqual(sorted(attributes), ["HttpOnly", "Path=/", "SameSite=Strict"])
        client.session.cookie_jar.clear()
        for bad in (f"?key={key}", "?key=", "", "?key=wrong"):
            refused = await client.get("/app/open" + bad)
            self.assertEqual((refused.status, "Set-Cookie" in refused.headers), (403, False), bad)
        now[0] += 30 * 24 * 3600  # the app has no password to sign in with again
        session = await (await client.get("/api/session", headers={"Cookie": cookie})).json()
        self.assertEqual((session["authenticated"], session["app"]), (True, True))
        headers = {"Cookie": cookie, "Origin": ORIGIN, "X-CSRF-Token": session["csrfToken"]}
        for path in ("/api/login", "/api/password"):
            self.assertEqual((await client.post(path, json={"password": PASSWORD}, headers=headers)).status, 404, path)
        self.assertEqual((await client.post("/api/logout", json={}, headers=headers)).status, 204)
        self.assertFalse((await (await client.get("/api/session", headers={"Cookie": cookie})).json())["authenticated"])
        old = keys.create()
        now[0] += 61
        self.assertEqual((await client.get(f"/app/open?key={old}")).status, 403)

    async def test_the_apps_notice_is_in_the_status_only_while_there_is_one(self):
        notice = None
        client = await self.start(FakeTv([TvState.IDLE]), app_notice=lambda: notice)
        cookie, _ = await self.login(client)
        self.assertNotIn("notice", await (await client.get("/api/status", headers={"Cookie": cookie})).json())
        notice = "Downloading: 30%."
        self.assertEqual((await (await client.get("/api/status", headers={"Cookie": cookie})).json())["notice"], notice)

    async def test_the_page_and_the_status_carry_one_hash_of_the_page_files(self):
        async def hashes():
            client = await self.start(FakeTv([TvState.IDLE]))
            cookie, _ = await self.login(client)
            loaded = re.search(r'<html data-page="([0-9a-f]{12})" ', await (await client.get("/")).text())[1]
            return loaded, (await (await client.get("/api/status", headers={"Cookie": cookie})).json())["page"]

        first = await hashes()
        self.assertEqual(first[0], first[1])
        self.assertEqual(await hashes(), first)  # a restart alone changes nothing
        with tempfile.TemporaryDirectory() as folder:
            static = Path(folder, "static")
            shutil.copytree(app_module.STATIC, static)
            with (static / "devices" / "roku.js").open("a") as file:
                file.write("\n")
            with patch.object(app_module, "STATIC", static):
                second = await hashes()
        self.assertEqual(second[0], second[1])
        self.assertNotEqual(second, first)

    async def test_the_page_can_ask_the_app_for_an_update_but_not_say_which(self):
        update = Mock(view={"phase": "available", "version": "1.1.0"}, ask=AsyncMock())
        client = await self.start(FakeTv([TvState.IDLE]), app_update=update)
        self.assertEqual((await client.get("/api/app/update")).status, 401)
        cookie, csrf = await self.login(client)
        self.assertEqual(await (await client.get("/api/app/update", headers={"Cookie": cookie})).json(), update.view)

        async def send(method, what, body, headers=self.auth(cookie, csrf)):
            return (await client.request(method, f"/api/app/update/{what}", json=body, headers=headers)).status

        for refused in ({"Cookie": cookie, "Origin": ORIGIN}, self.auth(cookie, csrf, origin="https://other.example")):
            self.assertEqual(await send("POST", "install", {}, refused), 403)
            self.assertEqual(await send("PUT", "auto", {"on": False}, refused), 403)
        self.assertEqual(await send("POST", "install", {"url": "https://other.example/x", "version": "9"}), 400)
        self.assertEqual(await send("POST", "other", {}), 404)
        for body in ({}, {"on": 1}, {"on": True, "url": "x"}):
            self.assertEqual(await send("PUT", "auto", body), 400)
        self.assertEqual(update.method_calls, [])
        self.assertEqual([await send("POST", "check", {}), await send("POST", "install", {}), await send("POST", "cancel", {}), await send("PUT", "auto", {"on": False})], [202] * 4)
        self.assertEqual(update.method_calls, [call.ask("check"), call.ask("install"), call.ask("cancel"), call.set_auto(False)])

    async def test_a_server_has_no_app_route(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        self.assertEqual((await client.get("/app/open?key=x")).status, 404)
        cookie, csrf = await self.login(client)
        self.assertEqual((await client.get("/api/app/update", headers={"Cookie": cookie})).status, 404)
        self.assertEqual((await client.post("/api/app/update/check", json={}, headers=self.auth(cookie, csrf))).status, 404)
        self.assertEqual(await (await client.get("/api/session")).json(), {"authenticated": False})

    async def login(self, client):
        resp = await client.post("/api/login", json={"password": PASSWORD}, headers={"Origin": ORIGIN})
        self.assertEqual(resp.status, 204)
        cookie = resp.headers["Set-Cookie"].split(";")[0]
        session = await client.get("/api/session", headers={"Cookie": cookie})
        csrf = (await session.json())["csrfToken"]
        return cookie, csrf

    @staticmethod
    def auth(cookie, csrf, origin=ORIGIN):
        return {"Cookie": cookie, "Origin": origin, "X-CSRF-Token": csrf}

    async def status(self, client, cookie):
        resp = await client.get("/api/status", headers={"Cookie": cookie})
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        for secret in ("playlistUrl", "live.m3u8", fakes.TOKEN):
            self.assertNotIn(secret, text)
        return json.loads(text)

    async def wait_status(self, client, cookie, predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while True:
            data = await self.status(client, cookie)
            if predicate(data):
                return data
            if time.monotonic() > deadline:
                self.fail(f"status never matched: {data}")
            await asyncio.sleep(0.02)

    async def test_security_headers_on_every_response(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cookie, _ = await self.login(client)
        responses = [
            await client.get("/"),
            await client.get("/static/app.js"),
            await client.get("/healthz"),
            await client.get("/api/status"),
            await client.get("/no-such-page"),
        ]
        self.assertEqual([r.status for r in responses], [200, 200, 200, 401, 404])
        for resp in responses:
            self.assertEqual(resp.headers["Content-Security-Policy"], CSP)
            self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(resp.headers["Cache-Control"], "no-store")
            self.assertEqual(resp.headers["Referrer-Policy"], "no-referrer")
            self.assertEqual(resp.headers["Cross-Origin-Opener-Policy"], "same-origin")
            self.assertNotIn("Strict-Transport-Security", resp.headers)

    async def test_static_content_types(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        index = await client.get("/")
        self.assertEqual(index.headers["Content-Type"], "text/html; charset=utf-8")
        js = await client.get("/static/app.js")
        self.assertEqual(js.headers["Content-Type"], "text/javascript; charset=utf-8")
        css = await client.get("/static/app.css")
        self.assertEqual(css.headers["Content-Type"], "text/css; charset=utf-8")
        self.assertEqual((await client.get("/static/")).status, 404)

    async def test_favicon_and_manifest_are_open_and_match_their_files(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        icon = await client.get("/favicon.ico")
        self.assertEqual(icon.status, 200)
        self.assertEqual(icon.headers["Content-Type"], "image/x-icon")
        self.assertEqual(await icon.read(), (STATIC / "favicon.ico").read_bytes())
        manifest = await client.get("/static/manifest.webmanifest")
        self.assertEqual(manifest.status, 200)
        self.assertEqual(manifest.headers["Content-Type"], "application/manifest+json")
        data = json.loads(await manifest.text())
        self.assertEqual(data["name"], "Beamos")
        self.assertTrue(data["icons"])
        for entry in data["icons"]:
            resp = await client.get(entry["src"])
            self.assertEqual((resp.status, resp.headers["Content-Type"]), (200, "image/png"), entry["src"])

    async def test_every_asset_named_by_the_page_and_stylesheet_answers(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        text = (STATIC / "index.html").read_text(encoding="utf-8") + (STATIC / "app.css").read_text(encoding="utf-8")
        urls = sorted(set(re.findall(r"/static/[\w./-]+|/favicon\.ico", text)))
        self.assertIn("/static/inter.woff2", urls)
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual((await client.get(url)).status, 200)

    async def test_device_files_are_served_with_static_headers(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        app_js = await client.get("/static/app.js")
        for kind in KINDS:
            resp = await client.get(f"/static/devices/{kind}.js")
            self.assertEqual(resp.status, 200, kind)
            self.assertEqual(resp.headers["Content-Type"], "text/javascript; charset=utf-8", kind)
            for header in ("Content-Security-Policy", "X-Content-Type-Options", "Referrer-Policy", "Cache-Control"):
                self.assertEqual(resp.headers[header], app_js.headers[header], (kind, header))

    async def test_device_paths_that_are_not_device_files_are_404(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        # Raw paths, sent as written: the client must not normalise ".." or decode %2F before the server sees them.
        paths = [
            "/static/devices", "/static/devices/", "/static/devices/nope.js",
            "/static/devices/..%2Fapp.js", "/static/devices/%2e%2e%2fapp.py", "/static/devices%2Froku.js",
            "/static/devices/../app.py", "/static/devices/.hidden.js",
        ]
        for path in paths:
            resp = await client.get(URL(path, encoded=True))
            self.assertEqual(resp.status, 404, path)

    async def test_device_symlink_out_of_the_directory_is_not_served(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            outside = root / "secret.js"
            outside.write_text("window.secret = 1;\n", encoding="utf-8")
            static = root / "static"
            (static / "devices").mkdir(parents=True)
            (static / "devices" / "roku.js").symlink_to(outside)
            with patch("beamos_web.app.STATIC", static):
                resp = await client.get("/static/devices/roku.js")
        self.assertEqual(resp.status, 404)

    async def test_cookie_attributes(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        resp = await client.post("/api/login", json={"password": PASSWORD}, headers={"Origin": ORIGIN})
        cookie = resp.headers["Set-Cookie"]
        self.assertTrue(cookie.startswith("__Host-beamos="))
        for attribute in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(attribute, cookie)

    async def test_session_endpoint(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        self.assertEqual(await (await client.get("/api/session")).json(), {"authenticated": False})
        cookie, csrf = await self.login(client)
        data = await (await client.get("/api/session", headers={"Cookie": cookie})).json()
        self.assertEqual(data["authenticated"], True)
        self.assertEqual(data["csrfToken"], csrf)
        self.assertEqual(
            data["tvs"], [{"id": "living-room", "name": "Living Room", "kind": "appletv"},
                          {"id": "office", "name": "Alex’s Office", "kind": "appletv"}]
        )

    async def test_parallel_wrong_passwords_are_limited_exactly(self):
        client = await self.start(FakeTv([TvState.IDLE]))

        async def attempt():
            resp = await client.post("/api/login", json={"password": "wrong"}, headers={"Origin": ORIGIN})
            return resp.status

        statuses = await asyncio.gather(*(attempt() for _ in range(20)))
        self.assertEqual(statuses.count(401), 5)
        self.assertEqual(statuses.count(429), 15)

    async def test_bad_password_and_rate_limit(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        for _ in range(5):
            resp = await client.post("/api/login", json={"password": "wrong"}, headers={"Origin": ORIGIN})
            self.assertEqual(resp.status, 401)
            self.assertEqual((await resp.json())["error"]["code"], "bad_password")
        resp = await client.post("/api/login", json={"password": PASSWORD}, headers={"Origin": ORIGIN})
        self.assertEqual(resp.status, 429)
        self.assertGreater(int(resp.headers["Retry-After"]), 0)
        self.assertEqual((await resp.json())["error"]["code"], "rate_limited")

    async def test_login_origin_checks(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        resp = await client.post("/api/login", json={"password": PASSWORD})
        self.assertEqual(resp.status, 403)
        self.assertEqual((await resp.json())["error"]["code"], "csrf_failed")
        resp = await client.post("/api/login", json={"password": PASSWORD}, headers={"Origin": "http://evil.test"})
        self.assertEqual(resp.status, 403)

    async def test_post_without_csrf_or_with_wrong_origin_is_refused(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cookie, csrf = await self.login(client)
        no_csrf = {"Cookie": cookie, "Origin": ORIGIN}
        resp = await client.post("/api/cast", json=CAST_BODY, headers=no_csrf)
        self.assertEqual(resp.status, 403)
        resp = await client.post("/api/cast", json=CAST_BODY, headers=self.auth(cookie, csrf, "http://evil.test"))
        self.assertEqual(resp.status, 403)
        self.assertEqual((await resp.json())["error"]["code"], "csrf_failed")

    async def test_cast_choice_id_is_exclusive_and_passed_without_url(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        choice_id = "b" * 32
        resp = await client.post("/api/cast", json={"tv": "living-room", "choiceId": choice_id}, headers=headers)
        self.assertEqual(resp.status, 202)
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "playing")
        self.assertEqual(self.relay.received_choice_ids, [choice_id])
        self.assertEqual(self.relay.received_urls, [])
        self.assertIsNotNone(data["relay"]["streamId"])
        resp = await client.post("/api/cast", json={"tv": "living-room", "choiceId": choice_id, "url": CAST_BODY["url"]}, headers=headers)
        self.assertEqual(resp.status, 400)
        for invalid in ({"choiceId": None}, {"choiceId": "bad"}):
            resp = await client.post("/api/cast", json={"tv": "living-room", "url": CAST_BODY["url"], **invalid}, headers=headers)
            self.assertEqual(resp.status, 400)
            self.assertEqual((await resp.json())["error"]["code"], "invalid_url")

    async def test_invalid_cast_inputs(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        bad_urls = [
            "ftp://example.com/x",
            "https://",
            "https://user:pass@example.com/x",
            "https://example.com/" + "a" * (2048 - len("https://example.com/") + 1),
        ]
        for url in bad_urls:
            resp = await client.post("/api/cast", json={"tv": "living-room", "url": url}, headers=headers)
            self.assertEqual(resp.status, 400, url[:40])
            self.assertEqual((await resp.json())["error"]["code"], "invalid_url")
        resp = await client.post("/api/cast", json={"tv": "nope", "url": CAST_BODY["url"]}, headers=headers)
        self.assertEqual(resp.status, 400)
        self.assertEqual((await resp.json())["error"]["code"], "unknown_tv")
        big = json.dumps({"tv": "living-room", "url": "https://example.com/" + "a" * 17000})
        resp = await client.post("/api/cast", data=big, headers={**headers, "Content-Type": "application/json"})
        self.assertEqual(resp.status, 413)
        self.assertEqual(resp.headers["Cache-Control"], "no-store")

    async def test_unauthenticated_routes_are_refused(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        self.assertEqual((await client.get("/api/status")).status, 401)
        self.assertEqual((await client.post("/api/cast", json=CAST_BODY, headers={"Origin": ORIGIN})).status, 401)
        self.assertEqual((await client.post("/api/logout", headers={"Origin": ORIGIN})).status, 401)

    async def test_cast_end_to_end_without_leaks(self):
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv)
        with self.assertLogs("beamos_web", level="INFO") as logs:
            cookie, csrf = await self.login(client)
            resp = await client.post("/api/cast", json=CAST_BODY, headers=self.auth(cookie, csrf))
            self.assertEqual(resp.status, 202)
            await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "playing")
        self.assertEqual(len(tv.launched), 1)
        tv_id, playlist = tv.launched[0]
        self.assertEqual(tv_id, "living-room")
        self.assertTrue(playlist.endswith("/live.m3u8"))

        text = "\n".join(logs.output)
        for needle in ("http", "correct horse", fakes.TOKEN, "cred-lr", cookie.split("=", 1)[1], csrf):
            self.assertNotIn(needle, text)

    async def test_cast_keeps_running_when_browser_is_gone(self):
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv)
        cookie, csrf = await self.login(client)
        resp = await client.post("/api/cast", json=CAST_BODY, headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 202)
        await wait_for(lambda: bool(tv.launched))
        self.assertEqual(len(tv.launched), 1)

    async def test_playing_then_relay_stops_externally_ends(self):
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv)
        cookie, csrf = await self.login(client)
        await client.post("/api/cast", json=CAST_BODY, headers=self.auth(cookie, csrf))
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "playing")
        stream_id = data["relay"]["streamId"]
        async with aiohttp.ClientSession() as other:
            resp = await other.delete(
                self.relay_url + "/streams/current",
                params={"streamId": stream_id},
                headers={"Authorization": f"Bearer {fakes.TOKEN}"},
            )
            self.assertEqual(resp.status, 200)
        await asyncio.sleep(1.1)  # let the 1 s relay status cache expire
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "ended")
        self.assertEqual(data["relay"]["streamId"], None)

    async def test_reading_from_checking_tv_does_not_end_playing_cast(self):
        # The fake clock never moves, so the 1 s relay cache never expires on its own.
        now = [100.0]
        client = await self.start(FakeTv([TvState.IDLE], delay=0.5), clock=lambda: now[0])
        cookie, csrf = await self.login(client)
        await client.post("/api/cast", json=CAST_BODY, headers=self.auth(cookie, csrf))
        await wait_for(lambda: client.app[CAST].snapshot()["phase"] == "checking_tv")
        data = await self.status(client, cookie)
        self.assertEqual(data["cast"]["phase"], "checking_tv")
        await wait_for(lambda: client.app[CAST].snapshot()["phase"] == "playing")
        data = await self.status(client, cookie)
        self.assertEqual(data["cast"]["phase"], "playing")
        self.assertIsNotNone(data["relay"]["streamId"])

    async def test_cast_while_active_is_refused(self):
        client = await self.start(FakeTv([TvState.IDLE], delay=1.0))
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        self.assertEqual((await client.post("/api/cast", json=CAST_BODY, headers=headers)).status, 202)
        resp = await client.post("/api/cast", json=CAST_BODY, headers=headers)
        self.assertEqual(resp.status, 409)
        self.assertEqual((await resp.json())["error"]["code"], "cast_in_progress")
        # The stream starts beside the TV check, so a stop names it, as the page does.
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["streamId"] is not None)
        self.assertEqual(data["cast"]["phase"], "checking_tv")
        stop = await client.post("/api/stop", json={"streamId": data["cast"]["streamId"]}, headers=headers)
        self.assertEqual(stop.status, 200)
        self.assertEqual((await stop.json())["cast"]["phase"], "cancelled")
        self.assertEqual(self.relay.stop_requests, [data["cast"]["streamId"]])

    async def test_stop_during_wait_stops_own_stream(self):
        self_relay = SyntheticRelay()
        self_relay.ready_after = 1000
        client = await self.start(FakeTv([TvState.IDLE]), relay=self_relay, ready_timeout=5)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        await client.post("/api/cast", json=CAST_BODY, headers=headers)
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["streamId"] is not None)
        stream_id = data["cast"]["streamId"]
        resp = await client.post("/api/stop", json={"streamId": stream_id}, headers=headers)
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(body["cast"]["phase"], "cancelled")
        self.assertEqual(body["relay"]["reachable"], True)
        self.assertEqual(self_relay.stop_requests, [stream_id])
        self.assertIsNone(self_relay.stream_id)

    async def test_shutdown_during_wait_stops_own_stream_once(self):
        self_relay = SyntheticRelay()
        self_relay.ready_after = 1000
        client = await self.start(FakeTv([TvState.IDLE]), relay=self_relay, ready_timeout=5)
        cookie, csrf = await self.login(client)
        await client.post("/api/cast", json=CAST_BODY, headers=self.auth(cookie, csrf))
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "waiting_for_stream")
        await client.close()  # runs the app's on_cleanup, as a container shutdown would
        self.assertEqual(self_relay.stop_requests, [data["cast"]["streamId"]])
        self.assertIsNone(self_relay.stream_id)

    async def test_stop_with_stale_stream_id_changes_nothing(self):
        self_relay = SyntheticRelay()
        self_relay.ready_after = 1000
        client = await self.start(FakeTv([TvState.IDLE]), relay=self_relay, ready_timeout=5)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        await client.post("/api/cast", json=CAST_BODY, headers=headers)
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["streamId"] is not None)
        running = data["cast"]["streamId"]
        resp = await client.post("/api/stop", json={"streamId": "s-stale"}, headers=headers)
        self.assertEqual(resp.status, 409)
        self.assertEqual((await resp.json())["error"]["code"], "stream_changed")
        self.assertEqual(self_relay.stream_id, running)
        self.assertEqual(self_relay.stop_requests, [])

    async def test_stop_refuses_another_session_while_cast_is_active(self):
        client = await self.start(FakeTv([TvState.IDLE], delay=1.0))
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        await client.post("/api/cast", json=CAST_BODY, headers=headers)
        await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "checking_tv")
        self.relay.stream_id = "s-other"
        resp = await client.post("/api/stop", json={"streamId": "s-other"}, headers=headers)
        self.assertEqual(resp.status, 409)
        self.assertEqual((await resp.json())["error"]["code"], "stream_changed")
        self.assertEqual(self.relay.stop_requests, [])
        await client.post("/api/stop", json={"streamId": None}, headers=headers)

    async def test_stop_with_nothing_running(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cookie, csrf = await self.login(client)
        resp = await client.post("/api/stop", json={"streamId": None}, headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 409)
        self.assertEqual((await resp.json())["error"]["code"], "nothing_to_stop")

    async def test_relay_offline(self):
        client = await self.start(FakeTv([TvState.IDLE]), api_url=fakes.unused_origin())
        cookie, csrf = await self.login(client)
        data = await self.status(client, cookie)
        self.assertEqual(data["relay"]["reachable"], False)
        self.assertEqual(data["relay"]["error"], "Can't reach the Beamos service.")
        self.assertIsNone(data["relay"]["streamId"])
        resp = await client.post("/api/cast", json=CAST_BODY, headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 202)
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "failed")
        self.assertEqual(data["cast"]["error"]["code"], "relay_unreachable")

    async def test_status_relay_failed_shows_fixed_text_only(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cookie, _ = await self.login(client)
        self.relay.stream_id = "b" * 24
        self.relay._state = "failed"
        self.relay._error = "no_stream_found"
        data = await self.status(client, cookie)
        self.assertEqual(data["cast"]["phase"], "idle")
        self.assertEqual(data["relay"], {
            "reachable": True, "state": "failed", "streamId": "b" * 24,
            "error": "No video stream was found on that page.",
        })
        self.relay._error = "boom https://secret.example/x"
        client.app[RELAY_STATUS].invalidate()
        data = await self.status(client, cookie)
        self.assertIsNone(data["relay"]["error"])
        self.assertNotIn("secret.example", json.dumps(data))

    async def test_logout_ends_session(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cookie, csrf = await self.login(client)
        resp = await client.post("/api/logout", headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 204)
        self.assertIn("Max-Age=0", resp.headers["Set-Cookie"])
        self.assertEqual((await client.get("/api/status", headers={"Cookie": cookie})).status, 401)


@skipIf(os.name == "nt", "no Unix sockets")
class SocketAppTests(IsolatedAsyncioTestCase):
    """create_app builds its own UnixConnector session when given a socket path."""

    login = AppTests.login
    status = AppTests.status
    wait_status = AppTests.wait_status
    auth = staticmethod(AppTests.auth)

    async def start(self, path, tv):
        app = create_app(make_config("http://beamos", api_socket=path), tv, ready_timeout=0.5, poll_interval=0.01)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_cast_and_stop_over_unix_socket(self):
        tmp = short_socket_dir()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "api.sock")
        relay = SyntheticRelay()
        runner = await serve_unix(relay.app(), path)
        self.addAsyncCleanup(runner.cleanup)

        tv = FakeTv([TvState.IDLE])
        client = await self.start(path, tv)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/cast", json=CAST_BODY, headers=headers)
        self.assertEqual(resp.status, 202)
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "playing")
        self.assertEqual(len(tv.launched), 1)
        self.assertEqual(relay.received_urls, [CAST_BODY["url"]])

        stream_id = data["relay"]["streamId"]
        resp = await client.post("/api/stop", json={"streamId": stream_id}, headers=headers)
        self.assertEqual(resp.status, 200)
        self.assertEqual(relay.stop_requests, [stream_id])
        self.assertIsNone(relay.stream_id)

    async def test_status_with_missing_socket_reports_unreachable(self):
        tmp = short_socket_dir()
        self.addCleanup(shutil.rmtree, tmp, True)
        client = await self.start(os.path.join(tmp, "absent.sock"), FakeTv([TvState.IDLE]))
        cookie, _ = await self.login(client)
        data = await self.status(client, cookie)
        self.assertEqual(data["relay"]["reachable"], False)
        self.assertIsNone(data["relay"]["streamId"])


CHROMECAST = TvConfig("bedroom", "Bedroom", "192.0.2.12", "", "", kind="chromecast")
KITCHEN = TvConfig("kitchen", "Kitchen", "192.0.2.20", "id-k", "cred-k")  # paired over Companion only
FAST_HEALTH = {"monitor_interval": 0.02, "stall_after": 5.0, "recover_first": 0.02, "recover_max_delay": 0.05,
               "recover_timeout": 5.0, "settle_after": 0.0}


class NoAirPlayTv(FakeTv):
    """Pairs over Companion, but the AirPlay step can't start."""

    async def start_pairing(self, host, protocol="companion"):
        if protocol == "airplay":
            raise PairError("No AirPlay service.")
        return await super().start_pairing(host, protocol)


class PairingAndResumeTests(IsolatedAsyncioTestCase):
    login = AppTests.login
    auth = staticmethod(AppTests.auth)
    status = AppTests.status
    wait_status = AppTests.wait_status

    def state_dir(self, tvs=None, cast=None) -> str:
        """A state directory, optionally holding a tvs.json and a cast.json (saved before a restart)."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        if tvs is not None:
            Path(tmp.name, "tvs.json").write_text(tvs_to_json(tvs), encoding="utf-8")
        if cast is not None:
            Path(tmp.name, "cast.json").write_text(json.dumps({"tvId": cast[0], "streamId": cast[1]}),
                                                   encoding="utf-8")
        return tmp.name

    async def start(self, tv, *, state_dir, tvs=TVS, relay=None, health=None, clock=time.monotonic):
        self.relay = relay or SyntheticRelay()
        relay_server = TestServer(self.relay.app())
        await relay_server.start_server()
        self.addAsyncCleanup(relay_server.close)
        relay_session = aiohttp.ClientSession()
        self.addAsyncCleanup(relay_session.close)
        config = dataclasses.replace(make_config(str(relay_server.make_url("")).rstrip("/")),
                                     tvs=tvs, state_dir=state_dir)
        app = create_app(config, tv, relay_session=relay_session, ready_timeout=0.5, poll_interval=0.01,
                         health=health, clock=clock)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    @staticmethod
    def ready_relay(stream_id: str) -> SyntheticRelay:
        """A relay that already holds a ready stream, as after a web restart."""
        relay = SyntheticRelay()
        relay.stream_id = stream_id
        relay._state = "ready"
        relay._playlist = "http://192.0.2.5:18763/resume/live.m3u8"
        return relay

    def assert_no_secrets(self, text: str, tv: FakeTv) -> None:
        for pairing in tv.pairings:
            self.assertNotIn(pairing.credentials, text)
        for secret in ("cred-lr", "ap-lr", "cred-of", "ap-of", "cred-k"):
            self.assertNotIn(secret, text)

    async def test_new_apple_tv_pairs_over_companion_then_airplay(self):
        state = self.state_dir()
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, state_dir=state)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/pairing", json={"name": "Den TV", "host": "192.0.2.30"}, headers=headers)
        self.assertEqual(resp.status, 201)
        pairing = (await resp.json())["pairing"]
        self.assertEqual(pairing["protocol"], "companion")

        resp = await client.post(f"/api/pairing/{pairing['id']}/pin", json={"pin": "1234"}, headers=headers)
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        body = json.loads(text)
        den = next(t for t in body["tvs"] if t["id"] == "den-tv")
        self.assertIs(den["needsPairing"], True)
        self.assertEqual(body["pairing"]["protocol"], "airplay")
        second = body["pairing"]["id"]
        self.assertNotEqual(second, pairing["id"])
        self.assert_no_secrets(text, tv)

        resp = await client.post(f"/api/pairing/{second}/pin", json={"pin": "5678"}, headers=headers)
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        body = json.loads(text)
        self.assertNotIn("pairing", body)
        self.assertIs(next(t for t in body["tvs"] if t["id"] == "den-tv")["needsPairing"], False)
        self.assert_no_secrets(text, tv)

        listed = json.loads(await (await client.get("/api/tvs", headers={"Cookie": cookie})).text())
        self.assertIs(next(t for t in listed["tvs"] if t["id"] == "den-tv")["needsPairing"], False)
        saved = json.loads(Path(state, "tvs.json").read_text(encoding="utf-8"))
        den_saved = next(t for t in saved if t["id"] == "den-tv")
        self.assertEqual(den_saved["credentials"], tv.pairings[0].credentials)
        self.assertEqual(den_saved["airplay_credentials"], tv.pairings[1].credentials)
        self.assertTrue(is_private(Path(state, "tvs.json")))

    async def test_pair_again_with_companion_only_goes_straight_to_airplay(self):
        state = self.state_dir(tvs=(KITCHEN,))
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, state_dir=state, tvs=(KITCHEN,))
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/pairing", json={"id": "kitchen"}, headers=headers)
        self.assertEqual(resp.status, 201)
        pairing = (await resp.json())["pairing"]
        self.assertEqual(pairing["protocol"], "airplay")

        resp = await client.post(f"/api/pairing/{pairing['id']}/pin", json={"pin": "5678"}, headers=headers)
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        self.assertNotIn("pairing", json.loads(text))
        saved = json.loads(Path(state, "tvs.json").read_text(encoding="utf-8"))
        kitchen = next(t for t in saved if t["id"] == "kitchen")
        self.assertEqual(kitchen["credentials"], "cred-k")
        self.assertEqual(kitchen["airplay_credentials"], tv.pairings[0].credentials)
        self.assert_no_secrets(text, tv)

    async def test_pair_again_on_companion_port_tv_asks_only_airplay_and_keeps_the_port(self):
        kitchen = dataclasses.replace(KITCHEN, companion_port=49153)  # another network segment, saved without discovery
        state = self.state_dir(tvs=(kitchen,))
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, state_dir=state, tvs=(kitchen,))
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/pairing", json={"id": "kitchen"}, headers=headers)
        pairing = (await resp.json())["pairing"]
        self.assertEqual(pairing["protocol"], "airplay")
        self.assertEqual(tv.pairings[0].identifier, "id-192.0.2.20")  # paired at the saved host
        resp = await client.post(f"/api/pairing/{pairing['id']}/pin", json={"pin": "5678"}, headers=headers)
        self.assertEqual(resp.status, 200)
        saved = next(t for t in json.loads(Path(state, "tvs.json").read_text(encoding="utf-8")) if t["id"] == "kitchen")
        self.assertEqual((saved["companion_port"], saved["credentials"]), (49153, "cred-k"))
        self.assertEqual(saved["airplay_credentials"], tv.pairings[0].credentials)

    async def test_pair_again_on_fully_paired_tv_starts_with_companion(self):
        state = self.state_dir()
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, state_dir=state)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/pairing", json={"id": "living-room"}, headers=headers)
        self.assertEqual(resp.status, 201)
        pairing = (await resp.json())["pairing"]
        self.assertEqual(pairing["protocol"], "companion")
        resp = await client.post(f"/api/pairing/{pairing['id']}/pin", json={"pin": "1234"}, headers=headers)
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        self.assertEqual(json.loads(text)["pairing"]["protocol"], "airplay")
        saved = json.loads(Path(state, "tvs.json").read_text(encoding="utf-8"))
        living = next(t for t in saved if t["id"] == "living-room")
        self.assertEqual(living["credentials"], tv.pairings[0].credentials)
        self.assertEqual(living["airplay_credentials"], "ap-lr")
        self.assert_no_secrets(text, tv)

    async def test_airplay_step_that_cannot_start_leaves_tv_needing_pairing(self):
        state = self.state_dir()
        tv = NoAirPlayTv([TvState.IDLE])
        client = await self.start(tv, state_dir=state)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/pairing", json={"name": "Den TV", "host": "192.0.2.30"}, headers=headers)
        pid = (await resp.json())["pairing"]["id"]
        resp = await client.post(f"/api/pairing/{pid}/pin", json={"pin": "1234"}, headers=headers)
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        body = json.loads(text)
        self.assertNotIn("pairing", body)
        self.assertIs(next(t for t in body["tvs"] if t["id"] == "den-tv")["needsPairing"], True)
        saved = json.loads(Path(state, "tvs.json").read_text(encoding="utf-8"))
        den = next(t for t in saved if t["id"] == "den-tv")
        self.assertEqual(den["credentials"], tv.pairings[0].credentials)
        self.assertNotIn("airplay_credentials", den)
        self.assert_no_secrets(text, tv)

    async def test_cast_to_apple_tv_without_airplay_credentials_fails_fast(self):
        state = self.state_dir()
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, state_dir=state, tvs=(KITCHEN,))
        cookie, csrf = await self.login(client)
        resp = await client.post("/api/cast", json={"tv": "kitchen", "url": "https://example.com/show"},
                                 headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 202)
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "failed")
        self.assertEqual(data["cast"]["error"]["code"], "tv_needs_pairing")
        self.assertEqual(self.relay.playlists, [])
        self.assertEqual(self.relay.received_urls, [])

    async def test_restart_reattaches_to_a_chromecast_still_playing(self):
        state = self.state_dir(tvs=(CHROMECAST,), cast=("bedroom", "s-resume"))
        tv = FakeTv([TvState.IDLE])  # the Chromecast reports its player PLAYING by default
        client = await self.start(tv, state_dir=state, tvs=(CHROMECAST,), relay=self.ready_relay("s-resume"),
                                  health=FAST_HEALTH)
        cookie, _ = await self.login(client)
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "playing")
        self.assertEqual(data["cast"]["tv"]["id"], "bedroom")
        self.assertEqual(tv.launched, [])
        self.assertEqual(tv.replays, [])

    async def test_restart_resumes_apple_tv_when_relay_still_holds_the_stream(self):
        state = self.state_dir(tvs=TVS, cast=("living-room", "s-resume"))
        tv = FakeTv([TvState.IDLE])
        tv.playbacks = [Playback("gone"), Playback("playing", None)]  # the AirPlay session died with the restart
        client = await self.start(tv, state_dir=state, relay=self.ready_relay("s-resume"), health=FAST_HEALTH)
        cookie, _ = await self.login(client)
        await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "playing")
        self.assertEqual([tv_id for tv_id, _ in tv.launched], ["living-room"])

    async def test_restart_with_another_stream_on_the_relay_goes_idle_and_forgets_the_cast(self):
        state = self.state_dir(tvs=TVS, cast=("living-room", "s-resume"))
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, state_dir=state, relay=self.ready_relay("s-other"), health=FAST_HEALTH)
        cookie, _ = await self.login(client)
        await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "idle")
        self.assertEqual(tv.launched, [])
        self.assertFalse(Path(state, "cast.json").exists())

    async def test_shutdown_closes_the_tv_controller(self):
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, state_dir=self.state_dir())
        self.assertFalse(tv.closed)
        await client.close()
        self.assertTrue(tv.closed)


FIRE_BODY = {"kind": "firetv", "name": "Den", "host": "192.0.2.13"}
FIRE_TV = TvConfig("den", "Den", "192.0.2.13", "", "", kind="firetv")


class FireTvPairingTests(IsolatedAsyncioTestCase):
    """Fire TV pairing: approval on the TV instead of a PIN, through the browser's pairing routes."""

    start = PairingAndResumeTests.start
    state_dir = PairingAndResumeTests.state_dir
    login = AppTests.login
    auth = staticmethod(AppTests.auth)
    status = AppTests.status

    async def open_pairing(self, client, headers, body=FIRE_BODY):
        resp = await client.post("/api/pairing", json=body, headers=headers)
        self.assertEqual(resp.status, 201, await resp.text())
        return (await resp.json())["pairing"]

    async def test_waiting_then_allowed_saves_the_fire_tv(self):
        state = self.state_dir(tvs=TVS)
        tv = FakeTv([TvState.IDLE], approve_after=2)
        client = await self.start(tv, state_dir=state, tvs=TVS)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        pairing = await self.open_pairing(client, headers)
        self.assertEqual((pairing["protocol"], pairing["expiresIn"]), ("adb", 90))
        url = f"/api/pairing/{pairing['id']}/approval"
        resp = await client.post(url, json={}, headers=headers)
        self.assertEqual(resp.status, 202)
        self.assertEqual(await resp.json(), {"pairing": {"state": "waiting"}})
        resp = await client.post(url, json={}, headers=headers)
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        den = next(t for t in json.loads(text)["tvs"] if t["id"] == "den")
        self.assertEqual(den, {"id": "den", "name": "Den", "host": "192.0.2.13", "kind": "firetv",
                               "needsPairing": False})
        saved = json.loads(Path(state, "tvs.json").read_text(encoding="utf-8"))
        self.assertEqual(next(t for t in saved if t["id"] == "den"),
                         {"id": "den", "name": "Den", "host": "192.0.2.13", "kind": "firetv"})
        self.assertEqual(len(saved), len(TVS) + 1)
        self.assertTrue(tv.approvals[0].closed)
        resp = await client.post(url, json={}, headers=headers)
        self.assertEqual(resp.status, 404)

    async def test_a_same_id_tv_of_another_host_is_refused_not_dropped(self):
        from beamos_web.app import STATE

        state = self.state_dir(tvs=TVS)
        tv = FakeTv([TvState.IDLE], approve_after=1)
        client = await self.start(tv, state_dir=state, tvs=TVS)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        pairing = await self.open_pairing(client, headers)
        clash = TvConfig("den", "Chromecast Den", "192.0.2.99", "", "", kind="chromecast")
        client.app[STATE].save_tvs((*TVS, clash))  # another TV takes the id while the viewer approves
        resp = await client.post(f"/api/pairing/{pairing['id']}/approval", json={}, headers=headers)
        self.assertEqual(resp.status, 400)
        self.assertEqual((await resp.json())["error"]["code"], "invalid_tv")
        saved = json.loads(Path(state, "tvs.json").read_text(encoding="utf-8"))
        self.assertEqual([(t["id"], t["host"]) for t in saved], [("living-room", "192.0.2.10"), ("office", "192.0.2.11"), ("den", "192.0.2.99")])

    async def test_each_refusal_is_reported_then_the_pairing_is_gone(self):
        for code, message in (
            ("pairing_not_approved", "Nobody chose Allow on the TV in time. Start again. If the TV showed no question, "
             "first turn ADB Debugging off and on again in Settings › My Fire TV › Developer Options."),
            ("pairing_refused", "The TV refused the connection. Start again and choose Allow."),
            ("pairing_not_remembered", "The TV allowed Beamos only once. Start again and tick Always allow from this computer."),
        ):
            with self.subTest(code=code):
                state = self.state_dir(tvs=TVS)
                tv = FakeTv([TvState.IDLE], approval_error=code)
                client = await self.start(tv, state_dir=state, tvs=TVS)
                cookie, csrf = await self.login(client)
                headers = self.auth(cookie, csrf)
                pairing = await self.open_pairing(client, headers)
                resp = await client.post(f"/api/pairing/{pairing['id']}/approval", json={}, headers=headers)
                self.assertEqual(resp.status, 409)
                self.assertEqual((await resp.json())["error"], {"code": code, "message": message})
                self.assertEqual(len(json.loads(Path(state, "tvs.json").read_text(encoding="utf-8"))), len(TVS))
                resp = await client.post(f"/api/pairing/{pairing['id']}/approval", json={}, headers=headers)
                self.assertEqual(resp.status, 404)

    async def test_pairing_expires_after_the_approval_window(self):
        state = self.state_dir(tvs=TVS)
        now = [100.0]
        tv = FakeTv([TvState.IDLE], approve_after=None)
        client = await self.start(tv, state_dir=state, tvs=TVS, clock=lambda: now[0])
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        pairing = await self.open_pairing(client, headers)
        now[0] += 106
        resp = await client.post(f"/api/pairing/{pairing['id']}/approval", json={}, headers=headers)
        self.assertEqual(resp.status, 404)
        self.assertEqual((await resp.json())["error"]["code"], "pairing_not_found")
        self.assertTrue(tv.approvals[0].closed)

    async def test_pin_and_approval_do_not_cross_over(self):
        state = self.state_dir(tvs=TVS)
        tv = FakeTv([TvState.IDLE], approve_after=None)
        client = await self.start(tv, state_dir=state, tvs=TVS)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        adb = await self.open_pairing(client, headers)
        resp = await client.post(f"/api/pairing/{adb['id']}/pin", json={"pin": "1234"}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "bad_pin"))
        self.assertFalse(tv.approvals[0].closed)
        await client.delete(f"/api/pairing/{adb['id']}", headers=headers)
        pin = await self.open_pairing(client, headers, {"name": "Den TV", "host": "192.0.2.30"})
        resp = await client.post(f"/api/pairing/{pin['id']}/approval", json={}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (404, "pairing_not_found"))

    async def test_refused_addresses_and_second_pairing(self):
        state = self.state_dir(tvs=TVS)
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=state, tvs=TVS)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        for host in ("127.0.0.1", "169.254.1.1", "224.0.0.1", "255.255.255.255", "192.0.2.10", "den.local"):
            with self.subTest(host=host):
                resp = await client.post("/api/pairing", json={**FIRE_BODY, "host": host}, headers=headers)
                self.assertEqual(resp.status, 400)
                self.assertEqual((await resp.json())["error"]["code"], "invalid_tv")
        pairing = await self.open_pairing(client, headers)
        resp = await client.post("/api/pairing", json=FIRE_BODY, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (409, "pairing_in_progress"))
        await client.delete(f"/api/pairing/{pairing['id']}", headers=headers)

    async def test_approval_needs_session_csrf_and_origin(self):
        state = self.state_dir(tvs=TVS)
        tv = FakeTv([TvState.IDLE], approve_after=None)
        client = await self.start(tv, state_dir=state, tvs=TVS)
        cookie, csrf = await self.login(client)
        pairing = await self.open_pairing(client, self.auth(cookie, csrf))
        url = f"/api/pairing/{pairing['id']}/approval"
        resp = await client.post(url, json={}, headers={"Origin": ORIGIN, "X-CSRF-Token": csrf})
        self.assertEqual(resp.status, 401)
        for headers in ({"Cookie": cookie, "Origin": ORIGIN},
                        self.auth(cookie, csrf, "http://evil.test")):
            resp = await client.post(url, json={}, headers=headers)
            self.assertEqual(resp.status, 403, headers)
        self.assertFalse(tv.approvals[0].closed)

    async def test_pairing_in_flight_is_closed_on_shutdown(self):
        state = self.state_dir(tvs=TVS)
        tv = FakeTv([TvState.IDLE], approve_after=None)
        client = await self.start(tv, state_dir=state, tvs=TVS)
        cookie, csrf = await self.login(client)
        await self.open_pairing(client, self.auth(cookie, csrf))
        await client.close()
        self.assertTrue(tv.approvals[0].closed)

    async def test_kind_must_be_firetv_for_a_new_pairing(self):
        state = self.state_dir(tvs=TVS)
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=state, tvs=TVS)
        cookie, csrf = await self.login(client)
        resp = await client.post("/api/pairing", json={**FIRE_BODY, "kind": "appletv"},
                                 headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 400)

    async def test_unreachable_fire_tv_gets_the_fire_tv_message(self):
        state = self.state_dir(tvs=TVS)
        client = await self.start(FakeTv([TvState.IDLE], pair_unreachable=True), state_dir=state, tvs=TVS)
        cookie, csrf = await self.login(client)
        resp = await client.post("/api/pairing", json=FIRE_BODY, headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 502)
        self.assertEqual((await resp.json())["error"], {
            "code": "tv_unreachable",
            "message": "No Fire TV answered at that address. Check that it is on and that ADB Debugging is turned on.",
        })

    async def test_repair_keeps_the_list_and_a_tv_being_paired_cannot_be_deleted(self):
        state = self.state_dir(tvs=(*TVS, FIRE_TV))
        tv = FakeTv([TvState.IDLE], approve_after=1)
        client = await self.start(tv, state_dir=state, tvs=(*TVS, FIRE_TV))
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        pairing = await self.open_pairing(client, headers, {"id": "den"})
        self.assertEqual(pairing["protocol"], "adb")
        resp = await client.delete("/api/tvs/den", headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (409, "tv_in_use"))
        resp = await client.post(f"/api/pairing/{pairing['id']}/approval", json={}, headers=headers)
        self.assertEqual(resp.status, 200)
        listed = (await resp.json())["tvs"]
        self.assertEqual([t["id"] for t in listed], ["living-room", "office", "den"])

    async def test_needs_pairing_comes_from_the_controller(self):
        state = self.state_dir(tvs=(*TVS, FIRE_TV))
        tv = FakeTv([TvState.IDLE], needs_pairing_ids={"den"})
        client = await self.start(tv, state_dir=state, tvs=(*TVS, FIRE_TV))
        cookie, _ = await self.login(client)
        listed = json.loads(await (await client.get("/api/tvs", headers={"Cookie": cookie})).text())["tvs"]
        self.assertIs(next(t for t in listed if t["id"] == "den")["needsPairing"], True)
        self.assertIs(next(t for t in listed if t["id"] == "office")["needsPairing"], False)

    async def test_approval_adds_the_host_to_the_allowed_devices(self):
        state = self.state_dir(tvs=TVS)
        tv = FakeTv([TvState.IDLE], approve_after=1)
        client = await self.start(tv, state_dir=state, tvs=TVS)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.put("/api/settings/clients", json={"restrict": True, "clients": []}, headers=headers)
        self.assertEqual(resp.status, 200)
        pairing = await self.open_pairing(client, headers)
        resp = await client.post(f"/api/pairing/{pairing['id']}/approval", json={}, headers=headers)
        self.assertEqual(resp.status, 200)
        self.assertIn("192.0.2.13", self.relay.clients)

    async def test_relay_status_is_handed_to_the_controller_and_never_reaches_the_browser(self):
        state = self.state_dir(tvs=TVS)
        tv = FakeTv([TvState.IDLE])
        relay = SyntheticRelay()
        relay.player = {"peer": "192.0.2.10", "page": 1700000000000, "state": "playing", "position": 12.5,
                        "muted": False, "visible": True, "fullscreen": True, "recoveries": 0, "ageMs": 40}
        client = await self.start(tv, state_dir=state, tvs=TVS, relay=relay)
        cookie, _ = await self.login(client)
        self.assertEqual(len(tv.relay_sources), 1)
        self.assertEqual((await tv.relay_sources[0]())["player"], relay.player)
        text = json.dumps(await self.status(client, cookie))
        for key in ("player", "peer", "fullscreen", "recoveries"):
            self.assertNotIn(key, text)

    async def test_unavailable_key_is_a_503_with_its_own_code(self):
        state = self.state_dir(tvs=TVS)
        tv = FakeTv([TvState.IDLE])
        tv.key_unavailable = True
        client = await self.start(tv, state_dir=state, tvs=TVS)
        cookie, csrf = await self.login(client)
        resp = await client.post("/api/pairing", json=FIRE_BODY, headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 503)
        self.assertEqual((await resp.json())["error"], {
            "code": "pairing_key_unavailable",
            "message": ("Beamos couldn't read or save its pairing key. The problem is on the Beamos server, "
                        "not the TV. Check its state directory, then try again."),
        })
