"""Project API (/api/v1): authentication, ownership, pause/resume, relay safety and no credential leaks."""

import asyncio
import dataclasses
import json
import logging
import secrets
import time
from unittest import IsolatedAsyncioTestCase

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from beamos_web.apikeys import digest
from beamos_web.app import CAST, create_app
from beamos_web.config import TvConfig
from beamos_web.tv import TvState
from tests import fakes
from tests.fakes import FakeTv, SyntheticRelay
from tests.test_app import CAST_BODY, ORIGIN, TVS, make_config

KEY_A = secrets.token_urlsafe(32)
KEY_B = secrets.token_urlsafe(32)
SOURCE = "https://example.com/watch?v=secret-source"
HOURS = 3600.0


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        if record.name == "aiohttp.access":  # the test servers log it; __main__ serves with access_log=None
            return
        self.lines.append(record.getMessage())


class ApiTests(IsolatedAsyncioTestCase):
    async def start(self, tv, *, relay=None, keys="default", token=fakes.TOKEN, clock=time.monotonic,
                    ready_timeout=0.5, tvs=None):
        self.relay = relay or SyntheticRelay(token=token)
        relay_server = TestServer(self.relay.app())
        await relay_server.start_server()
        self.addAsyncCleanup(relay_server.close)
        self.relay_url = str(relay_server.make_url("")).rstrip("/")
        self.session = aiohttp.ClientSession()
        self.addAsyncCleanup(self.session.close)
        if keys == "default":
            keys = {"alpha": digest(KEY_A), "beta": digest(KEY_B)}
        config = dataclasses.replace(make_config(self.relay_url), api_keys=keys, token=token,
                                     **({"tvs": tvs} if tvs is not None else {}))
        self.tv = tv
        app = create_app(config, tv, relay_session=self.session, clock=clock, ready_timeout=ready_timeout,
                         poll_interval=0.01)
        self.app = app
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    def capture_logs(self):
        handler = _Capture()
        root = logging.getLogger()
        old = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        for name in ("beamos_web", "aiohttp"):
            logging.getLogger(name).setLevel(logging.DEBUG)

        def undo():
            root.removeHandler(handler)
            root.setLevel(old)
            for name in ("beamos_web", "aiohttp"):
                logging.getLogger(name).setLevel(logging.NOTSET)

        self.addCleanup(undo)
        return handler

    async def call(self, client, method, path, key=KEY_A, body=None, headers=None):
        h = dict(headers or {})
        if key is not None:
            h["Authorization"] = f"Bearer {key}"
        resp = await client.request(method, path, headers=h, **({"json": body} if body is not None else {}))
        text = await resp.text()
        return resp, text, (json.loads(text) if text else None)

    async def cast(self, client, key=KEY_A, tv_id="living-room", url=SOURCE):
        resp, text, data = await self.call(client, "POST", "/api/v1/casts", key, {"tvId": tv_id, "url": url})
        self.assertEqual(resp.status, 202, text)
        return data["cast"]["castId"]

    async def phase(self, client, cast_id, key=KEY_A):
        resp, text, data = await self.call(client, "GET", f"/api/v1/casts/{cast_id}", key)
        self.assertEqual(resp.status, 200, text)
        return data["cast"]["phase"]

    async def wait_phase(self, client, cast_id, want, key=KEY_A, timeout=3.0):
        deadline = time.monotonic() + timeout
        while True:
            got = await self.phase(client, cast_id, key)
            if got == want:
                return
            if time.monotonic() > deadline:
                self.fail(f"phase {got!r}, wanted {want!r}")
            await asyncio.sleep(0.02)

    async def playing(self, client, **kw):
        cast_id = await self.cast(client, **kw)
        await self.wait_phase(client, cast_id, "playing")
        return cast_id

    async def settle(self, check, timeout=3.0):
        deadline = time.monotonic() + timeout
        while not check():
            if time.monotonic() > deadline:
                self.fail("condition not reached")
            await asyncio.sleep(0.01)

    # ---- authentication -------------------------------------------------------------------------

    ROUTES = (
        ("GET", "/api/v1/tvs"),
        ("POST", "/api/v1/casts"),
        ("GET", "/api/v1/casts/abc"),
        ("DELETE", "/api/v1/casts/abc"),
        ("POST", "/api/v1/casts/abc/pause"),
        ("POST", "/api/v1/casts/abc/resume"),
    )

    async def assert_all_401(self, client, headers):
        for method, path in self.ROUTES:
            resp = await client.request(method, path, headers=headers, json=CAST_BODY)
            self.assertEqual(resp.status, 401, (method, path, headers))
            self.assertEqual(resp.headers["WWW-Authenticate"], "Bearer")
            self.assertNotIn("Set-Cookie", resp.headers)
            self.assertEqual((await resp.json())["error"]["code"], "unauthorized")

    async def test_bad_credentials_are_401(self):
        client = await self.start(FakeTv([TvState.IDLE]), keys={"beta": digest(KEY_B)})
        bad = [
            {},
            {"Authorization": f"Basic {KEY_B}"},
            {"Authorization": f"bearer {KEY_B}"},
            {"Authorization": f"Bearer  {KEY_B}"},
            {"Authorization": "Bearer short"},
            {"Authorization": "Bearer " + "!" * 43},
            {"Authorization": f"Bearer {secrets.token_urlsafe(32)}"},
            {"Authorization": f"Bearer {KEY_A}"},  # revoked: digest absent from the mapping
        ]
        for headers in bad:
            await self.assert_all_401(client, headers)

    async def test_relay_token_is_refused_even_when_listed(self):
        token = secrets.token_urlsafe(32)
        client = await self.start(FakeTv([TvState.IDLE]), keys={"alpha": digest(token)}, token=token)
        await self.assert_all_401(client, {"Authorization": f"Bearer {token}"})

    async def test_api_disabled(self):
        client = await self.start(FakeTv([TvState.IDLE]), keys=None)
        await self.assert_all_401(client, {"Authorization": f"Bearer {KEY_A}"})

    async def test_session_cookie_is_not_an_api_credential(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        resp = await client.post("/api/login", json={"password": "correct horse battery"},
                                 headers={"Origin": ORIGIN})
        cookie = resp.headers["Set-Cookie"].split(";")[0]
        session = await client.get("/api/session", headers={"Cookie": cookie})
        csrf = (await session.json())["csrfToken"]
        await self.assert_all_401(client, {"Cookie": cookie, "Origin": ORIGIN, "X-CSRF-Token": csrf})

    async def test_bearer_is_not_a_page_credential(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        h = {"Authorization": f"Bearer {KEY_A}", "Origin": ORIGIN}
        for method, path in (("GET", "/api/status"), ("POST", "/api/cast"), ("POST", "/api/stop")):
            resp = await client.request(method, path, headers=h, json=CAST_BODY)
            self.assertEqual(resp.status, 401, path)

    async def test_cookies_origin_and_csrf_are_ignored_on_api(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        resp, _, data = await self.call(client, "GET", "/api/v1/tvs",
                                        headers={"Origin": "https://evil.example", "Cookie": "x=y"})
        self.assertEqual(resp.status, 200)
        self.assertEqual(data, {"tvs": [{"id": "living-room", "name": "Living Room", "kind": "appletv"},
                                        {"id": "office", "name": "Alex’s Office", "kind": "appletv"}]})
        self.assertNotIn("Access-Control-Allow-Origin", resp.headers)
        self.assertEqual(resp.headers["Cache-Control"], "no-store")

    async def test_fire_tv_is_listed_and_cast_by_key_without_secrets(self):
        den = TvConfig("den", "Den", "192.0.2.13", "", "", kind="firetv")
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, tvs=(*TVS, den))
        resp, text, data = await self.call(client, "GET", "/api/v1/tvs")
        self.assertEqual(resp.status, 200)
        self.assertIn({"id": "den", "name": "Den", "kind": "firetv"}, data["tvs"])
        for leaked in ("192.0.2.13", "needsPairing", "player", "credentials"):
            self.assertNotIn(leaked, text)
        cast_id = await self.cast(client, tv_id="den")
        await self.wait_phase(client, cast_id, "playing", timeout=5)
        self.assertEqual([tv_id for tv_id, _ in tv.launched], ["den"])

    # ---- start and read ---------------------------------------------------------------------------

    async def test_start_is_immediate_and_responses_hide_secrets(self):
        logs = self.capture_logs()
        client = await self.start(FakeTv([TvState.IDLE], delay=0.2))
        resp, text, data = await self.call(client, "POST", "/api/v1/casts", body={"tvId": "living-room", "url": SOURCE})
        self.assertEqual(resp.status, 202)
        cast = data["cast"]
        self.assertEqual(cast["phase"], "checking_tv")
        self.assertEqual(cast["tvId"], "living-room")
        self.assertEqual(set(cast), {"castId", "tvId", "phase", "error", "startedAt", "pausedAt", "waitedSeconds"})
        cast_id = cast["castId"]
        texts = [text]
        await self.wait_phase(client, cast_id, "playing", timeout=5)
        for _ in range(2):
            texts.append((await self.call(client, "GET", f"/api/v1/casts/{cast_id}"))[1])
        resp, text, _ = await self.call(client, "POST", f"/api/v1/casts/{cast_id}/pause")
        texts.append(text)
        stream = self.relay.stop_requests[0]
        joined = "\n".join(texts)
        for secret in ("playlistUrl", "live.m3u8", SOURCE, "example.com", stream, KEY_A, KEY_B, fakes.TOKEN):
            self.assertNotIn(secret, joined)
        self.assertNotIn(cast_id, "\n".join(logs.lines))

    async def test_validation(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        resp, _, data = await self.call(client, "POST", "/api/v1/casts", body=[1])
        self.assertEqual((resp.status, data["error"]["code"]), (400, "bad_request"))
        self.assertEqual(data["error"]["message"], "Send a JSON body.")
        for body in ({"tvId": "living-room", "url": "ftp://x"}, {"tvId": "living-room"},
                     {"tvId": "living-room", "url": "https://u:p@example.com/"}):
            resp, _, data = await self.call(client, "POST", "/api/v1/casts", body=body)
            self.assertEqual((resp.status, data["error"]["code"]), (400, "invalid_url"))
        for tv_id in ("nope", None, 3):
            resp, _, data = await self.call(client, "POST", "/api/v1/casts", body={"tvId": tv_id, "url": SOURCE})
            self.assertEqual((resp.status, data["error"]["code"]), (400, "unknown_tv"))
            self.assertEqual(data["error"]["message"], "Use a TV id from GET /api/v1/tvs.")
        self.assertEqual(self.relay.received_urls, [])

    # ---- ownership and stale ids ------------------------------------------------------------------

    async def test_other_project_gets_404_and_nothing_changes(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cast_id = await self.playing(client)
        for method, suffix in (("GET", ""), ("DELETE", ""), ("POST", "/pause"), ("POST", "/resume")):
            resp, _, data = await self.call(client, method, f"/api/v1/casts/{cast_id}{suffix}", KEY_B)
            self.assertEqual((resp.status, data["error"]["code"]), (404, "cast_not_found"), (method, suffix))
            self.assertEqual(data["error"]["message"], "No cast with that id for this key.")
        self.assertEqual(self.relay.stop_requests, [])
        self.assertIsNotNone(self.relay.stream_id)
        self.assertEqual(await self.phase(client, cast_id), "playing")

    async def test_page_cast_is_invisible_to_projects(self):
        client = await self.start(FakeTv([TvState.IDLE], delay=0.2))
        resp = await client.post("/api/login", json={"password": "correct horse battery"},
                                 headers={"Origin": ORIGIN})
        cookie = resp.headers["Set-Cookie"].split(";")[0]
        csrf = (await (await client.get("/api/session", headers={"Cookie": cookie})).json())["csrfToken"]
        resp = await client.post("/api/cast", json=CAST_BODY,
                                 headers={"Cookie": cookie, "Origin": ORIGIN, "X-CSRF-Token": csrf})
        self.assertEqual(resp.status, 202)
        page_id = self.app[CAST].cast_id
        self.assertIsNotNone(page_id)
        for method, suffix in (("GET", ""), ("DELETE", ""), ("POST", "/pause"), ("POST", "/resume")):
            resp, _, data = await self.call(client, method, f"/api/v1/casts/{page_id}{suffix}")
            self.assertEqual((resp.status, data["error"]["code"]), (404, "cast_not_found"))
        # and the page cast blocks a project cast
        resp, _, data = await self.call(client, "POST", "/api/v1/casts", body={"tvId": "living-room", "url": SOURCE})
        self.assertEqual((resp.status, data["error"]["code"]), (409, "cast_in_progress"))
        self.assertEqual(data["error"]["message"], "A cast is already in progress.")
        await self.settle(lambda: self.app[CAST].snapshot()["phase"] == "playing", 5)

    async def test_ownership_is_checked_before_acting_during_a_job(self):
        client = await self.start(FakeTv([TvState.IDLE], delay=0.2))
        cast_id = await self.cast(client)
        resp, _, data = await self.call(client, "DELETE", f"/api/v1/casts/{cast_id}", KEY_B)
        self.assertEqual((resp.status, data["error"]["code"]), (404, "cast_not_found"))
        self.assertEqual(await self.phase(client, cast_id), "checking_tv")
        await self.wait_phase(client, cast_id, "playing", timeout=5)  # the job continued
        # owner cancels a fresh one mid-job
        resp, _, _ = await self.call(client, "DELETE", f"/api/v1/casts/{cast_id}")
        self.assertEqual(resp.status, 200)
        self.tv.delay = 0.3
        second = await self.cast(client)
        resp, _, data = await self.call(client, "DELETE", f"/api/v1/casts/{second}")
        self.assertEqual((resp.status, data["cast"]["phase"]), (200, "cancelled"))
        self.assertIsNone(self.relay.stream_id)

    async def test_stale_and_malformed_ids(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        first = await self.playing(client)
        resp, _, _ = await self.call(client, "DELETE", f"/api/v1/casts/{first}")
        self.assertEqual(resp.status, 200)
        second = await self.cast(client)
        self.assertNotEqual(first, second)
        for cast_id in (first, secrets.token_urlsafe(18), "a" * 65, "a.b", "a%20b", "a" * 64):
            for method, suffix in (("GET", ""), ("DELETE", ""), ("POST", "/pause"), ("POST", "/resume")):
                resp, _, data = await self.call(client, method, f"/api/v1/casts/{cast_id}{suffix}")
                self.assertEqual((resp.status, data["error"]["code"]), (404, "cast_not_found"), cast_id)
        await self.wait_phase(client, second, "playing")

    async def test_busy_between_projects(self):
        client = await self.start(FakeTv([TvState.IDLE], delay=0.2))
        await self.cast(client)
        resp, _, data = await self.call(client, "POST", "/api/v1/casts", KEY_B,
                                        {"tvId": "office", "url": SOURCE})
        self.assertEqual((resp.status, data["error"]["code"]), (409, "cast_in_progress"))

    # ---- pause and resume -------------------------------------------------------------------------

    async def test_pause_and_resume_end_to_end(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cast_id = await self.playing(client)
        first_stream = self.relay.stream_id
        resp, _, data = await self.call(client, "POST", f"/api/v1/casts/{cast_id}/pause")
        self.assertEqual((resp.status, data["cast"]["phase"]), (200, "paused"))
        self.assertIsNotNone(data["cast"]["pausedAt"])
        self.assertEqual(self.relay.stop_requests, [first_stream])
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(await self.phase(client, cast_id), "paused")
        resp, _, data = await self.call(client, "POST", f"/api/v1/casts/{cast_id}/resume")
        self.assertEqual((resp.status, data["cast"]["castId"]), (202, cast_id))
        resp, _, data = await self.call(client, "POST", f"/api/v1/casts/{cast_id}/resume")
        self.assertEqual((resp.status, data["error"]["code"]), (409, "cast_in_progress"))
        await self.wait_phase(client, cast_id, "playing")
        self.assertNotEqual(self.relay.stream_id, first_stream)
        self.assertEqual(self.relay.received_urls, [SOURCE, SOURCE])
        self.assertEqual(len(self.tv.launched), 2)
        self.assertNotEqual(self.tv.launched[0][1], self.tv.launched[1][1])
        self.assertEqual(self.tv.wake_calls, 0)

    async def test_resume_while_tv_busy_returns_to_paused_and_can_retry(self):
        client = await self.start(FakeTv([TvState.IDLE, TvState.IDLE, TvState.BUSY, TvState.IDLE]))
        cast_id = await self.playing(client)
        await self.call(client, "POST", f"/api/v1/casts/{cast_id}/pause")
        await self.call(client, "POST", f"/api/v1/casts/{cast_id}/resume")
        await self.wait_phase(client, cast_id, "paused")
        _, _, data = await self.call(client, "GET", f"/api/v1/casts/{cast_id}")
        self.assertEqual(data["cast"]["error"]["code"], "tv_busy")
        self.assertEqual(len(self.tv.launched), 1)
        self.assertIsNone(self.relay.stream_id)
        resp, _, _ = await self.call(client, "POST", f"/api/v1/casts/{cast_id}/resume")
        self.assertEqual(resp.status, 202)
        await self.wait_phase(client, cast_id, "playing")
        self.assertEqual(len(self.tv.launched), 2)

    async def test_wrong_state_conflicts(self):
        client = await self.start(FakeTv([TvState.IDLE], delay=0.2))
        cast_id = await self.cast(client)
        resp, _, data = await self.call(client, "POST", f"/api/v1/casts/{cast_id}/pause")
        self.assertEqual((resp.status, data["error"]["code"]), (409, "not_playing"))
        self.assertEqual(data["error"]["message"], "This cast isn't playing.")
        await self.wait_phase(client, cast_id, "playing", timeout=5)
        resp, _, data = await self.call(client, "POST", f"/api/v1/casts/{cast_id}/resume")
        self.assertEqual((resp.status, data["error"]["code"]), (409, "not_paused"))
        self.assertEqual(data["error"]["message"], "This cast isn't paused.")
        self.assertEqual(self.relay.stop_requests, [])

    async def test_pause_after_ha_replaced_the_stream(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cast_id = await self.playing(client)
        self.relay.stream_id = "s-ha-replacement"
        resp, _, data = await self.call(client, "POST", f"/api/v1/casts/{cast_id}/pause")
        self.assertEqual((resp.status, data["error"]["code"]), (409, "stream_changed"))
        self.assertEqual(data["error"]["message"], "The stream changed. Check the status and try again.")
        self.assertEqual(self.relay.stream_id, "s-ha-replacement")
        self.assertEqual(await self.phase(client, cast_id), "ended")

    async def test_get_ends_a_playing_cast_whose_stream_was_replaced(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cast_id = await self.playing(client)
        self.relay.stream_id = "s-ha-replacement"
        self.assertEqual(await self.phase(client, cast_id), "ended")
        resp, _, data = await self.call(client, "DELETE", f"/api/v1/casts/{cast_id}")
        self.assertEqual((resp.status, data["cast"]["phase"]), (200, "ended"))
        self.assertEqual(self.relay.stop_requests, [])

    async def test_expiry_of_a_paused_cast(self):
        clock = FakeClock()
        client = await self.start(FakeTv([TvState.IDLE]), clock=clock)
        cast_id = await self.playing(client)
        await self.call(client, "POST", f"/api/v1/casts/{cast_id}/pause")
        clock.now += 3 * HOURS + 1
        self.assertEqual(await self.phase(client, cast_id), "ended")
        resp, _, data = await self.call(client, "POST", f"/api/v1/casts/{cast_id}/resume")
        self.assertEqual((resp.status, data["error"]["code"]), (409, "cast_expired"))
        self.assertEqual(data["error"]["message"], "This cast is more than 3 hours old. Start a new one.")
        self.assertEqual(len(self.relay.received_urls), 1)

    async def test_expiry_seen_first_by_resume_or_pause(self):
        clock = FakeClock()
        client = await self.start(FakeTv([TvState.IDLE]), clock=clock)
        cast_id = await self.playing(client)
        await self.call(client, "POST", f"/api/v1/casts/{cast_id}/pause")
        clock.now += 3 * HOURS + 1
        resp, _, data = await self.call(client, "POST", f"/api/v1/casts/{cast_id}/resume")
        self.assertEqual((resp.status, data["error"]["code"]), (409, "cast_expired"))
        resp, _, data = await self.call(client, "POST", f"/api/v1/casts/{cast_id}/pause")
        self.assertEqual((resp.status, data["error"]["code"]), (409, "cast_expired"))

    async def test_relay_failure_on_stop_is_502_and_state_unchanged(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cast_id = await self.playing(client)
        self.relay.next_response = (500, "{}")
        resp, _, data = await self.call(client, "POST", f"/api/v1/casts/{cast_id}/pause")
        self.assertEqual(resp.status, 502)
        self.assertEqual(data["error"]["code"], "relay_bad_response" if data["error"]["code"] != "relay_unreachable"
                         else "relay_unreachable")
        self.assertEqual(await self.phase(client, cast_id), "playing")

    # ---- relay safety -------------------------------------------------------------------------------

    async def test_ha_stream_is_never_stopped(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        async with self.session.post(self.relay_url + "/streams", json={"url": "https://ha.example/x"},
                                     headers={"Authorization": f"Bearer {fakes.TOKEN}"}) as r:
            self.assertEqual(r.status, 202)
        ha_stream = self.relay.stream_id
        cast_id = await self.cast(client)
        await self.wait_phase(client, cast_id, "failed")
        _, _, data = await self.call(client, "GET", f"/api/v1/casts/{cast_id}")
        self.assertEqual(data["cast"]["error"]["code"], "relay_busy")
        resp, _, data = await self.call(client, "DELETE", f"/api/v1/casts/{cast_id}")
        self.assertEqual((resp.status, data["cast"]["phase"]), (200, "failed"))
        self.assertEqual(self.relay.stop_requests, [])
        self.assertEqual(self.relay.stream_id, ha_stream)

    # ---- races --------------------------------------------------------------------------------------

    async def test_concurrent_pauses(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cast_id = await self.playing(client)
        results = await asyncio.gather(
            *(self.call(client, "POST", f"/api/v1/casts/{cast_id}/pause") for _ in range(2)))
        self.assertEqual(sorted(r[0].status for r in results), [200, 409])
        self.assertEqual(len(self.relay.stop_requests), 1)
        self.assertEqual(await self.phase(client, cast_id), "paused")

    async def test_concurrent_delete_and_resume_leave_nothing_running(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cast_id = await self.playing(client)
        await self.call(client, "POST", f"/api/v1/casts/{cast_id}/pause")
        results = await asyncio.gather(
            self.call(client, "DELETE", f"/api/v1/casts/{cast_id}"),
            self.call(client, "POST", f"/api/v1/casts/{cast_id}/resume"),
        )
        for resp, text, _ in results:
            self.assertIn(resp.status, (200, 202, 409), text)
        await self.settle(lambda: self.app[CAST].snapshot()["phase"] in ("cancelled", "ended", "failed"))
        await self.settle(lambda: self.relay.stream_id is None)
        self.assertEqual(await self.phase(client, cast_id), "cancelled")

    async def test_delete_stops_a_playing_cast_and_is_idempotent(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cast_id = await self.playing(client)
        stream = self.relay.stream_id
        for _ in range(2):
            resp, _, data = await self.call(client, "DELETE", f"/api/v1/casts/{cast_id}")
            self.assertEqual((resp.status, data["cast"]["phase"]), (200, "cancelled"))
        self.assertEqual(self.relay.stop_requests, [stream])

    # ---- logs ---------------------------------------------------------------------------------------

    async def test_no_credentials_in_logs(self):
        logs = self.capture_logs()
        client = await self.start(FakeTv([TvState.IDLE]))
        await self.call(client, "GET", "/api/v1/tvs", KEY_B + "x")
        cast_id = await self.playing(client)
        await self.call(client, "POST", f"/api/v1/casts/{cast_id}/pause")
        await self.call(client, "POST", f"/api/v1/casts/{cast_id}/resume")
        await self.wait_phase(client, cast_id, "playing")
        await self.call(client, "DELETE", f"/api/v1/casts/{cast_id}", KEY_B)
        await self.call(client, "DELETE", f"/api/v1/casts/{cast_id}")
        text = "\n".join(logs.lines)
        self.assertIn("api auth failed", text)
        self.assertIn("api project=alpha action=pause result=ok", text)
        for secret in [KEY_A, KEY_B, KEY_B + "x", fakes.TOKEN, SOURCE, "example.com", cast_id, *self.relay.playlists,
                       *(s for s in self.relay.stop_requests if s)]:
            self.assertNotIn(secret, text)
