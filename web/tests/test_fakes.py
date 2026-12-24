"""Checks for the offline fakes: FakeTv's behaviour."""

from __future__ import annotations

import asyncio
import types
import unittest

from beamos_web.tv import ApprovalError, PairError, Playback, TvCommandFailed, TvNeedsPairing, TvState, TvUnreachable
from tests.fakes import FakeTv

class FakeTvTests(unittest.IsolatedAsyncioTestCase):
    async def test_busy_tv_reports_busy_and_never_launches(self):
        busy = types.SimpleNamespace(id="busy")
        idle = types.SimpleNamespace(id="idle")
        tv = FakeTv([TvState.IDLE], busy_tvs={"busy"})
        self.assertEqual((await tv.check(busy)).state, TvState.BUSY)
        self.assertEqual((await tv.launch_if_idle(busy, "http://x")).state, TvState.BUSY)
        self.assertEqual(tv.launched, [])
        self.assertEqual((await tv.check(idle)).state, TvState.IDLE)
        await tv.launch_if_idle(idle, "http://y")
        self.assertEqual(tv.launched, [("idle", "http://y")])

    async def test_home_records_ids_and_can_raise(self):
        tv = types.SimpleNamespace(id="living")
        fake = FakeTv([TvState.IDLE])
        await fake.home(tv)
        self.assertEqual(fake.homed, ["living"])
        failing = FakeTv([TvState.IDLE], home_raises=True)
        with self.assertRaises(TvCommandFailed):
            await failing.home(tv)

    async def test_fire_tv_approval_waits_then_allows_or_raises_its_code(self):
        fake = FakeTv([TvState.IDLE], approve_after=2)
        approval = await fake.start_pairing("192.0.2.13", "adb")
        self.assertEqual(fake.approvals, [approval])
        self.assertFalse(await approval.approved())
        self.assertTrue(await approval.approved())
        await approval.close()
        self.assertTrue(approval.closed)
        refused = await FakeTv([TvState.IDLE], approval_error="pairing_refused").start_pairing("192.0.2.13", "adb")
        with self.assertRaises(ApprovalError) as ctx:
            await refused.approved()
        self.assertEqual(ctx.exception.code, "pairing_refused")
        never = await FakeTv([TvState.IDLE], approve_after=None).start_pairing("192.0.2.13", "adb")
        self.assertFalse(await never.approved())

    async def test_fire_tv_needs_pairing_is_reported_and_raised_by_commands(self):
        fake = FakeTv([TvState.IDLE], needs_pairing_ids={"den"})
        den = types.SimpleNamespace(id="den")
        self.assertTrue(fake.needs_pairing(den))
        self.assertFalse(fake.needs_pairing(types.SimpleNamespace(id="office")))
        with self.assertRaises(TvNeedsPairing):
            await fake.check(den)
        with self.assertRaises(TvNeedsPairing):
            await fake.launch_if_idle(den, "http://x")
        self.assertEqual(fake.launched, [])

    def test_use_relay_records_the_callable(self):
        fake = FakeTv([TvState.IDLE])
        source = object()
        fake.use_relay(source)
        self.assertEqual(fake.relay_sources, [source])

    async def test_pairing_accepts_pin_and_rejects_others(self):
        fake = FakeTv([TvState.IDLE])
        pairing = await fake.start_pairing("192.0.2.9")
        self.assertEqual(fake.pairings, [pairing])
        with self.assertRaises(PairError):
            await pairing.finish("0000")
        credentials = await pairing.finish("1234")
        self.assertTrue(credentials.startswith("FAKE-CREDS-"))
        self.assertTrue(pairing.finished)

    async def test_end_and_identify(self):
        tv = types.SimpleNamespace(id="porch")
        fake = FakeTv([TvState.IDLE], cast_names={"192.0.2.40": "Bedroom"})
        await fake.end(tv)
        self.assertEqual(fake.ended, ["porch"])
        self.assertEqual(await fake.identify("192.0.2.40"), "Bedroom")
        self.assertEqual(fake.identified, ["192.0.2.40"])
        with self.assertRaises(TvUnreachable):
            await fake.identify("192.0.2.41")
        self.assertEqual(fake.identified, ["192.0.2.40", "192.0.2.41"])
        fake.unreachable = True
        with self.assertRaises(TvUnreachable):
            await fake.end(tv)
        self.assertEqual(fake.ended, ["porch"])

    async def test_pair_unreachable_raises(self):
        fake = FakeTv([TvState.IDLE], pair_unreachable=True)
        with self.assertRaises(PairError):
            await fake.start_pairing("192.0.2.9")

    async def test_airplay_pairing_uses_its_own_pin(self):
        fake = FakeTv([TvState.IDLE], airplay_pin="5678")
        pairing = await fake.start_pairing("192.0.2.9", "airplay")
        self.assertEqual(pairing.protocol, "airplay")
        with self.assertRaises(PairError):
            await pairing.finish("1234")
        await pairing.finish("5678")
        self.assertEqual((await fake.start_pairing("192.0.2.9")).protocol, "companion")

    async def test_drop_after_reports_gone_until_a_relaunch_and_next_launches_fail(self):
        tv = types.SimpleNamespace(id="living")
        fake = FakeTv([TvState.IDLE], drop_after=0.01, recover_fails=2)
        await fake.launch_if_idle(tv, "http://x")
        await asyncio.sleep(0.05)
        self.assertEqual((await fake.playback(tv, "http://x")).state, "gone")
        for _ in range(2):
            with self.assertRaises(TvUnreachable):
                await fake.launch_if_idle(tv, "http://x")
        await fake.launch_if_idle(tv, "http://x")
        self.assertEqual((await fake.playback(tv, "http://x")).state, "playing")
        self.assertEqual(fake.launch_calls, 4)
        self.assertEqual(len(fake.launched), 2)

    async def test_playback_script_repeats_last_and_replay_can_heal(self):
        tv = types.SimpleNamespace(id="living")
        fake = FakeTv([TvState.IDLE], replay_heals=True)
        fake.playbacks = [Playback("buffering"), Playback("playing", 5.0)]
        self.assertEqual((await fake.playback(tv, "http://x")).state, "buffering")
        self.assertEqual((await fake.playback(tv, "http://x")).position, 5.0)
        self.assertEqual((await fake.playback(tv, "http://x")).position, 5.0)
        await fake.replay(tv, "http://x")
        self.assertEqual(fake.replays, ["living"])
        self.assertEqual((await fake.playback(tv, "http://x")).position, 1001.0)
        self.assertEqual(fake.readings, 4)
        fake.playback_unreachable = True
        with self.assertRaises(TvUnreachable):
            await fake.playback(tv, "http://x")

    async def test_empty_script_is_playing_and_a_plain_launch_keeps_a_test_script(self):
        tv = types.SimpleNamespace(id="living")
        fake = FakeTv([TvState.IDLE])
        self.assertEqual(await fake.playback(tv, "http://x"), Playback("playing", None))
        fake.playbacks = [Playback("buffering")]
        await fake.launch_if_idle(tv, "http://x")
        self.assertEqual((await fake.playback(tv, "http://x")).state, "buffering")

    async def test_close_marks_closed(self):
        fake = FakeTv([TvState.IDLE])
        await fake.close()
        self.assertTrue(fake.closed)


if __name__ == "__main__":
    unittest.main()
