"""Whole casts to a Roku: the real CastManager, RoutingController and RokuController against the loopback fake Roku
(tests/fake_roku.py) and the synthetic relay (tests/fakes.py). Pairing and Stop go through the real web app."""

import asyncio
import contextlib
import dataclasses
import json
import logging
import tempfile
import time
import unittest
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from beamos_web.devices import airplay
from beamos_web.app import CAST, create_app
from beamos_web.cast import MESSAGES, CastManager
from beamos_web.config import TvConfig
from beamos_web.relay import RelayClient
from beamos_web.devices.roku import RokuController
from beamos_web.devices import RoutingController
from beamos_web.tv import TvState
from tests import test_app as ta
from tests.fake_roku import AIRPLAY_APP, HOME_SCREEN, FakeRoku
from tests.fakes import TOKEN, FakePairing, FakeTv, SyntheticRelay
from tests.test_browser_settings import make_config, write_tvs
from tests.test_cast import settle
from tests.test_cast_find import FakeFinder

HOST = "192.0.2.50"
NEW_HOST = "192.0.2.60"
URL = "https://example.com/show"
BUSY_APP = '<app id="12" type="appl" version="1.0.0">Netflix</app>'
HDMI_APP = '<app id="tvinput.hdmi1" type="tvin" version="1.0.0" ui-location="tvinput.hdmi1">Receiver</app>'
TIMINGS = {"ready_timeout": 0.5, "poll_interval": 0.01, "tv_timeout": 2.0, "monitor_interval": 0.01,
           "stall_after": 0.3, "recover_first": 0.01, "recover_max_delay": 0.02, "recover_timeout": 1.5,
           "confirm_after": 0.05, "settle_after": 0.05}
HEALTH = {k: v for k, v in TIMINGS.items() if k not in ("ready_timeout", "poll_interval")}


def message(code: str, name: str = "Den") -> str:
    return MESSAGES[code].replace("<TV>", name)


@contextlib.contextmanager
def captured():
    """Every record the beamos_web logger emits while the block runs, as text."""
    records: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: records.append(record.getMessage())
    logger = logging.getLogger("beamos_web")
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


class RokuCastTests(IsolatedAsyncioTestCase):
    login = ta.AppTests.login
    auth = staticmethod(ta.AppTests.auth)

    async def asyncSetUp(self):
        self.http = aiohttp.ClientSession()
        self.addAsyncCleanup(self.http.close)
        self.fake = FakeRoku()
        await self.fake.start()
        self.addAsyncCleanup(self.fake.stop)
        self.other: FakeRoku | None = None  # a second Roku, for a TV address held by another device
        self.address_book = {HOST: self.fake.port}  # host -> loopback port; a missing host is unreachable
        self.relay = SyntheticRelay()
        server = TestServer(self.relay.app())
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.relay_url = str(server.make_url("")).rstrip("/")
        self.client = RelayClient(self.relay_url, TOKEN, self.http, timeout=2.0)

        async def fetch_info(host, port=airplay.PORT, timeout=5.0):
            return dict(self.fake.info) if host in self.address_book else None

        self.scan = AsyncMock()
        for target, new in (("beamos_web.devices.airplay.fetch_info", fetch_info),
                            ("pyatv.connect", self.fake.connect), ("pyatv.scan", self.scan)):
            patcher = patch(target, new)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.den = TvConfig(id="den", name="Den", host=HOST, identifier="", credentials="", kind="roku",
                            airplay_credentials=self.fake.credentials)
        self.living = TvConfig(id="living-room", name="Living Room", host="192.0.2.10", identifier="id-lr",
                               credentials="cred", kind="appletv", airplay_credentials="ap")
        self.roku = self.make_roku()
        self.addAsyncCleanup(self.roku.close)

    def dial(self, host, port):
        target = self.address_book.get(host)
        return None if target is None else ("127.0.0.1", target)

    def make_roku(self) -> RokuController:
        return RokuController(dial=self.dial, play_wait=2, wake_wait=1, airplay_wake_wait=0.5,
                              settle_for=0.2, settle_max=1.0, startup_window=10.0, home_wait=0.5)

    def build(self, roku=None, apple=None, tvs=None, finder=None, persist=None, **overrides):
        self.apple = apple or FakeTv([TvState.IDLE])
        routing = RoutingController(appletv=self.apple, chromecast=FakeTv([TvState.IDLE]), roku=roku or self.roku)
        self.addAsyncCleanup(routing.close)
        options = dict(TIMINGS, finder=finder, persist=persist)
        options.update(overrides)
        self.manager = CastManager(self.client, routing, tvs or (self.den, self.living), **options)
        self.addAsyncCleanup(self.manager.close)
        return self.manager

    async def cast(self, manager, tv_id="den"):
        manager.start(tv_id, URL)
        return await settle(manager)

    async def until(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                self.fail("condition never held")
            await asyncio.sleep(0.01)

    def freeze_relay(self):
        # The test relay has no freeze switch: "starting" with ready_after out of reach reads as not ready.
        self.relay.ready_after = 10**9
        self.relay._state = "starting"

    def thaw_relay(self):
        self.relay.ready_after = 0

    def tmp(self) -> str:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return directory.name

    async def start_app(self, directory):
        routing = RoutingController(appletv=FakeTv([TvState.IDLE]), chromecast=FakeTv([TvState.IDLE]), roku=self.roku)
        self.addAsyncCleanup(routing.close)
        app = create_app(make_config(self.relay_url, directory), routing, relay_session=self.http,
                         ready_timeout=0.5, poll_interval=0.01, health=HEALTH)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client


class CastFromHomeTests(RokuCastTests):
    async def test_cast_from_home_plays_once(self):
        snap = await self.cast(self.build())
        self.assertEqual(snap["phase"], "playing")
        self.assertIsNone(snap["error"])
        self.assertEqual(self.relay.received_urls, [URL])
        self.assertEqual(self.fake.plays, [self.relay.playlists[-1]])
        self.assertEqual(self.fake.keys, [])
        self.assertEqual(self.fake.sessions_open, 1)

    async def test_another_app_in_front_is_busy_and_nothing_is_sent(self):
        self.fake.app = BUSY_APP
        snap = await self.cast(self.build())
        self.assertEqual(snap["phase"], "failed")
        self.assertEqual(snap["error"], {"code": "tv_busy", "message": message("tv_busy")})
        self.assertEqual(self.fake.plays, [])
        self.assertEqual(self.fake.keys, [])
        self.assertEqual(self.fake.sessions_open, 0)
        self.assertEqual(self.relay.received_urls, [])
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(self.relay.stop_requests, [])

    async def test_hdmi_input_plays(self):
        self.fake.app = HDMI_APP
        snap = await self.cast(self.build())
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(self.fake.plays, [self.relay.playlists[-1]])


class SleepingTests(RokuCastTests):
    async def test_asleep_with_network_access_is_woken_by_poweron_and_plays_once(self):
        self.fake.power = "Ready"
        self.fake.network_access = True
        snap = await self.cast(self.build())
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(self.fake.keys, ["PowerOn"])
        self.assertEqual(self.fake.power, "PowerOn")
        self.assertEqual(self.fake.plays, [self.relay.playlists[-1]])

    async def test_asleep_refused_poweron_plays_to_wake_then_plays_again_after_settling(self):
        self.fake.power = "Ready"
        snap = await self.cast(self.build())
        self.assertEqual(snap["phase"], "playing")
        self.assertIsNone(snap["error"])
        self.assertEqual(self.fake.keys, ["PowerOn"])
        self.assertEqual(self.fake.plays, [self.relay.playlists[-1]] * 2)
        self.assertGreaterEqual(self.fake.plays_at[1] - self.fake.plays_at[0], 0.2)  # settle_for
        self.assertEqual(self.fake.sessions_open, 1)

    async def test_asleep_refused_and_airplay_does_not_wake_it_fails_and_stops_the_stream(self):
        self.fake.power = "Ready"
        self.fake.airplay_wakes = False
        snap = await self.cast(self.build())
        self.assertEqual(snap["phase"], "failed")
        self.assertEqual(snap["error"], {"code": "tv_wake_refused", "message": message("tv_wake_refused")})
        self.assertEqual(self.fake.sessions_open, 0)
        self.assertEqual(self.fake.power, "Ready")
        self.assertEqual(self.fake.plays, [self.relay.playlists[-1]])  # the one wake play, nothing after it
        self.assertEqual(self.fake.keys, ["PowerOn"])
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])

    async def test_start_up_that_ends_the_second_play_relaunches_and_plays(self):
        self.fake.power = "Ready"
        self.fake.startup_kills_again = True
        snap = await self.cast(self.build())
        await self.until(lambda: len(self.fake.plays) == 3 and self.fake.sessions_open == 1)
        self.assertEqual(snap["phase"], "playing")
        final = await settle(self.manager)
        self.assertEqual(final["phase"], "playing")
        self.assertIsNone(final["error"])
        self.assertEqual(self.fake.plays, [self.relay.playlists[-1]] * 3)
        self.assertEqual(self.relay.stop_requests, [])


class HealingTests(RokuCastTests):
    async def test_relay_frozen_then_ready_replays_on_the_same_session(self):
        m = self.build(recover_timeout=5.0)
        await self.cast(m)
        self.freeze_relay()
        with captured() as records:
            self.fake.freeze_drop()
            await self.until(lambda: m.snapshot()["phase"] == "reconnecting")
        self.assertTrue(any("reason=dropped" in r for r in records), records)  # the TV threw our video away
        await asyncio.sleep(0.3)  # the relay is frozen: nothing may be replayed meanwhile
        inserts = [c for c in self.fake.commands if c["type"] == "insertPlayQueueItem"]
        self.assertEqual(len(inserts), 1)
        self.assertEqual(self.fake.sessions_open, 1)
        self.thaw_relay()
        await self.until(lambda: m.snapshot()["phase"] == "playing")
        inserts = [c for c in self.fake.commands if c["type"] == "insertPlayQueueItem"]
        self.assertEqual(len(inserts), 2)
        self.assertEqual(self.fake.sessions_open, 1)
        self.assertEqual(len(self.fake.plays), 1)
        self.assertEqual(self.relay.stop_requests, [])

    async def test_stream_failed_during_a_recovery_ends_the_session_and_names_the_tv(self):
        m = self.build()
        await self.cast(m)
        stream = self.relay.stream_id
        self.freeze_relay()
        self.fake.freeze_drop()
        await self.until(lambda: m.snapshot()["phase"] == "reconnecting")
        with patch.object(self.roku, "end", wraps=self.roku.end) as end:
            self.relay.fail_with = "startup_timeout"
            await self.until(lambda: m.snapshot()["phase"] == "failed")
            await self.until(lambda: m.snapshot()["leftOpen"] == "Den")
            await settle(m)
        self.assertEqual(m.snapshot()["error"]["code"], "stream_failed")
        end.assert_awaited_once()
        self.assertEqual(self.fake.sessions_open, 0)
        self.assertEqual(self.fake.keys, ["Home"])  # sent, refused with 403
        self.assertEqual(self.fake.app, AIRPLAY_APP)
        self.assertEqual(self.relay.stop_requests, [stream])

    async def test_connection_lost_with_an_error_reconnects_on_a_new_session(self):
        m = self.build()
        await self.cast(m)
        first = self.fake._current
        self.fake.close_session(ConnectionResetError())
        await self.until(lambda: len(self.fake.plays) == 2 and m.snapshot()["phase"] == "playing")
        self.assertIsNot(self.fake._current, first)
        self.assertEqual(self.fake.sessions_open, 1)
        self.assertEqual(self.relay.stop_requests, [])

    async def test_viewer_back_ends_the_cast_without_relaunch_or_key(self):
        m = self.build()
        await self.cast(m)
        stream = self.relay.stream_id
        self.fake.emit("playbackState", "stopped")
        self.fake.close_session()
        await self.until(lambda: m.snapshot()["phase"] == "ended" and self.relay.stop_requests == [stream])
        self.assertEqual(len(self.fake.plays), 1)
        self.assertEqual(self.fake.keys, [])
        self.assertEqual(self.fake.sessions_open, 0)
        self.assertIsNone(self.relay.stream_id)


class StopFromPageTests(RokuCastTests):
    async def stop_from_page(self, network_access):
        self.fake.network_access = network_access
        directory = self.tmp()
        write_tvs(directory, (*ta.TVS, self.den))
        client = await self.start_app(directory)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/cast", json={"tv": "den", "url": URL}, headers=headers)
        self.assertEqual(resp.status, 202)
        cast = client.app[CAST]
        await self.until(lambda: cast.snapshot()["phase"] == "playing")
        stream = self.relay.stream_id
        resp = await client.post("/api/stop", json={"streamId": stream}, headers=headers)
        self.assertEqual(resp.status, 200)
        await self.until(lambda: self.fake.sessions_open == 0 and self.relay.stream_id is None
                         and self.fake.keys == ["Home"])  # Home is sent just after the session closes
        self.assertEqual(self.relay.stop_requests, [stream])
        self.client, self.headers = client, headers
        return cast

    async def test_stop_with_network_access_sends_home_and_leaves_the_tv_on_home(self):
        cast = await self.stop_from_page(network_access=True)
        self.assertEqual(self.fake.keys, ["Home"])
        self.assertEqual(self.fake.app, HOME_SCREEN)
        self.assertEqual(len(self.relay.stop_requests), 1)
        self.assertIsNone(cast.snapshot().get("leftOpen"))

    async def test_stop_refused_home_is_not_an_error_and_names_the_tv_as_left_open(self):
        cast = await self.stop_from_page(network_access=False)
        self.assertEqual(self.fake.keys, ["Home"])  # sent, refused with 403
        self.assertEqual(self.fake.app, AIRPLAY_APP)
        self.assertIsNone(cast.snapshot()["error"])
        await self.until(lambda: cast.snapshot()["leftOpen"] == "Den")
        resp = await self.client.get("/api/status", headers=self.headers)  # the page's poll: a second end, no session
        self.assertEqual(resp.status, 200)
        await asyncio.sleep(0.2)
        self.assertEqual(cast.snapshot()["leftOpen"], "Den")


    async def test_connection_lost_then_failed_relaunch_then_stop_still_names_the_tv(self):
        m = self.build()
        await self.cast(m)
        self.fake.airplay_starts = False  # the relaunch after the lost connection never gets its play started
        self.fake.close_session(ConnectionResetError())
        await self.until(lambda: m.snapshot()["phase"] == "reconnecting")
        m.release_tv(self.relay.stream_id)  # the browser's Stop route
        await self.until(lambda: m.snapshot()["leftOpen"] == "Den")

class MoveTests(RokuCastTests):
    async def test_move_from_apple_tv_to_roku_plays_there_and_leaves_the_apple_tv(self):
        apple = FakeTv([TvState.IDLE])
        m = self.build(apple=apple)
        snap = await self.cast(m, "living-room")
        self.assertEqual(snap["phase"], "playing")
        m.move("den")
        await self.until(lambda: m.snapshot()["phase"] == "playing" and m.snapshot()["tv"]["id"] == "den")
        await self.until(lambda: apple.homed == ["living-room"])
        self.assertEqual(self.fake.plays, [self.relay.playlists[-1]])
        self.assertEqual(len(apple.launched), 1)
        self.assertEqual(m.snapshot()["moveError"], None)

    async def test_move_from_roku_to_apple_tv_plays_there_and_leaves_the_roku_on_home(self):
        self.fake.network_access = True
        apple = FakeTv([TvState.IDLE])
        m = self.build(apple=apple)
        await self.cast(m, "den")
        m.move("living-room")
        await self.until(lambda: m.snapshot()["phase"] == "playing" and m.snapshot()["tv"]["id"] == "living-room")
        await self.until(lambda: self.fake.sessions_open == 0 and self.fake.keys == ["Home"])
        self.assertEqual(apple.launched, [("living-room", self.relay.playlists[-1])])
        self.assertEqual(self.relay.stop_requests, [])
        await self.until(lambda: self.fake.app == HOME_SCREEN)


class RestartTests(RokuCastTests):
    async def test_web_restart_mid_cast_reconnects_the_roku_and_plays(self):
        saved: list = []
        m1 = self.build(persist=saved.append)
        await self.cast(m1)
        self.assertEqual(saved[-1], ("den", self.relay.stream_id))
        await m1.close()
        await self.roku.close()  # the old process went away with its player session
        roku2 = self.make_roku()
        self.addAsyncCleanup(roku2.close)
        m2 = CastManager(self.client, RoutingController(appletv=FakeTv([TvState.IDLE]), chromecast=FakeTv([TvState.IDLE]), roku=roku2),
                         (self.den, self.living), persist=saved.append, **TIMINGS)
        self.addAsyncCleanup(m2.close)
        m2.restore(*saved[-1])
        final = await settle(m2)
        self.assertEqual(final["phase"], "playing")
        self.assertIsNone(final["error"])
        self.assertEqual(self.fake.plays, [self.relay.playlists[-1]] * 2)
        self.assertEqual(self.fake.sessions_open, 1)
        self.assertEqual(self.relay.stop_requests, [])


class ChangedAddressTests(RokuCastTests):
    async def run_moved(self, held: bool):
        den_moved = dataclasses.replace(self.den, host=NEW_HOST)
        self.address_book[NEW_HOST] = self.fake.port
        if held:
            self.other = FakeRoku()
            await self.other.start()
            self.addAsyncCleanup(self.other.stop)
            self.address_book[HOST] = self.other.port
            finder = FakeFinder(found=den_moved, confirms=(False, True))  # the old address answers as another device
        else:
            self.address_book.pop(HOST)  # nothing answers at the old address
            finder = FakeFinder(found=den_moved)
        snap = await self.cast(self.build(finder=finder))
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(finder.locates, ["den"])
        self.assertEqual(finder.learned, ["den"])
        self.assertEqual(self.relay.received_urls, [URL])
        self.assertEqual(self.fake.plays, [self.relay.playlists[-1]])
        return finder

    async def test_dead_old_address_plays_at_the_new_one(self):
        await self.run_moved(held=False)

    async def test_old_address_held_by_another_roku_gets_nothing_but_reads(self):
        await self.run_moved(held=True)
        self.assertEqual(self.other.plays, [])
        self.assertEqual(self.other.sessions_open, 0)
        self.assertEqual(self.other.keys, [])
        self.assertFalse([r for r in self.other.requests if r.startswith("POST")])


class PairingTests(RokuCastTests):
    async def test_adding_a_roku_takes_one_pin_and_saves_only_airplay_credentials(self):
        directory = self.tmp()
        pairing = FakePairing("roku-den", pin="5678", protocol="airplay")
        with captured() as records, patch("beamos_web.devices.pairing.begin", AsyncMock(return_value=pairing)) as begin:
            client = await self.start_app(directory)
            cookie, csrf = await self.login(client)
            headers = self.auth(cookie, csrf)
            resp = await client.post("/api/pairing", json={"kind": "roku", "name": "Den", "host": HOST},
                                     headers=headers)
            self.assertEqual(resp.status, 201)
            pid = (await resp.json())["pairing"]["id"]
            resp = await client.post(f"/api/pairing/{pid}/pin", json={"pin": "5678"}, headers=headers)
            body = await resp.text()
        self.assertEqual(resp.status, 200)
        begin.assert_awaited_once_with(HOST, "airplay")
        self.assertTrue(pairing.finished)
        self.assertNotIn("pairing", json.loads(body))
        self.assertEqual(json.loads(body)["tvs"][-1],
                         {"id": "den", "name": "Den", "host": HOST, "kind": "roku", "needsPairing": False})
        self.assertNotIn(pairing.credentials, body)
        self.assertNotIn(pairing.credentials, "\n".join(records))
        saved = json.loads(Path(directory, "tvs.json").read_text(encoding="utf-8"))
        self.assertEqual(saved[-1], {"id": "den", "name": "Den", "host": HOST, "kind": "roku",
                                     "airplay_credentials": pairing.credentials})

    async def test_wrong_pin_saves_nothing_and_leaks_no_credentials(self):
        directory = self.tmp()
        pairing = FakePairing("roku-den", pin="5678", protocol="airplay")
        with captured() as records, patch("beamos_web.devices.pairing.begin", AsyncMock(return_value=pairing)):
            client = await self.start_app(directory)
            cookie, csrf = await self.login(client)
            headers = self.auth(cookie, csrf)
            before = Path(directory, "tvs.json").read_text(encoding="utf-8") if Path(directory, "tvs.json").exists() else None
            pid = (await (await client.post("/api/pairing", json={"kind": "roku", "name": "Den", "host": HOST},
                                            headers=headers)).json())["pairing"]["id"]
            resp = await client.post(f"/api/pairing/{pid}/pin", json={"pin": "1234"}, headers=headers)
            body = await resp.text()
        self.assertEqual((resp.status, json.loads(body)["error"]["code"]), (409, "pairing_failed"))
        self.assertNotIn(pairing.credentials, body)
        self.assertNotIn(pairing.credentials, "\n".join(records))
        after = Path(directory, "tvs.json").read_text(encoding="utf-8") if Path(directory, "tvs.json").exists() else None
        self.assertEqual(after, before)
        self.assertFalse(pairing.finished)


if __name__ == "__main__":
    unittest.main()
