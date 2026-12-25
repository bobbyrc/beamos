"""Offline tests for beamos_web.finder. Devices are FakeHome listeners on 127.0.0.1 reached through `dial`; anything unmapped is refused, so nothing reaches a real network."""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import unittest

from beamos_web.auth import hash_password
from beamos_web.config import TvConfig
from beamos_web.discovery import Prober
from beamos_web.finder import Finder, NoNetworks
from beamos_web.state import SavedState
from tests.fake_devices import FakeHome

HASH = hash_password("correct horse battery")
logging.getLogger("asyncio").setLevel(logging.CRITICAL)


def cc(tv_id: str, name: str, host: str) -> TvConfig:
    return TvConfig(tv_id, name, host, "", "", kind="chromecast")


DEN = cc("den", "Den", "192.168.1.20")
HALL = cc("hall", "Hall", "192.168.1.21")


async def wait_until(pred, timeout: float = 2.0) -> None:
    for _ in range(int(timeout / 0.01)):
        if pred():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.home = FakeHome()
        await self.home.start()
        self.addAsyncCleanup(self.home.stop)
        self.prober = Prober(dial=self.home.dial, serial=self.home.serial, connect_timeout=0.5, read_timeout=3.0)
        self.addAsyncCleanup(self.prober.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.now = 1000.0
        self.busy: set[str] = set()
        self.saved_calls = 0
        self.pushes = 0
        self.state: SavedState | None = None

    def setup_state(self, tvs=(DEN,), networks=(), ids=None):
        self.state = SavedState(self.dir, HASH, tuple(tvs))
        if networks:
            self.state.save_networks(networks)
        for tv_id, device_id in (ids or {}).items():
            tv = next(t for t in self.state.tvs if t.id == tv_id)
            self.state.set_device_id(tv_id, tv.host, device_id)
        return self.state

    def finder(self, **kw) -> Finder:
        async def push() -> None:
            self.pushes += 1

        def saved() -> None:
            self.saved_calls += 1

        finder = Finder(self.state, self.prober, in_use=self.busy.__contains__, saved=saved, push=push,
                        clock=lambda: self.now, **kw)
        self.addAsyncCleanup(finder.close)
        return finder

    def host_of(self, tv_id: str) -> str:
        return next(t.host for t in self.state.tvs if t.id == tv_id)

    async def wait_done(self, finder: Finder) -> None:
        await wait_until(lambda: finder.view()["state"] == "done")


class NetworkTests(Base):
    def test_networks_follow_saved_tvs_then_user_list(self):
        self.setup_state(
            tvs=(DEN, cc("sofa", "Sofa", "10.20.30.5"), cc("far", "Far", "192.0.2.9")),
            networks=["172.16.4.0/24", "192.168.1.0/24"])
        self.assertEqual(self.finder().networks(), ["192.168.1.0/24", "10.20.30.0/24", "172.16.4.0/24"])

    async def test_networks_cut_at_four(self):
        self.setup_state(tvs=tuple(cc(f"t{i}", f"T{i}", f"192.168.{i}.5") for i in range(1, 6)))
        self.assertEqual(len(self.finder().networks()), 4)

    async def test_public_address_gives_no_network(self):
        self.setup_state(tvs=(cc("far", "Far", "192.0.2.9"),))
        finder = self.finder()
        self.assertEqual(finder.networks(), [])
        with self.assertRaises(NoNetworks):
            finder.start()

    async def test_start_joins_a_running_search(self):
        await self.home.cast("192.168.1.50", udn="cast-x", delay=0.3)
        self.setup_state()
        finder = self.finder()
        finder.start()
        task = finder._task
        finder.start()
        self.assertIs(finder._task, task)
        await self.wait_done(finder)

    async def test_no_start_after_close(self):
        self.setup_state()
        finder = self.finder()
        await finder.close()
        finder.start()
        self.assertIsNone(finder._task)


class ViewTests(Base):
    async def test_view_shape_and_no_ids_or_raw_text(self):
        await self.home.apple("192.168.1.10", name="Living Room", device_id="AA:BB:CC:00:00:01")
        await self.home.cast("192.168.1.11", name="Bedroom", udn="cast-id-1")
        self.setup_state(ids={"den": "cast-den"})
        finder = self.finder()
        finder.start()
        await self.wait_done(finder)
        view = finder.view()
        self.assertEqual(view["state"], "done")
        self.assertFalse(view["partial"])
        self.assertEqual(view["networks"], [{"network": "192.168.1.0/24", "saved": False}])
        self.assertEqual(sorted(view["tvs"], key=lambda t: t["host"]), [
            {"host": "192.168.1.10", "kind": "appletv", "name": "Living Room", "possible": False, "saved": None},
            {"host": "192.168.1.11", "kind": "chromecast", "name": "Bedroom", "possible": False, "saved": None},
        ])
        text = json.dumps(view)
        self.assertNotIn("aa:bb:cc:00:00:01", text)
        self.assertNotIn("cast-id-1", text)

    async def test_saved_by_id_or_by_address(self):
        await self.home.cast("192.168.1.31", udn="cast-den")  # Den's id, a new address
        await self.home.cast("192.168.1.30", udn="cast-hall")  # saved address, no id known yet
        await self.home.cast("192.168.1.20", udn="cast-other")  # Den's address, another device
        self.setup_state(tvs=(DEN, cc("hall", "Hall", "192.168.1.30")), ids={"den": "cast-den"})
        self.busy.add("den")  # keep the page's search from moving Den, so the view shows the match
        finder = self.finder()
        finder.start()
        await self.wait_done(finder)
        saved = {t["host"]: t["saved"] for t in finder.view()["tvs"]}
        self.assertEqual(saved, {"192.168.1.31": "Den", "192.168.1.30": "Hall", "192.168.1.20": None})

    async def test_results_show_while_a_slow_device_answers(self):
        await self.home.apple("192.168.1.10")
        await self.home.cast("192.168.1.11", udn="cast-x", delay=1.0)
        self.setup_state()
        finder = self.finder()
        finder.start()
        await wait_until(lambda: len(finder.view()["tvs"]) == 1)
        self.assertEqual(finder.view()["state"], "searching")
        await self.wait_done(finder)
        self.assertEqual(len(finder.view()["tvs"]), 2)

    async def test_done_expires_after_keep(self):
        self.setup_state()
        finder = self.finder(keep=120.0)
        finder.start()
        await self.wait_done(finder)
        self.now += 119
        self.assertEqual(finder.view()["state"], "done")
        self.now += 2
        view = finder.view()
        self.assertEqual((view["state"], view["tvs"]), ("idle", []))

    async def test_partial_on_timeout_moves_nothing(self):
        await self.home.cast("192.168.1.50", udn="cast-den")
        await self.home.cast("192.168.1.60", udn="cast-slow", delay=5)
        self.setup_state(ids={"den": "cast-den"})
        finder = self.finder(search_timeout=0.3)
        finder.start()
        await self.wait_done(finder)
        self.assertTrue(finder.view()["partial"])
        self.assertEqual(self.host_of("den"), "192.168.1.20")
        self.assertEqual(self.saved_calls, 0)


class SearchTests(Base):
    async def test_page_search_updates_every_saved_tv_but_one_in_use(self):
        await self.home.cast("192.168.1.50", udn="cast-den")
        await self.home.cast("192.168.1.51", udn="cast-hall")
        self.setup_state(tvs=(DEN, HALL), ids={"den": "cast-den", "hall": "cast-hall"})
        self.busy.add("hall")
        finder = self.finder()
        finder.start()
        await self.wait_done(finder)
        self.assertEqual((self.host_of("den"), self.host_of("hall")), ("192.168.1.50", "192.168.1.21"))
        self.assertEqual(self.pushes, 1)
        self.assertEqual(self.saved_calls, 1)

    async def test_unlisted_speaker_is_still_followed(self):
        await self.home.cast("192.168.1.50", udn="cast-den", display=False)
        self.setup_state(ids={"den": "cast-den"})
        finder = self.finder()
        finder.start()
        await self.wait_done(finder)
        self.assertEqual(self.host_of("den"), "192.168.1.50")
        self.assertEqual(finder.view()["tvs"], [])

    async def test_duplicate_id_at_two_addresses_saves_nothing(self):
        await self.home.cast("192.168.1.50", udn="cast-den")
        await self.home.cast("192.168.1.51", udn="cast-den")
        self.setup_state(ids={"den": "cast-den"})
        finder = self.finder()
        finder.start()
        await self.wait_done(finder)
        self.assertEqual(self.host_of("den"), "192.168.1.20")
        self.assertIsNone(await finder.locate(DEN))
        self.assertEqual(self.saved_calls, 0)

    async def test_page_search_learns_missing_ids(self):
        await self.home.cast("192.168.1.20", udn="cast-den")
        self.setup_state()
        finder = self.finder()
        finder.start()
        await self.wait_done(finder)
        self.assertEqual(self.state.device_id(DEN), "cast-den")


class BlockedTests(Base):
    async def test_a_blocked_search_says_so_and_goes_on_by_itself(self) -> None:
        self.setup_state()
        answers = [True, False]
        finder = self.finder(blocked=lambda: answers.pop(0))
        finder.start()
        await wait_until(lambda: finder.view().get("blocked"))
        self.assertEqual(finder.view()["state"], "searching")
        await self.wait_done(finder)
        self.assertEqual(answers, [])
        self.assertNotIn("blocked", finder.view())
        self.assertFalse(finder.view()["partial"])

    async def test_it_stops_waiting_in_the_end_and_still_says_why(self) -> None:
        self.setup_state()
        finder = self.finder(blocked=lambda: True, blocked_timeout=0.05)
        finder.start()
        await self.wait_done(finder)
        self.assertTrue(finder.view()["blocked"])

    async def test_a_server_has_no_such_key(self) -> None:
        self.setup_state()
        finder = self.finder()
        self.assertNotIn("blocked", finder.view())


class LocateTests(Base):
    async def test_locate_finds_a_moved_tv(self):
        await self.home.cast("192.168.1.50", udn="cast-den")
        self.setup_state(ids={"den": "cast-den"})
        finder = self.finder()
        with self.assertLogs("beamos_web", "INFO") as logs:
            fresh = await finder.locate(DEN)
        self.assertEqual(fresh.host, "192.168.1.50")
        self.assertEqual(self.host_of("den"), "192.168.1.50")
        self.assertEqual(self.state.device_id(fresh), "cast-den")
        self.assertEqual(self.saved_calls, 1)
        text = "\n".join(logs.output)
        self.assertIn("tv=den address=updated", text)
        self.assertNotIn("192.168", text)

    async def test_locate_id_not_found(self):
        await self.home.cast("192.168.1.50", udn="cast-other")
        self.setup_state(ids={"den": "cast-den"})
        finder = self.finder()
        self.assertIsNone(await finder.locate(DEN))
        self.assertEqual(self.host_of("den"), "192.168.1.20")

    async def test_locate_without_id_dials_nothing(self):
        self.setup_state()
        finder = self.finder()
        self.assertIsNone(await finder.locate(DEN))
        self.assertEqual(self.home.dialled, [])

    async def test_second_locate_within_again_after_does_no_dial(self):
        self.setup_state(ids={"den": "cast-den"})
        finder = self.finder(again_after=60.0)
        self.assertIsNone(await finder.locate(DEN))
        dialled = len(self.home.dialled)
        self.now += 10
        self.assertIsNone(await finder.locate(DEN))
        self.assertEqual(len(self.home.dialled), dialled)
        self.now += 60
        self.assertIsNone(await finder.locate(DEN))
        self.assertGreater(len(self.home.dialled), dialled)

    async def test_each_tv_has_its_own_cooldown(self):
        self.setup_state(tvs=(DEN, HALL), ids={"den": "cast-den", "hall": "cast-hall"})
        finder = self.finder()
        await finder.locate(DEN)
        dialled = len(self.home.dialled)
        await finder.locate(HALL)
        self.assertGreater(len(self.home.dialled), dialled)

    async def test_chromecast_dials_only_its_own_port(self):
        await self.home.cast("192.168.1.50", udn="cast-den")
        self.setup_state(ids={"den": "cast-den"})
        self.assertEqual(self.host_of("den"), "192.168.1.20")
        fresh = await self.finder().locate(DEN)
        self.assertEqual(fresh.host, "192.168.1.50")
        self.assertEqual({port for _, port in self.home.dialled}, {8443})

    async def test_apple_tv_located(self):
        await self.home.apple("192.168.1.50", device_id="AA:BB:CC:00:00:01")
        living = TvConfig("living", "Living", "192.168.1.20", "AA:BB", "cred", kind="appletv")
        self.setup_state(tvs=(living,), ids={"living": "aa:bb:cc:00:00:01"})
        fresh = await self.finder().locate(living)
        self.assertEqual(fresh.host, "192.168.1.50")
        self.assertEqual({port for _, port in self.home.dialled}, {7000})

    async def test_fire_tv_located_by_serial(self):
        await self.home.open_port("192.168.1.50")
        self.home.adb_serials["192.168.1.50"] = "serial-1"
        fire = TvConfig("fire", "Fire", "192.168.1.20", "", "", kind="firetv")
        self.setup_state(tvs=(fire,), ids={"fire": "serial-1"})
        fresh = await self.finder().locate(fire)
        self.assertEqual(fresh.host, "192.168.1.50")
        self.assertEqual({port for _, port in self.home.dialled}, {5555})

    async def test_locate_during_a_page_search_takes_over_and_moves_the_tv(self):
        await self.home.cast("192.168.1.60", udn="cast-x", delay=0.5)  # keeps the page search running
        await self.home.cast("192.168.1.50", udn="cast-den")
        self.setup_state(ids={"den": "cast-den"})
        self.busy.add("den")  # the page leaves Den alone, so only the locate moves it
        finder = self.finder()
        sweeps = []
        original = self.prober.sweep_ids

        async def spy(kind, networks, on_found):
            sweeps.append(kind)
            await original(kind, networks, on_found)

        self.prober.sweep_ids = spy
        finder.start()
        await asyncio.sleep(0.05)
        self.assertEqual(finder.view()["state"], "searching")
        fresh = await finder.locate(DEN)
        self.assertEqual(fresh.host, "192.168.1.50")
        self.assertEqual(sweeps, ["chromecast"])
        self.assertEqual(finder.view()["state"], "done")
        self.assertTrue(finder.view()["partial"])

    async def test_locate_right_after_start_still_works_and_leaves_the_page_done(self):
        await self.home.cast("192.168.1.50", udn="cast-den")
        self.setup_state(ids={"den": "cast-den"})
        self.busy.add("den")
        finder = self.finder()
        finder.start()  # the page task has not run yet
        fresh = await finder.locate(DEN)
        self.assertEqual(fresh.host, "192.168.1.50")
        self.assertEqual(finder.view()["state"], "done")
        self.assertTrue(finder.view()["partial"])

    async def test_page_search_queued_behind_a_locate_ends_within_its_own_timeout(self):
        await self.home.cast("192.168.1.60", udn="cast-x", delay=1)
        self.setup_state(ids={"den": "cast-den"})
        finder = self.finder(search_timeout=0.3)
        locate = asyncio.create_task(finder.locate(DEN))
        await wait_until(finder._lock.locked)
        finder.start()
        await self.wait_done(finder)
        self.assertFalse(locate.done())  # the page gave up while the locate still holds the lock
        self.assertTrue(finder.view()["partial"])
        self.assertIsNone(await locate)
        self.assertEqual(self.host_of("den"), "192.168.1.20")

    async def test_cancel_during_locate_releases_the_lock(self):
        await self.home.cast("192.168.1.50", udn="cast-den", delay=5)
        self.setup_state(ids={"den": "cast-den"})
        finder = self.finder()
        task = asyncio.create_task(finder.locate(DEN))
        await asyncio.sleep(0.2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(finder._lock.locked())
        self.assertEqual(self.host_of("den"), "192.168.1.20")

    async def test_locate_timeout_returns_none(self):
        await self.home.cast("192.168.1.50", udn="cast-den", delay=2)
        self.setup_state(ids={"den": "cast-den"})
        finder = self.finder(cast_timeout=0.3)
        self.assertIsNone(await finder.locate(DEN))
        self.assertEqual(self.host_of("den"), "192.168.1.20")

    async def test_close_during_a_locate_saves_nothing(self):
        await self.home.cast("192.168.1.50", udn="cast-den", delay=0.5)
        self.setup_state(ids={"den": "cast-den"})
        finder = self.finder()
        locate = asyncio.create_task(finder.locate(DEN))
        await asyncio.sleep(0.1)
        await finder.close()
        self.assertIsNone(await locate)
        self.assertEqual(self.host_of("den"), "192.168.1.20")
        self.assertEqual(self.saved_calls, 0)

    async def test_close_during_a_page_search_saves_nothing(self):
        await self.home.cast("192.168.1.50", udn="cast-den")
        await self.home.cast("192.168.1.60", udn="cast-x", delay=5)  # keeps the page search running
        self.setup_state(ids={"den": "cast-den"})
        finder = self.finder()
        finder.start()
        await asyncio.sleep(0.1)
        await finder.close()
        self.assertEqual(self.host_of("den"), "192.168.1.20")
        self.assertEqual(self.saved_calls, 0)


class SwapTests(Base):
    async def test_swap_of_two_chromecasts_through_one_locate(self):
        await self.home.cast("192.168.1.21", udn="cast-den")
        await self.home.cast("192.168.1.20", udn="cast-hall")
        self.setup_state(tvs=(DEN, HALL), ids={"den": "cast-den", "hall": "cast-hall"})
        fresh = await self.finder().locate(DEN)
        self.assertEqual(fresh.host, "192.168.1.21")
        self.assertEqual({t.id: (t.name, t.host) for t in self.state.tvs},
                         {"den": ("Den", "192.168.1.21"), "hall": ("Hall", "192.168.1.20")})
        self.assertEqual(self.state.device_id(self.state.tvs[0]), "cast-den")
        self.assertEqual(self.state.device_id(self.state.tvs[1]), "cast-hall")

    async def test_swap_with_second_off_then_found_at_third_address(self):
        await self.home.cast("192.168.1.21", udn="cast-den")  # Hall is off
        self.setup_state(tvs=(DEN, HALL), ids={"den": "cast-den", "hall": "cast-hall"})
        finder = self.finder()
        self.assertEqual((await finder.locate(DEN)).host, "192.168.1.21")
        self.assertEqual((self.host_of("den"), self.host_of("hall")), ("192.168.1.21", "192.168.1.20"))
        self.assertEqual(self.state.device_id(self.state.tvs[1]), "cast-hall")
        await self.home.cast("192.168.1.22", udn="cast-hall")
        self.assertEqual((await finder.locate(self.state.tvs[1])).host, "192.168.1.22")
        self.assertEqual(self.host_of("hall"), "192.168.1.22")

    async def test_displaced_tv_in_use_changes_nothing(self):
        await self.home.cast("192.168.1.21", udn="cast-den")  # Hall is off, and in use
        self.setup_state(tvs=(DEN, HALL), ids={"den": "cast-den", "hall": "cast-hall"})
        self.busy.add("hall")
        self.assertIsNone(await self.finder().locate(DEN))
        self.assertEqual((self.host_of("den"), self.host_of("hall")), ("192.168.1.20", "192.168.1.21"))
        self.assertEqual(self.saved_calls, 0)


class EditDuringSearchTests(Base):
    async def test_edits_made_during_the_search_survive(self):
        await self.home.cast("192.168.1.50", udn="cast-den")
        await self.home.cast("192.168.1.60", udn="cast-slow", delay=0.5)
        living = TvConfig("living", "Living", "192.168.1.22", "id-l", "cred", kind="appletv")
        self.setup_state(tvs=(DEN, HALL, living), ids={"den": "cast-den", "hall": "cast-hall"})
        finder = self.finder()
        finder.start()
        await asyncio.sleep(0.1)
        self.assertEqual(finder.view()["state"], "searching")
        renamed = TvConfig("living", "Lounge", "192.168.1.22", "id-l", "new-cred", kind="appletv")
        self.state.save_tvs((DEN, renamed))  # Hall removed, Living renamed and re-paired
        await self.wait_done(finder)
        self.assertEqual([(t.id, t.host) for t in self.state.tvs], [("den", "192.168.1.50"), ("living", "192.168.1.22")])
        self.assertEqual((self.state.tvs[1].name, self.state.tvs[1].credentials), ("Lounge", "new-cred"))


class ConfirmTests(Base):
    async def test_confirm_cases(self):
        self.setup_state(tvs=(DEN, HALL, TvConfig("living", "Living", "192.168.1.22", "id", "c", kind="appletv")),
                         ids={"den": "cast-den", "hall": "cast-hall"})
        finder = self.finder()
        living = self.state.tvs[2]
        self.assertTrue(await finder.confirm(living))  # Apple TV: its pairing proves it
        self.assertTrue(await finder.confirm(cc("kitchen", "Kitchen", "192.168.1.30")))  # no id yet
        self.assertTrue(await finder.confirm(DEN))  # nothing answers, so play as today
        self.assertEqual(set(self.home.dialled), {(DEN.host, 8443)})
        await self.home.cast("192.168.1.20", udn="cast-other")
        self.assertFalse(await finder.confirm(DEN))
        await self.home.cast("192.168.1.21", udn="cast-hall")
        self.assertTrue(await finder.confirm(HALL))


class LearnTests(Base):
    async def test_learn_saves_the_id(self):
        await self.home.cast("192.168.1.20", udn="cast-den")
        self.setup_state()
        finder = self.finder()
        finder.learn(DEN)
        await wait_until(lambda: not finder._learning)
        self.assertEqual(self.state.device_id(DEN), "cast-den")

    async def test_learn_skips_a_known_id(self):
        self.setup_state(ids={"den": "cast-den"})
        finder = self.finder()
        finder.learn(DEN)
        self.assertEqual(finder._learning, {})

    async def test_learn_swallows_failures(self):
        self.setup_state()
        finder = self.finder()

        async def boom(kind, host):
            raise RuntimeError("secret detail")

        self.prober.read_id = boom
        with self.assertLogs("beamos_web", "WARNING") as logs:
            finder.learn(DEN)
            await wait_until(lambda: not finder._learning)
        self.assertEqual(logs.output, ["WARNING:beamos_web:tv id not learned"])
        self.assertIsNone(self.state.device_id(DEN))

    async def test_apple_relearn_replaces_a_wrong_id(self):
        await self.home.apple("192.168.1.20", device_id="AA:BB:CC:00:00:01")
        living = TvConfig("living", "Living", "192.168.1.20", "AA:BB", "cred", kind="appletv")
        self.setup_state(tvs=(living,), ids={"living": "aa:bb:cc:00:00:99"})
        finder = self.finder()
        finder.learn(living)
        await wait_until(lambda: not finder._learning)
        self.assertEqual(self.state.device_id(living), "aa:bb:cc:00:00:01")


class RokuTests(Base):
    """A Roku answers its status check without a key, so only its id tells it apart from another Roku."""
    DEN = TvConfig("den", "Den", "192.168.1.20", "", "", kind="roku", airplay_credentials="ap")
    HALL = TvConfig("hall", "Hall", "192.168.1.21", "", "", kind="roku", airplay_credentials="ap")
    KITCHEN = TvConfig("kitchen", "Kitchen", "192.168.1.22", "", "", kind="roku", airplay_credentials="ap")

    async def test_confirm_compares_ids_and_passes_when_silent_or_same(self):
        await self.home.roku("192.168.1.20", device_id="AA:BB:CC:00:00:99")  # another Roku now at Den's address
        await self.home.roku("192.168.1.21", device_id="AA:BB:CC:00:00:51")  # Hall's own Roku
        self.setup_state(tvs=(self.DEN, self.HALL, self.KITCHEN),
                         ids={"den": "aa:bb:cc:00:00:50", "hall": "aa:bb:cc:00:00:51", "kitchen": "aa:bb:cc:00:00:52"})
        finder = self.finder()
        self.assertFalse(await finder.confirm(self.DEN))
        self.assertTrue(await finder.confirm(self.HALL))
        self.assertTrue(await finder.confirm(self.KITCHEN))  # nothing answers at Kitchen's address

    async def test_locate_moves_a_roku_to_its_new_address(self):
        await self.home.roku("192.168.1.50", device_id="AA:BB:CC:00:00:50")
        self.setup_state(tvs=(self.DEN,), ids={"den": "aa:bb:cc:00:00:50"})
        fresh = await self.finder().locate(self.DEN)
        self.assertEqual(fresh.host, "192.168.1.50")
        self.assertEqual(self.host_of("den"), "192.168.1.50")
        self.assertEqual({port for _, port in self.home.dialled}, {7000})

    async def test_learn_fresh_replaces_the_stored_id_and_plain_learn_does_not(self):
        await self.home.roku("192.168.1.20", device_id="AA:BB:CC:00:00:99")
        self.setup_state(tvs=(self.DEN,), ids={"den": "aa:bb:cc:00:00:50"})
        finder = self.finder()
        finder.learn(self.DEN)
        self.assertEqual(finder._learning, {})
        self.assertEqual(self.state.device_id(self.DEN), "aa:bb:cc:00:00:50")
        finder.learn(self.DEN, fresh=True)
        await wait_until(lambda: not finder._learning)
        self.assertEqual(self.state.device_id(self.DEN), "aa:bb:cc:00:00:99")


class CloseTests(Base):
    async def test_close_during_search_and_learn_leaves_no_task(self):
        await self.home.cast("192.168.1.60", udn="cast-slow", delay=2)
        await self.home.cast("192.168.1.21", udn="cast-hall", delay=2)
        self.setup_state(tvs=(DEN, HALL))
        finder = self.finder()
        finder.start()
        finder.learn(HALL)
        await asyncio.sleep(0.1)
        search = finder._task
        learn = finder._learning["hall"]
        await finder.close()
        self.assertTrue(search.done())
        self.assertTrue(learn.done())
        self.assertFalse(finder._lock.locked())


if __name__ == "__main__":
    unittest.main()
