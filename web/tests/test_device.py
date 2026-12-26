"""The stream for a browser: DeviceStream through /api/device, its media pass-through and the status."""

import asyncio
from unittest import IsolatedAsyncioTestCase, mock

import aiohttp
from aiohttp import web

from beamos_web.app import DEVICE, VIEWERS
from beamos_web.tv import TvState
from tests import fakes
from tests import test_app as ta
from tests.fakes import FIXTURES, FakeTv, SyntheticRelay

URL = "https://example.com/live"
OTHER = "https://example.com/other"
CHOICE = "0123456789abcdef" * 2


class DeviceTests(IsolatedAsyncioTestCase):
    start = ta.AppTests.start
    login = ta.AppTests.login
    auth = staticmethod(ta.AppTests.auth)
    status = ta.AppTests.status
    wait_status = ta.AppTests.wait_status

    async def open(self, relay=None):
        client = await self.start(FakeTv([TvState.IDLE]), relay=relay)
        cookie, csrf = await self.login(client)
        return client, cookie, self.auth(cookie, csrf)

    async def play(self, client, headers, status=202, **body):
        resp = await client.post("/api/device", json=body or {"url": URL}, headers=headers)
        self.assertEqual(resp.status, status, await resp.text())
        return await resp.json()

    async def test_checks_session_origin_then_csrf(self):
        client, cookie, headers = await self.open()
        for path in ("/api/device", "/api/device/stop"):
            self.assertEqual((await client.post(path, json={})).status, 401)
            for bad in ({**headers, "Origin": "https://evil.example"}, {**headers, "X-CSRF-Token": "x"}):
                self.assertEqual((await client.post(path, json={}, headers=bad)).status, 403)
        self.assertEqual((await client.get(f"/api/device/{'0' * 24}/live.m3u8")).status, 401)
        self.assertEqual((self.relay.device_sources, self.relay.device_media), ([], []))

    async def test_refuses_bad_bodies(self):
        client, _, headers = await self.open()
        for body in ({"url": "ftp://x"}, {"choiceId": "x"}, {"url": URL, "choiceId": CHOICE}, {"replace": "0" * 24}):
            self.assertEqual((await self.play(client, headers, 400, **body))["error"]["code"], "invalid_url")
        for replace in ("", "../current", 5, "0" * 25):
            self.assertEqual((await self.play(client, headers, 400, url=URL, replace=replace))["error"]["code"], "bad_request")
            stop = await client.post("/api/device/stop", json={"streamId": replace}, headers=headers)
            self.assertEqual(stop.status, 400)
        self.assertEqual(self.relay.device_sources, [])

    async def test_plays_beside_a_tv_cast_and_stops_alone(self):
        client, cookie, headers = await self.open()
        await client.post("/api/cast", json=ta.CAST_BODY, headers=headers)
        before = await self.wait_status(client, cookie, lambda s: s["cast"]["phase"] == "playing")
        self.assertEqual(before["device"], {"state": "idle", "streamId": None, "error": None, "screen": None, "waitingFor": None})
        started = (await self.play(client, headers, choiceId=CHOICE))["device"]
        self.assertEqual((started["state"], self.relay.device_sources), ("starting", [{"choiceId": CHOICE}]))
        both = await self.status(client, cookie)
        self.assertEqual((both["cast"], both["relay"]), (before["cast"], before["relay"]))
        self.assertEqual(both["device"], {"state": "ready", "streamId": started["streamId"], "error": None, "screen": None, "waitingFor": None})
        wrong = await client.post("/api/device/stop", json={"streamId": "0" * 24}, headers=headers)
        self.assertEqual((wrong.status, (await wrong.json())["error"]["code"]), (409, "stream_changed"))
        stopped = await client.post("/api/device/stop", json={"streamId": started["streamId"]}, headers=headers)
        self.assertEqual((await stopped.json())["device"]["state"], "idle")
        after = await self.status(client, cookie)
        self.assertEqual((after["cast"], after["device"]["state"]), (before["cast"], "idle"))
        self.assertEqual(self.relay.stop_requests, [])

    async def test_the_same_item_joins_and_another_needs_the_running_stream_named(self):
        client, _, headers = await self.open()
        first = (await self.play(client, headers))["device"]["streamId"]
        self.assertEqual((await self.play(client, headers))["device"]["streamId"], first)
        self.assertEqual(len(self.relay.device_sources), 1)
        for body in ({"url": OTHER}, {"url": OTHER, "replace": "0" * 24}, {"choiceId": CHOICE}):
            self.assertEqual((await self.play(client, headers, 409, **body))["error"]["code"], "device_busy")
        self.assertEqual(self.relay.device_id, first)
        second = (await self.play(client, headers, url=OTHER, replace=first))["device"]["streamId"]
        self.assertNotEqual(second, first)
        self.assertEqual(self.relay.device_sources, [{"url": URL}, {"url": OTHER}])

    async def test_two_browsers_at_the_same_moment_start_one_stream(self):
        client, _, headers = await self.open()
        replies = await asyncio.gather(*(client.post("/api/device", json={"url": u}, headers=headers) for u in (URL, URL, OTHER)))
        self.assertEqual(sorted(r.status for r in replies), [202, 202, 409])
        self.assertEqual(self.relay.device_sources, [{"url": URL}])

    async def test_a_stream_started_before_a_restart_of_this_program_is_not_taken_for_the_same_item(self):
        relay = SyntheticRelay()
        relay.device_state, relay.device_id = "ready", "a" * 24
        client, _, headers = await self.open(relay)
        await self.play(client, headers, 409)
        await self.play(client, headers, url=URL, replace="a" * 24)

    async def test_a_failed_stream_shows_fixed_text_and_can_be_started_again(self):
        client, cookie, headers = await self.open()
        await self.play(client, headers)
        self.relay.device_state, self.relay.device_error = "failed", "no_stream_found"
        client.app[DEVICE]._at = None
        self.assertEqual((await self.status(client, cookie))["device"]["error"], "No video stream was found on that page.")
        await self.play(client, headers)

    async def test_media_reaches_only_the_browser_unchanged(self):
        client, cookie, headers = await self.open()
        stream = (await self.play(client, headers))["device"]["streamId"]
        base = f"/api/device/{stream}/"
        playlist = await client.get(base + "live.m3u8", headers={"Cookie": cookie})
        self.assertEqual((playlist.status, playlist.content_type), (200, "application/vnd.apple.mpegurl"))
        text = await playlist.text()
        self.assertIn("\n0.ts\n", text)
        self.assertNotIn("://", text)
        segment = await client.get(base + "1.ts", headers={"Cookie": cookie})
        self.assertEqual((segment.status, segment.content_type), (200, "video/mp2t"))
        self.assertEqual(await segment.read(), (FIXTURES / "01.ts").read_bytes())
        for resp in (playlist, segment):
            self.assertEqual(resp.headers["Cache-Control"], "no-store")
            self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(resp.headers["Content-Security-Policy"], ta.CSP)
        gone = await client.get(f"/api/device/{'0' * 24}/live.m3u8", headers={"Cookie": cookie})
        self.assertEqual((gone.status, (await gone.json())["error"]["code"]), (404, "stream_not_found"))
        asked = len(self.relay.device_media)
        for bad in ("player", "hls.js", "live.m3u8x", "-1.ts", "1" * 13 + ".ts", "%2e%2e/current"):
            self.assertEqual((await client.get(base + bad, headers={"Cookie": cookie})).status, 404, bad)
        self.assertEqual(len(self.relay.device_media), asked)

    async def test_media_is_passed_on_as_it_comes_and_cut_off_when_the_relay_breaks(self):
        release = asyncio.Event()
        relay = SyntheticRelay()

        async def slow(request):
            out = web.StreamResponse()
            out.content_type, out.content_length = "text/html", 8
            await out.prepare(request)
            await out.write(b"half")
            await release.wait()
            request.transport.close()
            return out

        relay._device_file = slow
        client, cookie, headers = await self.open(relay)
        resp = await client.get(f"/api/device/{'0' * 24}/1.ts", headers={"Cookie": cookie})
        self.assertEqual(await asyncio.wait_for(resp.content.readexactly(4), 2), b"half")
        self.assertEqual(resp.content_type, "video/mp2t")
        release.set()
        with self.assertRaises(aiohttp.ClientPayloadError):
            await resp.read()

    async def stalled_viewer(self):
        """A signed-in browser that asks for a large segment and never reads it."""
        relay = SyntheticRelay()
        served = asyncio.Event()

        async def big(request):
            try:
                out = web.StreamResponse()
                await out.prepare(request)
                for _ in range(400):
                    await out.write(bytes(100_000))
                return out
            finally:
                served.set()

        relay._device_file = big
        client, cookie, _ = await self.open(relay)
        _, writer = await asyncio.open_connection(client.host, client.port, limit=1024)
        self.addCleanup(writer.close)
        writer.write(f"GET /api/device/{'0' * 24}/1.ts HTTP/1.1\r\nHost: x\r\nCookie: {cookie}\r\n\r\n".encode())
        async with asyncio.timeout(3):
            while not client.app[VIEWERS]:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.3)
        self.assertFalse(served.is_set())
        return client, served

    async def test_a_viewer_that_stops_reading_is_cut_off_and_frees_the_relay(self):
        with mock.patch("beamos_web.app.DEVICE_MEDIA_SECONDS", 1.0):
            client, served = await self.stalled_viewer()
            await asyncio.wait_for(served.wait(), 3)
        self.assertFalse(client.app[VIEWERS])

    async def test_a_viewer_that_stops_reading_does_not_hold_up_a_shutdown(self):
        client, _ = await self.stalled_viewer()
        await asyncio.wait_for(client.close(), 3)

    async def test_an_older_relay_says_so(self):
        relay = SyntheticRelay()
        relay.device_supported = False
        client, cookie, headers = await self.open(relay)
        self.assertIsNone((await self.status(client, cookie))["device"])
        self.assertEqual((await self.play(client, headers, 503))["error"]["code"], "device_unavailable")

    async def test_an_unreachable_relay(self):
        client = await self.start(FakeTv([TvState.IDLE]), api_url=fakes.unused_origin())
        cookie, csrf = await self.login(client)
        self.assertEqual((await self.status(client, cookie))["device"],
                         {"state": None, "streamId": None, "error": "Can't reach the Beamos service.", "screen": None, "waitingFor": None})
        await self.play(client, self.auth(cookie, csrf), 502)
        media = await client.get(f"/api/device/{'0' * 24}/1.ts", headers={"Cookie": cookie})
        self.assertEqual(media.status, 502)

    async def test_plugins_cannot_change_while_it_plays(self):
        client, _, headers = await self.open()
        await self.play(client, headers)
        for resp in (await client.post("/api/plugins/install", json={"checkId": "x"}, headers=headers),
                     await client.delete("/api/plugins/demo", headers=headers)):
            self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (409, "casting"))

    async def test_a_wait_for_a_browser_is_passed_on(self):
        client, cookie, headers = await self.open()
        await self.play(client, headers)
        self.relay.waiting = True
        client.app[DEVICE]._at = None
        self.assertEqual((await self.status(client, cookie))["device"]["waitingFor"], "browser")

    async def test_the_saved_buffer_size_is_sent_before_a_start_and_the_screen_is_passed_on(self):
        client, cookie, headers = await self.open()
        await self.play(client, headers)
        self.assertEqual(self.relay.buffer_puts, [None])
        for sent, shown in (("reconnecting", "reconnecting"), ("<b>", None)):
            self.relay.device_screen = sent
            client.app[DEVICE]._at = None
            self.assertEqual((await self.status(client, cookie))["device"]["screen"], shown)
