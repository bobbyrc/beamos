"""Tests for TV list rules and the pending pairing flow in beamos_web.settings."""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from beamos_web.config import TvConfig
from beamos_web.devices.firetv import APPROVAL_TTL
from beamos_web.settings import Pairings, SettingsError, derive_id, public_tvs
from beamos_web.tv import TvState
from tests.fakes import FakeApproval, FakeTv

ENTRY = {"id": "living-room", "name": "Living Room", "host": "10.0.0.2"}


class DeriveIdTests(unittest.TestCase):
    def test_slug_rules(self):
        self.assertEqual(derive_id("Living Room", set()), "living-room")
        self.assertEqual(derive_id("Alex’s Office!!", set()), "alex-s-office")
        self.assertEqual(derive_id("***", set()), "tv")
        self.assertEqual(derive_id("abcdefghij" * 4, set()), "abcdefghij" * 3 + "ab")

    def test_collisions_get_numeric_suffix(self):
        self.assertEqual(derive_id("Living Room", {"living-room"}), "living-room-2")
        self.assertEqual(derive_id("Living Room", {"living-room", "living-room-2"}), "living-room-3")

    def test_suffix_fits_in_32_chars(self):
        base = "a" * 32
        derived = derive_id(base, {base})
        self.assertEqual(derived, "a" * 30 + "-2")
        self.assertLessEqual(len(derived), 32)


class PublicTvsTests(unittest.TestCase):
    def test_only_id_name_host_kind_and_needs_pairing(self):
        tv = TvConfig(id="lr", name="Living Room", host="10.0.0.2", identifier="x",
                      credentials="SECRET", companion_port=9999)
        self.assertEqual(public_tvs([tv]), [{"id": "lr", "name": "Living Room", "host": "10.0.0.2",
                                             "kind": "appletv", "needsPairing": True}])

    def test_fire_tv_needs_pairing_comes_from_the_callable(self):
        fire = TvConfig("den", "Den", "10.0.0.5", "", "", None, "firetv")
        self.assertEqual([t["needsPairing"] for t in public_tvs([fire])], [False])
        flags = public_tvs([fire], needs_pairing=lambda tv: tv.kind == "firetv")
        self.assertEqual([t["needsPairing"] for t in flags], [True])
        self.assertEqual(flags[0]["kind"], "firetv")

    def test_needs_pairing_only_for_apple_tv_without_airplay_credentials(self):
        without = TvConfig("lr", "Living Room", "10.0.0.2", "x", "SECRET")
        with_airplay = TvConfig("of", "Office", "10.0.0.3", "x", "SECRET",
                                airplay_credentials="AIRPLAY-SECRET")
        cast = TvConfig("den", "Den", "10.0.0.4", "", "", None, "chromecast")
        flags = [tv["needsPairing"] for tv in public_tvs([without, with_airplay, cast])]
        self.assertEqual(flags, [True, False, False])
        self.assertNotIn("AIRPLAY-SECRET", str(public_tvs([with_airplay])))

    def test_roku_needs_pairing_until_it_has_airplay_credentials(self):
        without = TvConfig("den", "Den", "10.0.0.6", "", "", None, "roku")
        with_airplay = TvConfig("hall", "Hall", "10.0.0.7", "", "", None, "roku", airplay_credentials="AIRPLAY-SECRET")
        self.assertEqual([t["needsPairing"] for t in public_tvs([without, with_airplay])], [True, False])
        self.assertNotIn("AIRPLAY-SECRET", str(public_tvs([with_airplay])))


class FireTvPairingTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_until_allowed_then_returns_the_entry_and_closes(self):
        tv = FakeTv([TvState.IDLE], approve_after=3)
        pairings = Pairings(tv)
        await pairings.start(ENTRY, "adb")
        approval = tv.approvals[0]
        pairing_id = pairings._pending.id
        self.assertIsNone(await pairings.approve(pairing_id))
        self.assertIsNone(await pairings.approve(pairing_id))
        self.assertEqual(await pairings.approve(pairing_id), ENTRY)
        self.assertTrue(approval.closed)
        with self.assertRaises(SettingsError) as cm:
            await pairings.approve(pairing_id)
        self.assertEqual((cm.exception.status, cm.exception.code), (404, "pairing_not_found"))

    async def test_approval_is_for_adb_pairings_only_and_pin_is_for_pin_pairings_only(self):
        tv = FakeTv([TvState.IDLE])
        pairings = Pairings(tv)
        pin_id = await pairings.start(ENTRY)
        with self.assertRaises(SettingsError) as cm:
            await pairings.approve(pin_id)
        self.assertEqual((cm.exception.status, cm.exception.code), (404, "pairing_not_found"))
        self.assertFalse(tv.pairings[0].closed)
        await pairings.cancel(pin_id)
        adb_id = await pairings.start(ENTRY, "adb")
        with self.assertRaises(SettingsError) as cm:
            await pairings.finish(adb_id, "1234")
        self.assertEqual((cm.exception.status, cm.exception.code), (400, "bad_pin"))
        self.assertFalse(tv.approvals[0].closed)
        self.assertEqual(await pairings.approve(adb_id), None)

    async def test_each_approval_error_is_reported_and_closes(self):
        for code in ("pairing_not_approved", "pairing_refused", "pairing_not_remembered"):
            with self.subTest(code=code):
                tv = FakeTv([TvState.IDLE], approval_error=code)
                pairings = Pairings(tv)
                pairing_id = await pairings.start(ENTRY, "adb")
                with self.assertRaises(SettingsError) as cm:
                    await pairings.approve(pairing_id)
                self.assertEqual((cm.exception.status, cm.exception.code), (409, code))
                self.assertTrue(tv.approvals[0].closed)
                self.assertIsNone(pairings.tv_id)

    async def test_any_other_failure_is_pairing_refused(self):
        tv = FakeTv([TvState.IDLE])
        pairings = Pairings(tv)
        pairing_id = await pairings.start(ENTRY, "adb")
        with mock.patch.object(FakeApproval, "approved", side_effect=RuntimeError("boom")):
            with self.assertRaises(SettingsError) as cm:
                await pairings.approve(pairing_id)
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "pairing_refused"))
        self.assertTrue(tv.approvals[0].closed)

    async def test_pairing_outlives_the_pin_ttl_but_not_the_approval_window(self):
        tv = FakeTv([TvState.IDLE], approve_after=None)
        now = [100.0]
        pairings = Pairings(tv, clock=lambda: now[0], ttl=10.0)
        pairing_id = await pairings.start(ENTRY, "adb")
        now[0] += 60.0
        self.assertIsNone(await pairings.approve(pairing_id))
        now[0] += APPROVAL_TTL + 15 - 60.0
        with self.assertRaises(SettingsError) as cm:
            await pairings.approve(pairing_id)
        self.assertEqual((cm.exception.status, cm.exception.code), (404, "pairing_not_found"))
        self.assertTrue(tv.approvals[0].closed)

    async def test_start_failure_is_tv_unreachable_for_adb_too(self):
        tv = FakeTv([TvState.IDLE], pair_unreachable=True)
        with self.assertRaises(SettingsError) as cm:
            await Pairings(tv).start(ENTRY, "adb")
        self.assertEqual((cm.exception.status, cm.exception.code), (502, "tv_unreachable"))


class PairingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_then_finish_returns_credentials_and_closes(self):
        tv = FakeTv([TvState.IDLE])
        pairings = Pairings(tv)
        pairing_id = await pairings.start(ENTRY)
        session = tv.pairings[0]
        entry, protocol, identifier, credentials = await pairings.finish(pairing_id, "1234")
        self.assertEqual(entry, ENTRY)
        self.assertEqual(protocol, "companion")
        self.assertEqual(identifier, session.identifier)
        self.assertEqual(credentials, session.credentials)
        self.assertTrue(session.closed)

    async def test_protocol_is_passed_to_controller_and_returned(self):
        tv = FakeTv([TvState.IDLE])
        pairings = Pairings(tv)
        pairing_id = await pairings.start(ENTRY, "airplay")
        self.assertEqual([p.protocol for p in tv.pairings], ["airplay"])
        entry, protocol, _, _ = await pairings.finish(pairing_id, tv.airplay_pin)
        self.assertEqual((entry, protocol), (ENTRY, "airplay"))

    async def test_default_protocol_is_companion(self):
        tv = FakeTv([TvState.IDLE])
        await Pairings(tv).start(ENTRY)
        self.assertEqual([p.protocol for p in tv.pairings], ["companion"])

    async def test_bad_pin_keeps_pairing_open(self):
        tv = FakeTv([TvState.IDLE])
        pairings = Pairings(tv)
        pairing_id = await pairings.start(ENTRY)
        with self.assertRaises(SettingsError) as cm:
            await pairings.finish(pairing_id, "12a4")
        self.assertEqual((cm.exception.status, cm.exception.code), (400, "bad_pin"))
        self.assertFalse(tv.pairings[0].closed)
        await pairings.finish(pairing_id, "1234")

    async def test_wrong_pin_fails_closes_and_then_not_found(self):
        tv = FakeTv([TvState.IDLE])
        pairings = Pairings(tv)
        pairing_id = await pairings.start(ENTRY)
        with self.assertRaises(SettingsError) as cm:
            await pairings.finish(pairing_id, "0000")
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "pairing_failed"))
        self.assertTrue(tv.pairings[0].closed)
        with self.assertRaises(SettingsError) as cm:
            await pairings.finish(pairing_id, "0000")
        self.assertEqual((cm.exception.status, cm.exception.code), (404, "pairing_not_found"))

    async def test_second_start_while_open_is_refused(self):
        pairings = Pairings(FakeTv([TvState.IDLE]))
        await pairings.start(ENTRY)
        with self.assertRaises(SettingsError) as cm:
            await pairings.start(ENTRY)
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "pairing_in_progress"))

    async def test_concurrent_start_while_first_is_awaiting_is_refused(self):
        pairings = Pairings(FakeTv([TvState.IDLE], delay=0.1))
        first = asyncio.create_task(pairings.start(ENTRY))
        await asyncio.sleep(0)
        with self.assertRaises(SettingsError) as cm:
            await pairings.start(ENTRY)
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "pairing_in_progress"))
        await first

    async def test_unreachable_tv_is_502_and_slot_is_released(self):
        tv = FakeTv([TvState.IDLE], pair_unreachable=True)
        pairings = Pairings(tv)
        with self.assertRaises(SettingsError) as cm:
            await pairings.start(ENTRY)
        self.assertEqual((cm.exception.status, cm.exception.code), (502, "tv_unreachable"))
        tv.pair_unreachable = False
        await pairings.start(ENTRY)

    async def test_scan_error_is_502_and_slot_is_released(self):
        tv = FakeTv([TvState.IDLE])
        pairings = Pairings(tv)
        with mock.patch.object(tv, "start_pairing", side_effect=RuntimeError("scan blew up")):
            with self.assertRaises(SettingsError) as cm:
                await pairings.start(ENTRY)
        self.assertEqual((cm.exception.status, cm.exception.code), (502, "tv_unreachable"))
        await pairings.start(ENTRY)

    async def test_hung_finish_times_out_as_pairing_failed(self):
        tv = FakeTv([TvState.IDLE])
        pairings = Pairings(tv)
        pairing_id = await pairings.start(ENTRY)
        session = tv.pairings[0]

        async def hang(pin):
            await asyncio.sleep(10)

        session.finish = hang
        with mock.patch("beamos_web.settings._START_TIMEOUT", 0.05):
            with self.assertRaises(SettingsError) as cm:
                await pairings.finish(pairing_id, "1234")
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "pairing_failed"))
        self.assertTrue(session.closed)
        await pairings.start(ENTRY)

    async def test_close_during_start_closes_the_new_session(self):
        tv = FakeTv([TvState.IDLE], delay=0.1)
        pairings = Pairings(tv)
        start = asyncio.create_task(pairings.start(ENTRY))
        await asyncio.sleep(0)
        await pairings.close()
        with self.assertRaises(SettingsError) as cm:
            await start
        self.assertEqual((cm.exception.status, cm.exception.code), (502, "tv_unreachable"))
        self.assertTrue(tv.pairings[0].closed)

    async def test_expiry_by_timer_closes_session(self):
        tv = FakeTv([TvState.IDLE])
        pairings = Pairings(tv, ttl=0.05)
        pairing_id = await pairings.start(ENTRY)
        await asyncio.sleep(0.2)
        self.assertTrue(tv.pairings[0].closed)
        with self.assertRaises(SettingsError) as cm:
            await pairings.finish(pairing_id, "1234")
        self.assertEqual((cm.exception.status, cm.exception.code), (404, "pairing_not_found"))

    async def test_expiry_by_clock_before_timer_fires(self):
        tv = FakeTv([TvState.IDLE])
        now = [100.0]
        pairings = Pairings(tv, clock=lambda: now[0], ttl=10.0)
        pairing_id = await pairings.start(ENTRY)
        now[0] += 11.0
        with self.assertRaises(SettingsError) as cm:
            await pairings.finish(pairing_id, "1234")
        self.assertEqual((cm.exception.status, cm.exception.code), (404, "pairing_not_found"))
        self.assertTrue(tv.pairings[0].closed)

    async def test_cancel_closes_only_matching_pairing(self):
        tv = FakeTv([TvState.IDLE])
        pairings = Pairings(tv)
        pairing_id = await pairings.start(ENTRY)
        await pairings.cancel("wrong-id")
        self.assertFalse(tv.pairings[0].closed)
        await pairings.cancel(pairing_id)
        self.assertTrue(tv.pairings[0].closed)
        with self.assertRaises(SettingsError):
            await pairings.finish(pairing_id, "1234")

    async def test_close_closes_open_session(self):
        tv = FakeTv([TvState.IDLE])
        pairings = Pairings(tv)
        await pairings.start(ENTRY)
        await pairings.close()
        self.assertTrue(tv.pairings[0].closed)

    async def test_tv_id_covers_a_pairing_that_is_starting_and_closing(self):
        tv = FakeTv([TvState.IDLE], delay=0.1)
        pairings = Pairings(tv)
        starting = asyncio.create_task(pairings.start(ENTRY))
        await asyncio.sleep(0.01)
        self.assertEqual(pairings.tv_id, ENTRY["id"])
        pairing_id = await starting
        session = tv.pairings[0]
        original_close, gate = session.close, asyncio.Event()

        async def slow_close():
            await gate.wait()
            await original_close()

        with mock.patch.object(session, "close", slow_close):
            closing = asyncio.create_task(pairings.cancel(pairing_id))
            await asyncio.sleep(0.01)
            self.assertEqual(pairings.tv_id, ENTRY["id"])
            gate.set()
            await closing
        self.assertIsNone(pairings.tv_id)

    async def test_tv_id_is_cleared_when_start_fails(self):
        pairings = Pairings(FakeTv([TvState.IDLE], pair_unreachable=True))
        with self.assertRaises(SettingsError):
            await pairings.start(ENTRY)
        self.assertIsNone(pairings.tv_id)

    async def test_pin_and_credentials_never_logged(self):
        tv = FakeTv([TvState.IDLE])
        pairings = Pairings(tv)
        pairing_id = await pairings.start(ENTRY)
        with self.assertLogs("beamos_web", "INFO") as logs:
            await pairings.finish(pairing_id, "1234")
        text = "\n".join(logs.output)
        self.assertNotIn("1234", text)
        self.assertNotIn(tv.pairings[0].credentials, text)
        self.assertIn("pairing finished tv=living-room", text)


if __name__ == "__main__":
    unittest.main()
