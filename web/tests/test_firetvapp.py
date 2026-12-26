"""Offline tests for beamos_web.devices.firetvapp: whole casts against the stand-in app, a stand-in for the TV's own
launcher and the synthetic relay."""

import asyncio
import dataclasses
import time
from unittest import IsolatedAsyncioTestCase

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from beamos_web.cast import CastManager
from beamos_web.devices import RoutingController, firetvapp
from beamos_web.devices import firetvlink as link
from beamos_web.relay import RelayClient
from beamos_web.tv import TvAppClosed, TvConfig, TvNeedsPairing, TvState, TvUnreachable
from tests.fake_adb import player
from tests.fake_firetvapp import FakeFireTvApp
from tests.fakes import TOKEN, FakeTv, SyntheticRelay
from tests.test_cast import settle
from tests.test_roku_cast import TIMINGS, URL

HOST = "192.0.2.70"
NO_KEYS = TvConfig("den", "Den", HOST, "", "", kind="firetvapp")


class App(FakeFireTvApp):
    """The app with a screen: it opens the page, which reports to the relay, and closes after its video."""

    def __init__(self, relay: SyntheticRelay) -> None:
        super().__init__()
        self.relay = relay
        self.open = False
        self.page_loads = True
        self.takeovers: list[str] = []

    def _do(self, path, pairing, form):
        status, answer = super()._do(path, pairing, form)
        if path == "/v1/play" and status == 200:
            self.takeovers.append(form["takeover"])
            if self.page_loads:
                self.report("playing")
            else:
                self.close()
        if path == "/v1/stop" and self.playing is None:
            self.open = False
        return status, answer

    def report(self, state: str, position: float = 1.0) -> None:
        self.relay.player = {**player(HOST, time.time(), state, position=position), "ageMs": 0}

    def close(self) -> None:
        """Back or Home."""
        self.playing, self.open = None, False


class FireTvAppTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.http = aiohttp.ClientSession()
        self.addAsyncCleanup(self.http.close)
        self.relay = SyntheticRelay()
        self.relay.playlist_override = f"http://192.0.2.5:18763/{'ab' * 32}/live.m3u8"
        server = TestServer(self.relay.app())
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.client = RelayClient(str(server.make_url("")).rstrip("/"), TOKEN, self.http, timeout=2.0)
        self.app = App(self.relay)
        self.app_port = await self.app.start()
        self.addAsyncCleanup(self.app.stop)
        # Hangs up at once: Windows needs 2 s to refuse a connection to a port that nobody has.
        closed = await asyncio.start_server(lambda _, writer: writer.close(), "127.0.0.1", 0)
        self.addCleanup(closed.close)
        self.nobody = closed.sockets[0].getsockname()[1]
        self.installed = True
        self.tv_on = True
        self.launches: list[bytes] = []
        launcher = web.Application()
        launcher.router.add_get("/apps/Beamos", self.dial_state)
        launcher.router.add_post("/apps/Beamos", self.dial_launch)
        self.launcher = TestServer(launcher)
        await self.launcher.start_server()
        self.addAsyncCleanup(self.launcher.close)

        self.app.open = True
        _, keys = await link.pair("127.0.0.1", self.app.code, "Beamos", self.app_port)
        self.app.accepted.clear()
        self.app.open = False
        self.tv = dataclasses.replace(NO_KEYS, identifier=keys.tv.hex(), credentials=firetvapp.credentials(keys))
        self.other = TvConfig("hall", "Hall", "192.0.2.10", "id", "cred", kind="appletv", airplay_credentials="ap")
        self.ctl = firetvapp.FireTvAppController(dial=self.dial, poll=0.01, open_wait=0.3, page_wait=0.3)
        self.ctl.use_relay(self.client.current)

    def dial(self, host, port):
        self.assertEqual(host, HOST)
        if port == 8009:
            return "127.0.0.1", self.launcher.port if self.tv_on else self.nobody
        self.assertEqual(port, 18790)
        return "127.0.0.1", self.app_port if self.tv_on and self.app.open else self.nobody

    async def dial_state(self, request):
        return web.Response(text="<service/>")

    async def dial_launch(self, request):
        self.launches.append(await request.read())
        self.app.open = self.installed
        return web.Response(status=201)

    def build(self, **overrides):
        self.apple = FakeTv([TvState.IDLE])
        routing = RoutingController(appletv=self.apple, firetvapp=self.ctl)
        manager = CastManager(self.client, routing, (self.tv, self.other), **{**TIMINGS, **overrides})
        self.addAsyncCleanup(manager.close)
        return manager

    async def cast(self, manager, owner=None):
        manager.start("den", URL, owner)
        return await settle(manager)

    async def until(self, predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(0.01)

    # ---- casts ----

    async def test_a_cast_opens_the_app_and_a_stop_closes_it(self):
        manager = self.build()
        snap = await self.cast(manager)
        self.assertEqual((snap["phase"], snap["error"]), ("playing", None))
        self.assertEqual(self.launches, [b""])
        self.assertEqual(self.app.playing[1], self.relay.playlists[-1].replace("/live.m3u8", "/player"))
        manager.release_tv(snap["streamId"])
        await self.until(lambda: not self.app.open)

    async def test_an_open_app_is_not_opened_again(self):
        self.app.open = True
        self.assertEqual((await self.cast(self.build()))["phase"], "playing")
        self.assertEqual(self.launches, [])

    async def test_a_cast_takes_over_from_another_beamos(self):
        self.app.open, self.app.playing = True, (b"someone else", "x")
        self.assertEqual((await self.cast(self.build()))["phase"], "playing")
        self.assertEqual(self.app.takeovers, ["1"])

    async def waiting(self, manager):
        """A cast that waits for a browser, which leaves the app open for now."""
        self.relay.waiting, self.relay.ready_after = True, 10**9
        manager.start("den", URL)
        await self.until(lambda: manager.snapshot()["waitingFor"] and manager.snapshot()["phase"] == "waiting_for_stream")
        self.assertEqual((len(self.launches), self.app.takeovers), (1, []))

    def browser_arrives(self):
        self.relay.waiting, self.relay.ready_after = False, 0

    async def test_after_a_wait_the_app_plays_if_it_is_still_open(self):
        manager = self.build()
        await self.waiting(manager)
        self.browser_arrives()
        self.assertEqual((await settle(manager))["phase"], "playing")
        self.assertEqual(self.app.takeovers, ["0"])

    async def test_after_a_wait_a_closed_app_is_not_opened(self):
        manager = self.build()
        await self.waiting(manager)
        self.app.close()
        self.browser_arrives()
        self.assertEqual((await settle(manager))["error"], {"code": "browser_ready",
                         "message": "The browser for this page is ready now. Cast again to start on Den."})
        self.assertEqual((len(self.launches), self.app.takeovers), (1, []))

    async def test_after_a_wait_another_beamos_keeps_the_screen(self):
        manager = self.build()
        await self.waiting(manager)
        self.app.playing = (b"someone else", "x")
        self.browser_arrives()
        self.assertEqual((await settle(manager))["error"]["code"], "tv_busy")
        self.assertEqual(self.app.playing[0], b"someone else")

    async def test_an_app_that_does_not_open(self):
        self.installed = False
        snap = await self.cast(self.build())
        self.assertEqual(snap["error"], {"code": "tv_app_closed", "message": "Open Beamos on Den, then cast again."})
        self.assertIsNone(self.relay.stream_id)

    async def test_a_tv_that_is_off_is_unreachable(self):
        self.tv_on = False
        self.assertEqual((await self.cast(self.build()))["error"]["code"], "tv_unreachable")
        self.assertEqual(self.launches, [])

    async def test_a_pairing_removed_on_the_tv(self):
        self.app.open, self.app.keys = True, {}
        self.assertEqual((await self.cast(self.build()))["error"]["code"], "tv_needs_pairing")
        self.assertTrue(self.ctl.needs_pairing(self.tv))
        self.assertFalse(self.ctl.needs_pairing(dataclasses.replace(self.tv, credentials="new")))

    async def test_a_page_that_does_not_load_fails_the_cast(self):
        self.app.page_loads = False
        self.assertEqual((await self.cast(self.build()))["error"]["code"], "launch_failed")

    async def test_a_move_opens_the_app(self):
        manager = self.build()
        manager.start("hall", URL)
        await settle(manager)
        manager.move("den")
        await self.until(lambda: manager.snapshot()["phase"] == "playing")
        self.assertEqual((manager.snapshot()["tv"]["id"], len(self.launches), self.app.takeovers), ("den", 1, ["1"]))

    async def test_a_resume_opens_the_app_that_the_pause_closed(self):
        manager = self.build()
        await self.cast(manager, owner="project")
        await manager.pause(manager.cast_id, "project")
        await self.until(lambda: not self.app.open)
        manager.resume(manager.cast_id, "project")
        await self.until(lambda: manager.snapshot()["phase"] == "playing")
        self.assertEqual(len(self.launches), 2)

    # ---- only a person opens the app ----

    async def test_leaving_the_app_ends_the_cast_and_nothing_opens_it_again(self):
        manager = self.build()
        await self.cast(manager)
        self.app.close()
        await self.until(lambda: manager.snapshot()["phase"] == "ended")
        await asyncio.sleep(0.1)
        self.assertEqual((len(self.launches), self.app.open), (1, False))

    async def test_a_recovery_replays_without_taking_over(self):
        manager = self.build()
        await self.cast(manager)
        self.app.report("error")
        await self.until(lambda: len(self.app.takeovers) > 1)
        await self.until(lambda: manager.snapshot()["phase"] == "playing")
        self.assertEqual((len(self.launches), set(self.app.takeovers[1:])), (1, {"0"}))

    async def test_a_cast_that_failed_before_it_played_does_not_let_a_recovery_take_over(self):
        manager = self.build()
        self.app.page_loads = False
        self.relay.playlist_override, playlist = "not a playlist", self.relay.playlist_override
        self.assertEqual((await self.cast(manager))["phase"], "failed")
        self.assertEqual(self.app.takeovers, [])
        self.app.page_loads, self.relay.playlist_override = True, playlist
        self.assertEqual((await self.cast(manager))["phase"], "playing")
        self.app.report("error")
        await self.until(lambda: len(self.app.takeovers) > 1)
        self.assertEqual(set(self.app.takeovers[1:]), {"0"})

    async def test_a_recovery_never_opens_a_closed_app(self):
        manager = self.build()
        await self.cast(manager)
        await manager.close()
        self.app.close()
        check = await self.ctl.launch_if_idle(self.tv, self.relay.playlists[-1])
        self.assertIs(check.state, TvState.ASLEEP)
        self.assertEqual(len(self.launches), 1)

    async def test_a_restart_does_not_open_the_app(self):
        before = self.build()
        await self.cast(before)
        await before.close()
        self.app.close()
        again = self.build()
        again.restore("den", self.relay.stream_id)
        await self.until(lambda: again.snapshot()["phase"] in ("ended", "failed"))
        self.assertEqual(len(self.launches), 1)

    async def test_a_restart_picks_the_video_up_where_it_plays(self):
        before = self.build()
        await self.cast(before)
        await before.close()
        again = self.build()
        again.restore("den", self.relay.stream_id)
        await self.until(lambda: again.snapshot()["phase"] == "playing")
        self.assertEqual(self.app.takeovers, ["1"])

    async def test_another_beamos_that_takes_over_ends_the_cast(self):
        manager = self.build()
        await self.cast(manager)
        self.app.playing = (b"someone else", "x")
        await self.until(lambda: manager.snapshot()["phase"] == "ended")
        await asyncio.sleep(0.1)
        self.assertEqual(self.app.playing, (b"someone else", "x"))

    # ---- readings ----

    async def test_readings(self):
        await self.cast(self.build(monitor_interval=60))
        playlist = self.relay.playlists[-1]
        for state, reading in (("playing", "playing"), ("paused", "paused"), ("error", "error"), ("loading", "buffering"), ("left", "buffering")):
            self.app.report(state, 7.0)
            seen = await self.ctl.playback(self.tv, playlist)
            self.assertEqual((seen.state, seen.position), (reading, 7.0))
        self.relay.player["ageMs"] = 16_000
        self.assertEqual((await self.ctl.playback(self.tv, playlist)).state, "buffering")
        self.app.report("playing")
        self.relay.player["peer"] = "192.0.2.99"  # a browser on another device
        self.assertEqual((await self.ctl.playback(self.tv, playlist)).state, "buffering")
        self.tv_on = False  # no answer at all is not the viewer leaving
        with self.assertRaises(TvUnreachable):
            await self.ctl.playback(self.tv, playlist)

    async def test_another_tv_at_the_address_is_not_opened_or_used(self):
        self.app.open, self.app.tv = True, b"x" * 16
        with self.assertRaises(TvUnreachable):
            await self.ctl.check(self.tv)
        self.app.open = False
        with self.assertRaises(TvUnreachable) as caught:
            await self.ctl.wake(self.tv)
        self.assertNotIsInstance(caught.exception, TvAppClosed)
        self.assertEqual(self.app.accepted, [])

    async def test_bad_saved_keys_need_pairing(self):
        for tv in (NO_KEYS, dataclasses.replace(self.tv, credentials="zz"), dataclasses.replace(self.tv, credentials="00")):
            with self.assertRaises(TvNeedsPairing):
                await self.ctl.check(tv)

    async def test_orders_to_one_tv_go_one_at_a_time(self):
        self.app.open = True
        await asyncio.gather(*(self.ctl.check(self.tv) for _ in range(10)))
        self.assertEqual(self.app.accepted, ["/v1/state"] * 10)
