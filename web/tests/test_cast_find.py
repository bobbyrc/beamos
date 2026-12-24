import asyncio
import dataclasses
import time
from unittest import IsolatedAsyncioTestCase

import aiohttp
from aiohttp.test_utils import TestServer

from beamos_web.cast import ACTIVE, CastManager
from beamos_web.config import TvConfig
from beamos_web.relay import RelayClient
from beamos_web.tv import TvNeedsPairing, TvState, TvUnreachable
from tests.fakes import TOKEN, FakeTv, SyntheticRelay
from tests.test_cast import settle

URL = "https://example.com/show"
OWNER = "owner-1"
LIVING = TvConfig("living-room", "Living Room", "192.0.2.10", "id-lr", "cred", kind="appletv", airplay_credentials="ap")
DEN = TvConfig("den", "Den", "192.0.2.11", "id-den", "cred", kind="appletv", airplay_credentials="ap")
LIVING_MOVED = dataclasses.replace(LIVING, host="192.0.2.20")
DEN_MOVED = dataclasses.replace(DEN, host="192.0.2.21")
FIRETV = TvConfig("living-room", "Living Room", "192.0.2.10", "id-lr", "cred", kind="firetv")
ROKU = TvConfig("den", "Den", "192.0.2.11", "", "", kind="roku", airplay_credentials="ap")
ROKU_MOVED = dataclasses.replace(ROKU, host="192.0.2.21")
NEVER = 10**9


class ScriptedTv(FakeTv):
    """A FakeTv whose check raises the errors scripted for a TV id, first. Records (tv id, host) of each call."""

    def __init__(self, states, errors=None, **kwargs):
        super().__init__(states, **kwargs)
        self.errors = {key: list(value) for key, value in (errors or {}).items()}
        self.hosts: list[tuple[str, str]] = []

    async def check(self, tv):
        self.hosts.append((tv.id, tv.host))
        if self.errors.get(tv.id):
            raise self.errors[tv.id].pop(0)
        return await super().check(tv)

    async def launch_if_idle(self, tv, playlist):
        self.hosts.append((tv.id, tv.host))
        return await super().launch_if_idle(tv, playlist)


class FakeFinder:
    """Stands in for the address finder. confirms: answers in turn, the last repeats."""

    def __init__(self, found=None, confirms=(True,), locate_raises=False, locate_delay=0.0):
        self.found = found
        self.confirms = list(confirms)
        self.locate_raises = locate_raises
        self.locate_delay = locate_delay
        self.locates: list[str] = []
        self.learned: list[str] = []
        self.locate_cancelled = False

    async def confirm(self, tv):
        return self.confirms.pop(0) if len(self.confirms) > 1 else self.confirms[0]

    def learn(self, tv):
        self.learned.append(tv.id)

    async def locate(self, tv):
        self.locates.append(tv.id)
        try:
            await asyncio.sleep(self.locate_delay)
        except asyncio.CancelledError:
            self.locate_cancelled = True
            raise
        if self.locate_raises:
            raise RuntimeError("search broke")
        return self.found


class FindTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.http = aiohttp.ClientSession()
        self.addAsyncCleanup(self.http.close)
        self.relay = SyntheticRelay()
        server = TestServer(self.relay.app())
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.client = RelayClient(str(server.make_url("/")).rstrip("/"), TOKEN, self.http, timeout=2.0)

    def manager(self, tv, finder=None, tvs=(LIVING, DEN), **overrides):
        options = {"ready_timeout": 0.3, "poll_interval": 0.01, "tv_timeout": 1.0, "finder": finder}
        options.update(overrides)
        manager = CastManager(self.client, tv, tvs, **options)
        self.addAsyncCleanup(manager.close)
        return manager

    async def cast(self, manager, tv_id="living-room"):
        manager.start(tv_id, URL)
        return await settle(manager)

    async def wait_for_locate(self, finder):
        while not finder.locates:
            await asyncio.sleep(0.01)

    def assert_failed(self, snap, code, message):
        self.assertEqual(snap["phase"], "failed")
        self.assertEqual(snap["error"], {"code": code, "message": message})

    async def test_unreachable_then_found_plays_at_the_new_address(self):
        tv = ScriptedTv([TvState.IDLE], errors={"living-room": [TvUnreachable("gone")]})
        finder = FakeFinder(found=LIVING_MOVED)
        snap = await self.cast(self.manager(tv, finder))
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(finder.locates, ["living-room"])
        self.assertEqual(self.relay.received_urls, [URL])
        self.assertEqual(tv.hosts[-1], ("living-room", "192.0.2.20"))
        self.assertEqual(tv.launched, [("living-room", self.relay.playlists[-1])])

    async def test_unreachable_and_not_found_keeps_today_message(self):
        tv = ScriptedTv([TvState.IDLE], errors={"living-room": [TvUnreachable("gone")]})
        finder = FakeFinder(found=None)
        snap = await self.cast(self.manager(tv, finder))
        self.assert_failed(snap, "tv_unreachable", "Can't reach Living Room. Check that it is on and connected.")
        self.assertEqual(finder.locates, ["living-room"])
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])  # its own stream had started beside the check
        self.assertEqual(tv.launched, [])

    async def test_found_but_second_check_fails_is_final(self):
        tv = ScriptedTv([TvState.IDLE], errors={"living-room": [TvUnreachable("a"), TvUnreachable("b")]})
        finder = FakeFinder(found=LIVING_MOVED)
        snap = await self.cast(self.manager(tv, finder))
        self.assert_failed(snap, "tv_unreachable", "Can't reach Living Room. Check that it is on and connected.")
        self.assertEqual(finder.locates, ["living-room"])
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])  # its own stream had started beside the check
        self.assertEqual(tv.launched, [])

    async def test_wrong_device_busy_is_never_reported(self):
        # The old address answers BUSY, but another device answers there, so that reading is never used.
        tv = ScriptedTv([TvState.BUSY, TvState.IDLE])
        finder = FakeFinder(found=LIVING_MOVED, confirms=[False, True])
        snap = await self.cast(self.manager(tv, finder))
        self.assertEqual(snap["phase"], "playing")
        self.assertIsNone(snap["error"])
        self.assertEqual(finder.locates, ["living-room"])
        self.assertEqual(tv.launched, [("living-room", self.relay.playlists[-1])])

    async def test_another_device_and_no_new_address_is_unreachable(self):
        tv = ScriptedTv([TvState.BUSY])
        finder = FakeFinder(found=None, confirms=[False])
        snap = await self.cast(self.manager(tv, finder))
        self.assert_failed(snap, "tv_unreachable", "Can't reach Living Room. Check that it is on and connected.")
        self.assertEqual(tv.launched, [])
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])  # its own stream had started beside the check

    async def test_confirm_false_before_launch_launches_nothing(self):
        tv = ScriptedTv([TvState.IDLE])
        finder = FakeFinder(confirms=[True, False])
        snap = await self.cast(self.manager(tv, finder))
        self.assert_failed(snap, "tv_unreachable", "Can't reach Living Room. Check that it is on and connected.")
        self.assertEqual(tv.launched, [])
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(finder.locates, [])

    async def test_heal_never_launches_or_replays_when_not_confirmed(self):
        tv = ScriptedTv([TvState.IDLE])
        finder = FakeFinder()
        m = self.manager(tv, finder)
        self.assertEqual((await self.cast(m))["phase"], "playing")
        tv.playback_unreachable = True  # no reading, so the heal goes straight to its reconnect and replay steps
        st = m._state
        finder.confirms = [False]
        launches = tv.launch_calls
        self.assertEqual(await m._heal_round(st, LIVING, "reconnect", None, 0), "reconnect")
        self.assertEqual(await m._heal_round(st, LIVING, "replay", None, 0), "reconnect")
        self.assertEqual((tv.launch_calls, tv.replays), (launches, []))
        finder.confirms = [True]  # control: a confirmed TV is relaunched
        self.assertIsNone(await m._heal_round(st, LIVING, "reconnect", None, 0))
        self.assertEqual(tv.launch_calls, launches + 1)

    async def test_heal_reconnect_not_confirmed_ends_nothing_and_launches_nothing(self):
        tv = ScriptedTv([TvState.IDLE])
        finder = FakeFinder()
        m = self.manager(tv, finder)
        self.assertEqual((await self.cast(m))["phase"], "playing")
        tv.playback_unreachable = True
        st = m._state
        finder.confirms = [False]  # another TV now answers at this address
        ended, launches = list(tv.ended), tv.launch_calls
        self.assertEqual(await m._heal_round(st, LIVING, "reconnect", None, 0), "reconnect")
        self.assertEqual((tv.ended, tv.launch_calls), (ended, launches))

    async def test_fire_tv_needing_pairing_is_searched(self):
        tv = ScriptedTv([TvState.IDLE], errors={"living-room": [TvNeedsPairing("key")]})
        finder = FakeFinder(found=None)
        snap = await self.cast(self.manager(tv, finder, tvs=(FIRETV, DEN)))
        self.assert_failed(snap, "tv_needs_pairing",
                           "Living Room needs to be paired again before it can play. Open Settings and choose Pair again.")
        self.assertEqual(finder.locates, ["living-room"])

    async def test_roku_at_an_address_another_roku_holds_is_found_and_plays_at_the_new_one(self):
        tv = ScriptedTv([TvState.IDLE])
        finder = FakeFinder(found=ROKU_MOVED, confirms=[False, True])  # the old address is another Roku
        snap = await self.cast(self.manager(tv, finder, tvs=(LIVING, ROKU)), "den")
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(finder.locates, ["den"])
        self.assertEqual(tv.launched, [("den", self.relay.playlists[-1])])
        self.assertEqual(tv.hosts[-1], ("den", "192.0.2.21"))
        self.assertEqual([h for tv_id, h in tv.hosts], ["192.0.2.11", "192.0.2.21", "192.0.2.21"])  # check, check, launch

    async def test_apple_tv_needing_pairing_is_not_searched(self):
        tv = ScriptedTv([TvState.IDLE], errors={"living-room": [TvNeedsPairing("key")]})
        finder = FakeFinder(found=LIVING_MOVED)
        snap = await self.cast(self.manager(tv, finder))
        self.assertEqual(snap["error"]["code"], "tv_needs_pairing")
        self.assertEqual(finder.locates, [])

    async def test_move_finds_the_new_address(self):
        tv = ScriptedTv([TvState.IDLE], errors={"den": [TvUnreachable("gone")]})
        finder = FakeFinder(found=DEN_MOVED)
        m = self.manager(tv, finder)
        await self.cast(m)
        m.move("den")
        snap = await settle(m)
        self.assertEqual((snap["phase"], snap["tv"]["id"], snap["moveError"]), ("playing", "den", None))
        self.assertEqual(finder.locates, ["den"])
        self.assertEqual(tv.homed, ["living-room"])
        self.assertEqual(tv.launched[-1], ("den", self.relay.playlists[-1]))
        self.assertEqual(self.relay.received_urls, [URL])

    async def test_move_not_found_stays_on_the_old_tv(self):
        tv = ScriptedTv([TvState.IDLE], errors={"den": [TvUnreachable("gone")]})
        finder = FakeFinder(found=None)
        m = self.manager(tv, finder)
        await self.cast(m)
        m.move("den")
        snap = await settle(m)
        self.assertEqual((snap["phase"], snap["tv"]["id"]), ("playing", "living-room"))
        self.assertEqual(snap["moveError"],
                         {"code": "tv_unreachable", "message": "Can't reach Den. Check that it is on and connected."})
        self.assertEqual(tv.homed, [])
        self.assertEqual([tv_id for tv_id, _ in tv.launched], ["living-room"])
        self.assertEqual(self.relay.stop_requests, [])

    async def test_stop_during_move_search_is_cancelled(self):
        tv = ScriptedTv([TvState.IDLE], errors={"den": [TvUnreachable("gone")]})
        finder = FakeFinder(found=DEN_MOVED, locate_delay=NEVER)
        m = self.manager(tv, finder)
        await self.cast(m)
        m.move("den")
        await self.wait_for_locate(finder)
        await m.cancel()
        snap = m.snapshot()
        self.assertEqual((snap["phase"], snap["finding"]), ("cancelled", None))
        self.assertTrue(finder.locate_cancelled)

    async def test_stop_during_search_is_cancelled_and_sends_nothing(self):
        tv = ScriptedTv([TvState.IDLE], errors={"living-room": [TvUnreachable("gone")]})
        finder = FakeFinder(found=LIVING_MOVED, locate_delay=NEVER)
        m = self.manager(tv, finder)
        m.start("living-room", URL)
        await self.wait_for_locate(finder)
        self.assertEqual(m.snapshot()["finding"], "Living Room")
        await m.cancel()
        snap = m.snapshot()
        self.assertEqual((snap["phase"], snap["finding"]), ("cancelled", None))
        self.assertTrue(finder.locate_cancelled)
        self.assertEqual(tv.launched, [])

    async def test_learn_only_after_a_good_check(self):
        finder = FakeFinder()
        await self.cast(self.manager(ScriptedTv([TvState.IDLE]), finder))
        self.assertEqual(finder.learned, ["living-room"])
        finder = FakeFinder(found=None)
        tv = ScriptedTv([TvState.IDLE], errors={"living-room": [TvUnreachable("gone")]})
        await self.cast(self.manager(tv, finder))
        self.assertEqual(finder.learned, [])

    async def test_locate_raising_is_today_s_failure(self):
        tv = ScriptedTv([TvState.IDLE], errors={"living-room": [TvUnreachable("gone")]})
        finder = FakeFinder(locate_raises=True)
        m = self.manager(tv, finder)
        with self.assertLogs("beamos_web", level="INFO") as logs:
            snap = await self.cast(m)
        self.assert_failed(snap, "tv_unreachable", "Can't reach Living Room. Check that it is on and connected.")
        self.assertTrue(any("find=failed" in line for line in logs.output))

    async def test_snapshot_shows_the_search_and_the_found_name_for_a_minute(self):
        now = [1000.0]
        tv = ScriptedTv([TvState.IDLE], errors={"living-room": [TvUnreachable("gone")]})
        finder = FakeFinder(found=LIVING_MOVED, locate_delay=0.05)
        m = self.manager(tv, finder, clock=lambda: now[0])
        m.start("living-room", URL)
        while m.snapshot()["finding"] is None:
            await asyncio.sleep(0.01)
        self.assertEqual(m.snapshot()["finding"], "Living Room")
        snap = await settle(m)
        self.assertIsNone(snap["finding"])
        self.assertEqual(snap["found"], "Living Room")
        now[0] += 59
        self.assertEqual(m.snapshot()["found"], "Living Room")
        now[0] += 2  # 60 s after the search
        self.assertIsNone(m.snapshot()["found"])

    async def test_without_finder_nothing_is_searched(self):
        tv = ScriptedTv([TvState.IDLE], errors={"living-room": [TvUnreachable("gone")]})
        m = self.manager(tv, None)
        snap = await self.cast(m)
        self.assert_failed(snap, "tv_unreachable", "Can't reach Living Room. Check that it is on and connected.")
        self.assertEqual(m.snapshot()["finding"], None)
        self.assertEqual(m.snapshot()["found"], None)

    async def test_resume_of_a_paused_cast_finds_the_tv(self):
        tv = ScriptedTv([TvState.IDLE])
        finder = FakeFinder(found=LIVING_MOVED)
        m = self.manager(tv, finder)
        m.start("living-room", URL, owner=OWNER)
        cid = m.cast_id
        await settle(m)
        await m.pause(cid, OWNER)
        tv.errors["living-room"] = [TvUnreachable("gone")]
        m.resume(cid, OWNER)
        snap = await settle(m)
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(finder.locates, ["living-room"])
        self.assertEqual(len(self.relay.received_urls), 2)
        self.assertEqual(tv.launched[-1], ("living-room", self.relay.playlists[-1]))
