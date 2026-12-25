"""Offline tests for beamos_web.firetv. The TV is a FakeFireTv behind the connect seam, or a FakeAdbd on 127.0.0.1 for the real adb-shell path. Nothing touches a real device or network; the clock is injected so the file runs in seconds."""

from __future__ import annotations

import asyncio
import functools
import gc
import logging
import os
import tempfile
import time
from contextlib import suppress
import unittest
from pathlib import Path
from typing import Any
from types import SimpleNamespace
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from beamos_web.devices import firetv
from beamos_web.devices import RoutingController
from beamos_web.tv import ApprovalError, KeyUnavailable, PairError, TvCommandFailed, TvNeedsPairing, TvState, TvUnreachable
from beamos_web.cast import CastManager
from beamos_web.relay import RelayError
from tests.fake_adb import PLAYER_URL, FakeAdbd, FakeFireTv
from tests.fakes import is_private

HOST = "192.0.2.50"
HOST_B = "192.0.2.51"
PLAYLIST = "http://192.0.2.1:18763/" + "cd" * 32 + "/live.m3u8"
PLAYER_PAGE = PLAYLIST.replace("/live.m3u8", "/player")
TV = SimpleNamespace(id="den", name="Den", host=HOST, kind="firetv")
PEM = firetv._new_key_pem()  # generated once: RSA 2048 is slow to repeat per test
IDLE_TEXT = (
    "    mWakefulness=Awake\r\nbeamos-1\r\n"
    "  mCurrentFocus=Window{2f1d3a7 u0 com.amazon.tv.launcher/com.amazon.tv.launcher.Home}\r\nbeamos-2\r\n"
    "Sessions Stack - have 1 sessions:\r\n  package=com.amazon.tv.launcher\r\n  active=false\r\n"
    "  state=PlaybackState {state=1(STOPPED), position=0}\r\n"
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.key_dir = self.dir / "state"
        self.key_dir.mkdir()
        self.write_key()
        self.clock = Clock()
        self.tv = FakeFireTv(HOST, clock=self.clock)

    def write_key(self, text: str = PEM) -> None:
        path = self.key_dir / firetv.KEY_FILE
        path.write_text(text)
        os.chmod(path, 0o600)

    def controller(self, state_dir: str | None = "default", connect=None, **kw) -> firetv.FireTvController:
        if state_dir == "default":
            state_dir = str(self.key_dir)
        ctl = firetv.FireTvController(
            state_dir,
            connect=connect or self.tv.connect,
            clock=self.clock,
            sleep=self.clock.sleep,
            verify_gap=0.01,
            approval_ttl=0.2,
            **kw,
        )
        ctl.use_relay(self.tv.relay_current)
        return ctl

    async def until_approved(self, pairing) -> bool:
        for _ in range(200):
            if await pairing.approved():
                return True
            await asyncio.sleep(0.01)
        return False

    async def until_refused(self, pairing, code: str) -> None:
        for _ in range(200):
            try:
                await pairing.approved()
            except ApprovalError as exc:
                self.assertEqual(exc.code, code)
                return
            await asyncio.sleep(0.01)
        self.fail("no ApprovalError")


class ClassifyTests(unittest.TestCase):
    def test_idle_on_launcher(self):
        check, app = firetv._classify(IDLE_TEXT)
        self.assertEqual((check.state, check.power, app), (TvState.IDLE, "on", "launcher"))

    def test_asleep_dozing_dreaming_are_asleep(self):
        for word in ("Asleep", "Dozing", "Dreaming"):
            with self.subTest(word=word):
                check, _ = firetv._classify(IDLE_TEXT.replace("Awake", word))
                self.assertEqual((check.state, check.power), (TvState.ASLEEP, "off"))

    def test_unknown_wakefulness(self):
        check, _ = firetv._classify(IDLE_TEXT.replace("mWakefulness=Awake", "mWakefulness=Weird"))
        self.assertEqual((check.state, check.power), (TvState.UNKNOWN, "unknown"))

    def test_no_focus_is_unknown(self):
        text = "\r\n".join(l for l in IDLE_TEXT.split("\r\n") if "mCurrentFocus" not in l)
        check, app = firetv._classify(text)
        self.assertEqual((check.state, app), (TvState.UNKNOWN, "unknown"))

    def test_empty_media_is_unknown(self):
        text = IDLE_TEXT.split("Sessions Stack")[0]
        check, app = firetv._classify(text)
        self.assertEqual((check.state, app), (TvState.UNKNOWN, "launcher"))

    def test_no_media_session_at_all_is_idle_not_unknown(self):
        text = IDLE_TEXT.split("Sessions Stack")[0] + "Sessions Stack - have 0 sessions:\r\n"
        check, app = firetv._classify(text)
        self.assertEqual((check.state, app), (TvState.IDLE, "launcher"))

    def test_media_service_error_is_unknown(self):
        text = IDLE_TEXT.split("Sessions Stack")[0] + "Can't find service: media_session\r\n"
        check, _ = firetv._classify(text)
        self.assertEqual(check.state, TvState.UNKNOWN)

    def test_focus_after_the_media_marker_is_ignored(self):
        text = (
            "    mWakefulness=Awake\r\nbeamos-1\r\nbeamos-2\r\n"
            "  mCurrentFocus=Window{2f1d3a7 u0 com.netflix.ninja/.Main}\r\n"
            "Sessions Stack - have 0 sessions:\r\n"
        )
        check, app = firetv._classify(text)
        self.assertEqual((check.state, app), (TvState.UNKNOWN, "unknown"))

    def test_wakefulness_after_the_first_marker_is_ignored(self):
        text = "beamos-1\r\n    mWakefulness=Awake\r\nbeamos-2\r\n"
        check, _ = firetv._classify(text)
        self.assertEqual(check.power, "unknown")

    def test_other_app_in_focus_is_busy(self):
        text = IDLE_TEXT.replace("com.amazon.tv.launcher/com.amazon.tv.launcher.Home",
                                 "com.netflix.ninja/.MainActivity")
        check, app = firetv._classify(text)
        self.assertEqual((check.state, app), (TvState.BUSY, "other"))

    def test_playing_other_media_is_busy_even_without_focus(self):
        text = "beamos-1\r\nbeamos-2\r\n" + (
            "Sessions Stack - have 1 sessions:\r\n  package=com.netflix.ninja\r\n  active=true\r\n"
            "  state=PlaybackState {state=PLAYING(3), position=5}\r\n"
        )
        check, app = firetv._classify("    mWakefulness=Awake\r\n" + text)
        self.assertEqual((check.state, app), (TvState.BUSY, "unknown"))

    def test_silk_playing_in_focus_is_busy(self):
        text = IDLE_TEXT.replace("com.amazon.tv.launcher/com.amazon.tv.launcher.Home", "com.amazon.cloud9/.Main")
        text = text.replace("com.amazon.tv.launcher", "com.amazon.cloud9").replace("active=false", "active=true").replace(
            "state=1(STOPPED)", "state=3(PLAYING)")
        check, app = firetv._classify(text)
        self.assertEqual((check.state, app), (TvState.BUSY, "silk"))

    def test_silk_paused_is_idle(self):
        text = IDLE_TEXT.replace("com.amazon.tv.launcher/com.amazon.tv.launcher.Home", "com.amazon.cloud9/.Main")
        text = text.replace("com.amazon.tv.launcher", "com.amazon.cloud9")
        check, app = firetv._classify(text)
        self.assertEqual((check.state, app), (TvState.IDLE, "silk"))

    def test_silk_playing_with_launcher_in_focus_is_idle(self):
        # a Silk session counts only while Silk itself has focus
        text = IDLE_TEXT.replace("com.amazon.tv.launcher\r\n  active=false", "com.amazon.cloud9\r\n  active=true")
        text = text.replace("state=1(STOPPED)", "state=3(PLAYING)")
        check, app = firetv._classify(text)
        self.assertEqual((check.state, app), (TvState.IDLE, "launcher"))


class UrlTests(unittest.TestCase):
    def test_relay_player_url(self):
        self.assertEqual(firetv.player_url(PLAYLIST), PLAYER_PAGE)
        self.assertEqual(firetv.player_url(PLAYLIST.replace(":18763", ":65535")),
                         PLAYER_PAGE.replace(":18763", ":65535"))

    def test_rejections(self):
        h = "cd" * 32
        bad = {
            "https": f"https://192.0.2.1:18763/{h}/live.m3u8",
            "quote": f"http://192.0.2.1:18763/{h}/live.m3u8'",
            "space": f"http://192.0.2.1:18763/{h}/live .m3u8",
            "command": f"http://$(reboot):18763/{h}/live.m3u8",
            "newline": PLAYLIST + "\n",
            "wrong path": f"http://192.0.2.1:18763/{h}/index.m3u8",
            "63 hex": f"http://192.0.2.1:18763/{'cd' * 31}c/live.m3u8",
            "IPv6": f"http://[2001:db8::1]:18763/{h}/live.m3u8",
            "port 99999": f"http://192.0.2.1:99999/{h}/live.m3u8",
        }
        for name, url in bad.items():
            with self.subTest(name=name), self.assertRaises(TvCommandFailed):
                firetv.player_url(url)


class ControllerTests(Base):
    async def test_key_created_once_with_mode_0600_and_reused(self):
        d = self.dir / "fresh"
        d.mkdir()
        ctl = self.controller(str(d))
        pairing = await ctl.start_pairing(HOST)
        path = d / firetv.KEY_FILE
        self.assertTrue(is_private(path))
        first = path.read_bytes()
        await pairing.close()
        pairing = await ctl.start_pairing(HOST)
        await pairing.close()
        self.assertEqual(path.read_bytes(), first)

    async def test_no_state_dir_cannot_pair_or_check(self):
        ctl = self.controller(None)
        self.assertTrue(ctl.needs_pairing(TV))
        with self.assertRaises(TvNeedsPairing):
            await ctl.check(TV)
        with self.assertRaises(PairError):
            await ctl.start_pairing(HOST)
        self.assertEqual(self.tv.connects, 0)

    async def test_missing_key_needs_pairing_without_connecting(self):
        (self.key_dir / firetv.KEY_FILE).unlink()
        ctl = self.controller()
        self.assertTrue(ctl.needs_pairing(TV))
        with self.assertRaises(TvNeedsPairing):
            await ctl.check(TV)
        self.assertEqual(self.tv.connects, 0)

    async def test_unreadable_key_warns_once_and_is_never_overwritten(self):
        self.write_key("not a key: secret-material")
        ctl = self.controller()
        with self.assertLogs("beamos_web", "WARNING") as cm:
            self.assertTrue(ctl.needs_pairing(TV))
            self.assertTrue(ctl.needs_pairing(TV))
            with self.assertRaises(TvNeedsPairing):
                await ctl.check(TV)
        self.assertEqual(len(cm.records), 1)
        self.assertNotIn("secret-material", cm.output[0])
        with self.assertRaises(PairError):
            await ctl.start_pairing(HOST)
        self.assertEqual((self.key_dir / firetv.KEY_FILE).read_text(), "not a key: secret-material")

    async def test_refused_key_needs_pairing_and_never_prompts(self):
        self.tv.key_ok = False
        self.tv.prompt = "silent"
        ctl = self.controller()
        with self.assertRaises(TvNeedsPairing):
            await ctl.check(TV)
        self.assertTrue(ctl.needs_pairing(TV))
        self.assertEqual(self.tv.prompts, 0)

    async def test_check_reads_state_and_logs_without_package(self):
        self.tv.sessions = [("com.netflix.ninja", True, 3)]
        self.tv.focus = firetv.LAUNCHER
        ctl = self.controller()
        with self.assertLogs("beamos_web", "INFO") as cm:
            check = await ctl.check(TV)
        self.assertEqual(check.state, TvState.BUSY)
        self.assertEqual(cm.output, ["INFO:beamos_web:tv=den state=busy power=on app=launcher"])
        self.assertNotIn("netflix", cm.output[0])

    async def test_wake_until_awake(self):
        self.tv.wakefulness = "Asleep"
        await self.controller().wake(TV)
        self.assertEqual(self.tv.wakefulness, "Awake")
        self.assertIn(firetv._WAKE, self.tv.commands)

    async def test_wake_never_awake_fails(self):
        self.tv.wakefulness = "Asleep"
        self.tv.wake_works = False
        with self.assertRaises(TvCommandFailed):
            await self.controller().wake(TV)

    async def test_wake_awake_without_focus_is_fine(self):
        self.tv.focus = None
        self.tv.wakefulness = "Asleep"
        start = self.clock.now
        await self.controller().wake(TV)
        self.assertGreaterEqual(self.clock.now - start, 10)

    async def test_launch_opens_and_waits_for_playing(self):
        self.tv.on_open = lambda url: self.tv.set_page(peer=HOST, page=2000.0, state="playing")
        ctl = self.controller()
        check = await ctl.launch_if_idle(TV, PLAYLIST)
        self.assertEqual(check.state, TvState.IDLE)
        self.assertEqual(self.tv.opened, [PLAYER_PAGE])
        self.assertTrue(all(PLAYER_URL.fullmatch(u) for u in self.tv.opened))
        await ctl._sounds[TV.id]

    async def test_launch_skipped_when_busy(self):
        self.tv.focus = "com.netflix.ninja"
        check = await self.controller().launch_if_idle(TV, PLAYLIST)
        self.assertEqual(check.state, TvState.BUSY)
        self.assertEqual(self.tv.opened, [])

    async def test_launch_without_page_cleans_up(self):
        with self.assertRaises(TvCommandFailed):
            await self.controller().launch_if_idle(TV, PLAYLIST)
        self.assertEqual(self.tv.opened, [PLAYER_PAGE])
        self.assertIn("HOME", self.tv.keys)
        self.assertEqual(self.tv.focus, firetv.LAUNCHER)

    async def test_launch_page_error_cleans_up_and_fails(self):
        self.tv.on_open = lambda url: self.tv.set_page(peer=HOST, page=2000.0, state="error")
        with self.assertRaises(TvCommandFailed):
            await self.controller().launch_if_idle(TV, PLAYLIST)
        self.assertIn("HOME", self.tv.keys)

    async def test_launch_page_left_while_opening_returns_at_once(self):
        self.tv.on_open = lambda url: self.tv.set_page(peer=HOST, page=2000.0, state="left")
        start = self.clock.now
        await self.controller().launch_if_idle(TV, PLAYLIST)
        self.assertLess(self.clock.now - start, 1)

    async def test_launch_failed_open_fails(self):
        self.tv.open_error = True
        with self.assertRaises(TvCommandFailed):
            await self.controller().launch_if_idle(TV, PLAYLIST)

    async def test_playback_playing_reports_position(self):
        self.tv.set_page(peer=HOST, page=2000.0, state="playing", position=42.5)
        result = await self.controller().playback(TV, PLAYLIST)
        self.assertEqual((result.state, result.position), ("playing", 42.5))

    async def test_paused_with_other_app_in_focus_stops_with_one_focus_read(self):
        self.tv.set_page(peer=HOST, page=2000.0, state="paused")
        self.tv.focus = "com.netflix.ninja"
        result = await self.controller().playback(TV, PLAYLIST)
        self.assertEqual(result.state, "stopped")
        self.assertEqual(self.tv.commands, [firetv._FOCUS])

    async def test_left_or_hidden_stops_without_adb(self):
        for kwargs in ({"state": "left", "visible": False}, {"state": "playing", "visible": False}):
            with self.subTest(kwargs=kwargs):
                ctl = self.controller()
                ctl._ours.add(TV.id)  # our own page: no focus read needed
                self.tv.commands.clear()
                self.tv.set_page(peer=HOST, page=2000.0, **kwargs)
                result = await ctl.playback(TV, PLAYLIST)
                self.assertEqual(result.state, "stopped")
                self.assertEqual(self.tv.commands, [])

    async def test_left_not_ours_with_launcher_stops_with_one_focus_read(self):
        self.tv.focus = firetv.LAUNCHER
        self.tv.set_page(peer=HOST, page=2000.0, state="left")
        result = await self.controller().playback(TV, PLAYLIST)
        self.assertEqual(result.state, "stopped")
        self.assertEqual(self.tv.commands, [firetv._FOCUS])

    async def test_hidden_loading_page_is_buffering(self):
        self.tv.set_page(peer=HOST, page=2000.0, state="loading", visible=False)
        result = await self.controller().playback(TV, PLAYLIST)
        self.assertEqual((result.state, self.tv.commands), ("buffering", []))

    async def test_stale_report_falls_back_to_focus(self):
        self.tv.live = False
        self.tv.set_page(peer=HOST, page=2000.0, state="playing")
        self.clock.now += 16
        ctl = self.controller()
        self.tv.focus = firetv.SILK
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).state, "gone")
        self.tv.focus = firetv.LAUNCHER
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).state, "stopped")

    async def test_relay_blind_then_back_waits_before_judging(self):
        ctl = self.controller()
        self.tv.relay_down = True
        with self.assertRaises(TvUnreachable):
            await ctl.playback(TV, PLAYLIST)
        self.tv.relay_down = False
        self.tv.page = None  # the relay is back but no page has reported yet
        with self.assertRaises(TvUnreachable):
            await ctl.playback(TV, PLAYLIST)
        self.clock.now += 15
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).state, "stopped")

    async def test_two_tvs_on_one_relay_do_not_share_reports(self):
        tv_b = FakeFireTv(HOST_B, clock=self.clock)
        tv_b.focus = firetv.LAUNCHER

        async def connect(host, *args, **kwargs):
            return await (tv_b if host == HOST_B else self.tv).connect(host, *args)

        self.tv.focus = firetv.SILK
        tv_b.set_page(peer=HOST_B, page=2000.0, state="playing")
        ctl = self.controller(connect=connect)
        ctl.use_relay(tv_b.relay_current)  # one relay, and it currently holds B's report
        with self.assertLogs("beamos_web", "INFO") as cm:
            result = await ctl.playback(TV, PLAYLIST)
        self.assertEqual(result.state, "gone")  # B's playing page is not A's
        self.assertEqual(sum("report=other_address" in line for line in cm.output), 1)

    async def test_old_page_left_after_replay_is_ignored(self):
        self.tv.set_page(peer=HOST, page=1000.0, state="playing")
        self.tv.focus = firetv.SILK
        ctl = self.controller()
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).state, "playing")
        self.tv.on_open = lambda url: self.tv.set_page(peer=HOST, page=2000.0, state="playing")
        await ctl.replay(TV, PLAYLIST)
        self.tv.set_page(peer=HOST, page=1000.0, state="left")  # the old tab reports its end
        self.assertNotEqual((await ctl.playback(TV, PLAYLIST)).state, "stopped")
        self.tv.set_page(peer=HOST, page=2000.0, state="playing")
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).state, "playing")
        await ctl._sounds[TV.id]

    async def test_replay_baseline_keeps_the_cached_page_when_relay_shows_another_tv(self):
        # the relay holds TV B's report now; A's last own page (3000) is only in our cache
        self.tv.set_page(peer=HOST, page=3000.0, state="playing")
        ctl = self.controller()
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).state, "playing")
        self.tv.set_page(peer=HOST_B, page=2500.0, state="playing")
        self.tv.focus = firetv.SILK
        self.tv.on_open = lambda url: self.tv.set_page(peer=HOST, page=4000.0, state="playing")
        await ctl.replay(TV, PLAYLIST)
        self.tv.set_page(peer=HOST, page=3000.0, state="left")  # A's old page must not stop the new cast
        self.assertNotEqual((await ctl.playback(TV, PLAYLIST)).state, "stopped")
        await ctl._sounds[TV.id]

    async def test_recoveries_reported_once_per_change(self):
        ctl = self.controller()
        self.tv.set_page(peer=HOST, page=2000.0, state="playing", recoveries=2)
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).events, ("page_recoveries:2",))
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).events, ())

    async def test_press_only_when_loaded_muted_and_silk(self):
        self.tv.focus = firetv.SILK
        self.tv.set_page(peer=HOST, page=2000.0, state="playing", muted=True)
        with self.assertLogs("beamos_web", "INFO") as cm:
            await self.controller()._sound_steps(TV, PLAYLIST)
        self.assertEqual(self.tv.keys, ["PLAY_PAUSE"])
        self.assertIn("tv=den sound=on", cm.output[-1])

    async def test_no_press_when_silk_is_not_in_focus(self):
        self.tv.focus = firetv.LAUNCHER
        self.tv.set_page(peer=HOST, page=2000.0, state="playing", muted=True)
        with self.assertLogs("beamos_web", "INFO") as cm:
            await self.controller()._sound_steps(TV, PLAYLIST)
        self.assertEqual(self.tv.keys, [])
        self.assertIn("sound=skipped", cm.output[-1])

    async def test_no_second_press_on_an_old_report(self):
        self.tv.focus = firetv.SILK
        self.tv.press_unmutes = False
        self.tv.live = False
        self.tv.set_page(peer=HOST, page=2000.0, state="playing", muted=True)
        with self.assertLogs("beamos_web", "WARNING") as cm:
            await self.controller()._sound_steps(TV, PLAYLIST)
        self.assertEqual(self.tv.keys, ["PLAY_PAUSE"])
        self.assertIn("sound=failed", cm.output[-1])

    async def test_retry_needs_fresh_muted_report_and_stops_after_three(self):
        self.tv.focus = firetv.SILK
        self.tv.press_unmutes = False
        self.tv.set_page(peer=HOST, page=2000.0, state="playing", muted=True)
        with self.assertLogs("beamos_web", "WARNING") as cm:
            await self.controller()._sound_steps(TV, PLAYLIST)
        self.assertEqual(self.tv.keys, ["PLAY_PAUSE"] * 3)
        self.assertIn("sound=failed", cm.output[-1])

    async def test_unmute_seen_between_two_polls_after_a_press_is_sound_on(self):
        # the page stays muted for a poll after the press, then unmutes: that is success, not a failed try
        self.tv.focus = firetv.SILK
        self.tv.press_unmutes = False
        self.tv.unmute_after_press_pending = 3
        self.tv.set_page(peer=HOST, page=2000.0, state="playing", muted=True)
        with self.assertLogs("beamos_web", "INFO") as cm:
            await self.controller()._sound_steps(TV, PLAYLIST)
        self.assertEqual(self.tv.keys, ["PLAY_PAUSE"])
        self.assertIn("tv=den sound=on", cm.output[-1])

    async def test_the_sound_press_is_the_play_pause_key(self):
        self.assertEqual(firetv._PLAY_PAUSE, "input keyevent KEYCODE_MEDIA_PLAY_PAUSE")

    async def test_a_press_whose_reply_is_lost_is_not_repeated_once_the_sound_is_on(self):
        # a second press would pause the video
        self.tv.focus = firetv.SILK
        self.tv.drop_press_replies = 1
        self.tv.set_page(peer=HOST, page=2000.0, state="playing", muted=True)
        with self.assertLogs("beamos_web", "INFO") as cm:
            await self.controller()._sound_steps(TV, PLAYLIST)
        self.assertEqual(self.tv.keys, ["PLAY_PAUSE"])
        self.assertEqual(self.tv.page["state"], "playing")
        self.assertIn("tv=den sound=on", cm.output[-1])

    async def test_a_press_whose_success_is_never_reported_is_not_repeated(self):
        self.tv.focus = firetv.SILK
        self.tv.drop_press_replies = 1
        self.tv.live = False  # the muted report from before the press stays the last one
        self.tv.press_unmutes = False
        self.tv.set_page(peer=HOST, page=2000.0, state="playing", muted=True)
        with self.assertLogs("beamos_web", "WARNING") as cm:
            await self.controller()._sound_steps(TV, PLAYLIST)
        self.assertEqual(self.tv.keys, ["PLAY_PAUSE"])
        self.assertIn("sound=failed", cm.output[-1])

    async def test_a_try_that_could_not_reach_the_tv_waits_a_gap_before_the_next(self):
        self.tv.focus = firetv.SILK
        self.tv.set_page(peer=HOST, page=2000.0, state="playing", muted=True)
        ctl = self.controller()
        real = ctl._guarded
        calls: list[float] = []

        async def flaky(tv, command):
            calls.append(self.clock.now)
            if len(calls) == 1:
                raise TvUnreachable("adb command failed")
            return await real(tv, command)

        with mock.patch.object(ctl, "_guarded", flaky):
            await ctl._sound_steps(TV, PLAYLIST)
        self.assertGreaterEqual(calls[1] - calls[0], firetv.SOUND_GAP)

    async def test_launch_unmutes_and_end_takes_focus_home(self):
        self.tv.on_open = lambda url: self.tv.set_page(peer=HOST, page=2000.0, state="playing", muted=True)
        ctl = self.controller()
        with self.assertLogs("beamos_web", "INFO") as cm:
            await ctl.launch_if_idle(TV, PLAYLIST)
            await ctl._sounds[TV.id]
            await ctl.home(TV)
        self.assertEqual(self.tv.keys, ["PLAY_PAUSE", "HOME"])
        self.assertTrue(any(line.endswith("tv=den sound=on") for line in cm.output))
        self.assertTrue(any(line.endswith("tv=den home=sent") for line in cm.output))

    async def test_home_for_a_page_we_do_not_own_connects_nothing(self):
        await self.controller().end(TV)
        self.assertEqual(self.tv.connects, 0)

    async def test_adb_unreachable_is_unreachable(self):
        self.tv.unreachable = True
        self.tv.set_page(peer=HOST, page=2000.0, state="playing")
        self.tv.live = False
        self.clock.now += 16
        with self.assertRaises(TvUnreachable):
            await self.controller().playback(TV, PLAYLIST)

    async def test_no_log_holds_token_url_or_key(self):
        self.tv.on_open = lambda url: self.tv.set_page(peer=HOST, page=2000.0, state="playing", muted=True)
        ctl = self.controller()
        key_line = PEM.splitlines()[1]
        with self.assertLogs(level=logging.DEBUG) as cm:
            await ctl.launch_if_idle(TV, PLAYLIST)
            await ctl._sounds[TV.id]
            await ctl.home(TV)
        text = "\n".join(cm.output)
        self.assertNotIn("cd" * 32, text)
        self.assertNotIn(PLAYLIST, text)
        self.assertNotIn(key_line, text)

    async def test_pairing_allow_then_remembered(self):
        self.tv.key_ok = False
        self.tv.prompt = "allow"
        ctl = self.controller()
        with self.assertRaises(TvNeedsPairing):
            await ctl.check(TV)
        pairing = await ctl.start_pairing(HOST)
        self.assertTrue(await self.until_approved(pairing))
        self.assertFalse(ctl.needs_pairing(TV))
        self.assertTrue(self.tv.key_ok)

    async def test_pairing_refused(self):
        self.tv.key_ok = False
        self.tv.prompt = "refuse"
        pairing = await self.controller().start_pairing(HOST)
        await self.until_refused(pairing, "pairing_refused")

    async def test_pairing_not_approved_in_time(self):
        self.tv.key_ok = False
        self.tv.prompt = "silent"
        pairing = await self.controller().start_pairing(HOST)
        await self.until_refused(pairing, "pairing_not_approved")

    async def test_pairing_allowed_once_is_not_remembered(self):
        self.tv.key_ok = False
        self.tv.prompt = "allow"
        self.tv.remember = False
        pairing = await self.controller().start_pairing(HOST)
        await self.until_refused(pairing, "pairing_not_remembered")

    async def test_pairing_with_key_already_accepted(self):
        pairing = await self.controller().start_pairing(HOST)
        self.assertTrue(await self.until_approved(pairing))

    async def test_pairing_unreachable(self):
        self.tv.unreachable = True
        with self.assertRaises(TvUnreachable):
            await self.controller().start_pairing(HOST)

    async def test_cancelled_start_pairing_cancels_the_connect(self):
        started = asyncio.Event()
        cancelled = []

        async def hang(host, signer, on_prompt, timeout):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        ctl = self.controller(connect=hang)
        waiting = asyncio.create_task(ctl.start_pairing(HOST))
        await started.wait()
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        await asyncio.sleep(0)
        self.assertEqual(cancelled, [True])

    async def test_close_retrieves_a_failed_verify_so_asyncio_stays_quiet(self):
        self.tv.key_ok = False
        self.tv.prompt = "allow"
        self.tv.remember = False
        pairing = await self.controller().start_pairing(HOST)
        for _ in range(200):
            if pairing._verify is not None and pairing._verify.done():
                break
            await pairing.approved()
            await asyncio.sleep(0.01)
        verify = pairing._verify
        self.assertIsNotNone(verify)
        await pairing.close()
        self.assertFalse(verify._log_traceback)


class AdbdTests(Base):
    """The default _adb_connect against a fake device that speaks real ADB packets."""

    async def asyncSetUp(self) -> None:
        self.pub = serialization.load_pem_private_key(PEM.encode(), None).public_key()
        self.other = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
        self.ticks = 0
        self.ticker = asyncio.create_task(self._tick())
        self.addAsyncCleanup(self._stop_ticker)

    async def _tick(self) -> None:
        while True:
            self.ticks += 1
            await asyncio.sleep(0.005)

    async def _stop_ticker(self) -> None:
        self.ticker.cancel()

    async def _device(self, **kw) -> FakeAdbd:
        dev = FakeAdbd(**kw)
        await dev.start()
        self.addAsyncCleanup(dev.stop)
        return dev

    def _ctl(self, port: int) -> firetv.FireTvController:
        return firetv.FireTvController(
            str(self.key_dir), connect=functools.partial(firetv._adb_connect, port=port),
            approval_ttl=0.3, verify_gap=0.01)

    def _tv_at(self) -> SimpleNamespace:
        return SimpleNamespace(id="loop", name="Loop", host="127.0.0.1", kind="firetv")

    async def test_known_key_runs_shell_on_real_packets(self):
        dev = await self._device(accept=self.pub, output=IDLE_TEXT)
        check = await self._ctl(dev.port).check(self._tv_at())
        self.assertEqual(check.state, TvState.IDLE)
        self.assertEqual(dev.public_keys, 0)

    async def test_unknown_key_without_prompt_never_sends_public_key(self):
        dev = await self._device(accept=self.other, prompt="allow")
        with self.assertRaises(TvNeedsPairing):
            await self._ctl(dev.port).check(self._tv_at())
        await asyncio.sleep(0.05)
        self.assertEqual(dev.public_keys, 0)

    async def test_pairing_allowed_on_the_tv(self):
        dev = await self._device(accept=None, prompt="allow", remember=True, output=IDLE_TEXT)
        ctl = self._ctl(dev.port)
        pairing = await ctl.start_pairing("127.0.0.1")
        for _ in range(300):
            if await pairing.approved():
                break
            await asyncio.sleep(0.01)
        else:
            self.fail("not approved")
        self.assertEqual(dev.public_keys, 1)
        self.assertEqual((await ctl.check(self._tv_at())).state, TvState.IDLE)

    async def test_pairing_refused_by_closing_keeps_the_loop_responsive(self):
        dev = await self._device(accept=None, prompt="refuse")
        before = self.ticks
        pairing = await self._ctl(dev.port).start_pairing("127.0.0.1")
        for _ in range(300):
            try:
                await pairing.approved()
            except ApprovalError as exc:
                self.assertEqual(exc.code, "pairing_refused")
                break
            await asyncio.sleep(0.01)
        else:
            self.fail("no refusal")
        self.assertGreater(self.ticks - before, 1)

    async def test_pairing_silent_device_times_out(self):
        dev = await self._device(accept=None, prompt="silent")
        pairing = await self._ctl(dev.port).start_pairing("127.0.0.1")
        for _ in range(300):
            try:
                await pairing.approved()
            except ApprovalError as exc:
                self.assertEqual(exc.code, "pairing_not_approved")
                break
            await asyncio.sleep(0.01)
        else:
            self.fail("no timeout")

    async def test_tv_closing_after_open_is_unreachable_and_loop_runs(self):
        dev = await self._device(accept=self.pub, close_after_open=True)
        before = self.ticks
        with self.assertRaises(TvUnreachable):
            await self._ctl(dev.port).check(self._tv_at())
        await asyncio.sleep(0.02)
        self.assertGreater(self.ticks, before)

    async def test_nothing_listening_is_unreachable(self):
        dev = await self._device(accept=self.pub)
        port = dev.port
        await dev.stop()
        with self.assertRaises(TvUnreachable):
            await self._ctl(port).check(self._tv_at())

    async def test_endless_shell_output_gives_no_serial_promptly(self):
        dev = await self._device(accept=self.pub, endless=True)
        reads = []
        original = firetv._Transport.bulk_read

        async def counting(transport, numbytes, timeout_s):
            data = await original(transport, numbytes, timeout_s)
            reads.append(len(data))
            return data

        started = time.monotonic()
        with mock.patch.object(firetv._Transport, "bulk_read", counting):
            async with asyncio.timeout(4):
                self.assertIsNone(await self._ctl(dev.port).serial("127.0.0.1"))
        self.assertLess(time.monotonic() - started, 4)
        self.assertLessEqual(sum(reads), firetv.MAX_SERIAL_READ + max(reads))

    async def test_trusted_key_reads_the_serial(self):
        dev = await self._device(accept=self.pub, output="FAKE0001\r\n")
        self.assertEqual(await self._ctl(dev.port).serial("127.0.0.1"), "FAKE0001")

    async def test_overlong_serial_is_rejected(self):
        dev = await self._device(accept=self.pub, output="x" * 81 + "\r\n")
        self.assertIsNone(await self._ctl(dev.port).serial("127.0.0.1"))

    async def test_other_key_gets_no_serial_and_never_gets_our_public_key(self):
        dev = await self._device(accept=self.other, prompt="allow", output="FAKE0001\r\n")
        self.assertIsNone(await self._ctl(dev.port).serial("127.0.0.1"))
        await asyncio.sleep(0.05)
        self.assertEqual(dev.public_keys, 0)


class FakeRelay:
    """The relay as CastManager sees it: one stream at a time, reported through the TV's page."""

    def __init__(self, tv: FakeFireTv) -> None:
        self.tv = tv
        self.count = 0
        self.stream: str | None = None
        self.stops: list[str] = []

    async def start(self, url: Any) -> dict:
        self.count += 1
        self.stream = f"stream-{self.count}"
        return {"streamId": self.stream, "state": "starting"}

    async def current(self) -> dict:
        if self.stream is None:
            return {"state": "idle", "streamId": None, "playlistUrl": None, "error": None}
        body = {"state": "ready", "streamId": self.stream, "playlistUrl": PLAYLIST, "error": None}
        body.update(await self.tv.relay_current())
        return body

    async def stop(self, stream_id: str) -> dict:
        self.stops.append(stream_id)
        if stream_id != self.stream:
            raise RelayError("stream_changed")
        self.stream = None
        return {"state": "idle"}


class RecoveryTests(Base):
    """Our own HOME, cancelled launches, timeouts and the classifier's Silk rule."""

    async def test_our_home_is_not_read_as_the_viewer_leaving(self):
        self.tv.focus = firetv.SILK
        self.tv.set_page(peer=HOST, page=1000.0, state="playing")
        ctl = self.controller()
        ctl._ours.add(TV.id)
        await ctl.end(TV)
        self.assertIn(TV.id, ctl._parked)
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).state, "gone")  # our left page, launcher in front

    async def test_parked_with_another_app_in_front_is_stopped(self):
        ctl = self.controller()
        ctl._parked.add(TV.id)
        self.tv.focus = "com.netflix.ninja"
        self.tv.set_page(peer=HOST, page=1000.0, state="left", visible=False)
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).state, "stopped")

    async def test_a_fresh_visible_page_ends_parking(self):
        ctl = self.controller()
        ctl._parked.add(TV.id)
        self.tv.set_page(peer=HOST, page=2000.0, state="playing")
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).state, "playing")
        self.assertNotIn(TV.id, ctl._parked)

    async def test_check_clears_parking(self):
        ctl = self.controller()
        ctl._parked.add(TV.id)
        await ctl.check(TV)
        self.assertNotIn(TV.id, ctl._parked)

    async def test_home_skipped_when_our_page_is_already_gone(self):
        self.tv.focus = firetv.SILK
        self.tv.set_page(peer=HOST, page=1000.0, state="left", visible=False)
        ctl = self.controller()
        ctl._ours.add(TV.id)
        with self.assertLogs("beamos_web", "INFO") as cm:
            await ctl.end(TV)
        self.assertEqual(self.tv.keys, [])
        self.assertNotIn(TV.id, ctl._ours)
        self.assertTrue(any(line.endswith("home=skipped") for line in cm.output))

    async def test_ours_is_kept_when_the_tv_cannot_be_reached(self):
        ctl = self.controller()
        ctl._ours.add(TV.id)
        self.tv.unreachable = True
        with self.assertRaises(TvUnreachable):
            await ctl.end(TV)
        self.assertIn(TV.id, ctl._ours)

    async def test_baseline_is_read_before_the_state_check(self):
        self.tv.focus = "com.netflix.ninja"  # busy: the launch will not happen, but the baseline must come first
        order: list[str] = []
        real_current = self.tv.relay_current

        async def relay_then_note():
            order.append("relay")
            return await real_current()

        ctl = self.controller()
        ctl.use_relay(relay_then_note)
        real_run = self.tv.run

        def run_and_note(command):
            if command == firetv._STATE:
                order.append("state")
            return real_run(command)

        self.tv.run = run_and_note
        await ctl.launch_if_idle(TV, PLAYLIST)
        self.assertLess(order.index("relay"), order.index("state"))

    async def test_ours_is_set_as_soon_as_the_page_is_opened(self):
        ctl = self.controller()
        ctl._poll = 0.05  # real waits here, so the launch is still waiting while the test looks
        ctl._sleep = asyncio.sleep
        task = asyncio.create_task(ctl.launch_if_idle(TV, PLAYLIST))  # nothing reports: the launch waits
        for _ in range(200):
            if self.tv.opened:
                break
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.01)
        self.assertIn(TV.id, ctl._ours)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await ctl.close()

    async def test_cancel_during_a_first_launch_closes_our_page_once(self):
        ctl = self.controller()
        await ctl.check(TV)  # the cast's first launch: check() marks it, as _job does before launching
        task = asyncio.create_task(ctl.launch_if_idle(TV, PLAYLIST))
        for _ in range(200):
            if self.tv.opened:
                break
            await asyncio.sleep(0.005)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await ctl.close()
        self.assertEqual(self.tv.keys, ["HOME"])
        self.assertEqual(self.tv.focus, firetv.LAUNCHER)

    async def test_cancel_during_a_recovery_relaunch_keeps_the_page(self):
        self.tv.focus = firetv.SILK
        self.tv.set_page(peer=HOST, page=1000.0, state="playing")
        ctl = self.controller()
        ctl._ours.add(TV.id)
        await ctl.end(TV)  # parks the TV: the relaunch's page is ours and must survive a cancel
        keys_before = list(self.tv.keys)
        task = asyncio.create_task(ctl.launch_if_idle(TV, PLAYLIST))
        for _ in range(200):
            if len(self.tv.opened) == 1:
                break
            await asyncio.sleep(0.005)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await ctl.close()
        self.assertEqual(self.tv.keys, keys_before)

    async def test_page_wait_ends_inside_the_launch_budget(self):
        ctl = self.controller(page_wait=40.0)
        start = self.clock.now
        with self.assertRaises(TvCommandFailed):
            await ctl.launch_if_idle(TV, PLAYLIST)
        self.assertLessEqual(self.clock.now - start, firetv.LAUNCH_BUDGET + 1)

    def test_silk_with_a_buffering_session_is_busy(self):
        text = IDLE_TEXT.replace("com.amazon.tv.launcher/com.amazon.tv.launcher.Home", "com.amazon.cloud9/.Main")
        text = text.replace("com.amazon.tv.launcher", "com.amazon.cloud9").replace("active=false", "active=true").replace(
            "state=1(STOPPED)", "state=6(BUFFERING)")
        check, app = firetv._classify(text)
        self.assertEqual((check.state, app), (TvState.BUSY, "silk"))


class CastIntegrationTests(Base):
    """The real CastManager over FireTvController and FakeFireTv, with short intervals and the fake clock."""

    def manager(self, ctl, relay, **kw) -> CastManager:
        opts = dict(ready_timeout=2.0, poll_interval=0.01, tv_timeout=5.0, clock=self.clock, monitor_interval=0.01,
                    stall_after=20.0, recover_first=0.01, recover_max_delay=0.02, recover_timeout=600.0,
                    confirm_after=15.0, settle_after=30.0, flap_heals=50)
        opts.update(kw)
        manager = CastManager(relay, ctl, [TV], **opts)
        self.addAsyncCleanup(manager.close)
        return manager

    async def wait_until(self, predicate, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                self.fail("timed out waiting")
            await asyncio.sleep(0.005)

    def page_on_open(self, reports_on=lambda n: True) -> None:
        def on_open(url: str) -> None:
            n = len(self.tv.opened)
            if reports_on(n):
                self.tv.set_page(peer=HOST, page=1000.0 * (n + 1), state="playing")

        self.tv.on_open = on_open

    async def play(self, manager) -> None:
        manager.start(TV.id, "https://example.com/show", owner="viewer")
        await self.wait_until(lambda: manager.snapshot()["phase"] == "playing")

    def stall(self) -> None:
        self.tv.live = False  # the page stops reporting; its last report ages on the clock
        self.clock.now += 16

    async def test_stall_then_a_relaunch_that_never_reports_then_one_that_does(self):
        self.page_on_open(reports_on=lambda n: n != 2)
        ctl = self.controller()
        relay = FakeRelay(self.tv)
        ctl.use_relay(relay.current)
        manager = self.manager(ctl, relay)
        await self.play(manager)
        self.stall()
        await self.wait_until(lambda: manager.snapshot()["phase"] == "playing" and len(self.tv.opened) == 3)
        self.assertEqual(relay.stops, [])
        self.assertEqual(len(self.tv.opened), 3)

    async def test_clients_hook_failing_once_after_end_still_recovers(self):
        calls: list[int] = []

        async def before_launch():
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("relay refused the device list")

        self.page_on_open()
        ctl = self.controller()
        relay = FakeRelay(self.tv)
        ctl.use_relay(relay.current)
        manager = self.manager(ctl, relay, before_launch=before_launch)
        await self.play(manager)
        self.stall()
        await self.wait_until(lambda: manager.snapshot()["phase"] == "playing" and len(self.tv.opened) == 2)
        self.assertEqual(relay.stops, [])
        self.assertGreaterEqual(len(calls), 3)

    async def test_viewer_home_back_or_another_app_while_playing_ends_the_cast(self):
        cases = {
            "home": (firetv.LAUNCHER, "left", False),
            "back": (firetv.SILK, "left", False),
            "other app": ("com.netflix.ninja", "playing", False),
        }
        for name, (focus, state, visible) in cases.items():
            with self.subTest(name=name):
                self.tv = FakeFireTv(HOST, clock=self.clock)
                self.page_on_open()
                ctl = self.controller()
                relay = FakeRelay(self.tv)
                ctl.use_relay(relay.current)
                manager = self.manager(ctl, relay)
                await self.play(manager)
                self.tv.focus = focus
                self.tv.set_page(peer=HOST, page=2000.0, state=state, visible=visible)
                await self.wait_until(lambda: manager.snapshot()["phase"] == "ended")
                keys, opened = list(self.tv.keys), list(self.tv.opened)
                await asyncio.sleep(0.05)
                self.assertEqual((self.tv.keys, self.tv.opened), (keys, opened))
                self.assertEqual(self.tv.keys, [])
                await manager.close()

    async def back_on_our_page(self, focus: str = firetv.SILK):
        """Plays, then the viewer presses Back: the page reports left while it is still visible."""
        self.page_on_open()
        ctl = self.controller()
        relay = FakeRelay(self.tv)
        ctl.use_relay(relay.current)
        manager = self.manager(ctl, relay)
        await self.play(manager)
        self.tv.focus = focus
        self.tv.set_page(peer=HOST, page=2000.0, state="left", visible=True)
        return ctl, relay, manager

    async def test_back_on_our_page_ends_the_cast_and_sends_one_home(self):
        with self.assertLogs("beamos_web", "INFO") as cm:
            ctl, relay, manager = await self.back_on_our_page()
            await self.wait_until(lambda: manager.snapshot()["phase"] == "ended" and self.tv.keys)
            await asyncio.sleep(0.05)
        self.assertEqual(self.tv.keys, ["HOME"])
        self.assertEqual(self.tv.focus, firetv.LAUNCHER)
        self.assertEqual(len(self.tv.opened), 1)
        self.assertEqual(relay.stops, ["stream-1"])
        self.assertTrue(any(line.endswith("tv=den home=sent") for line in cm.output))

    async def test_back_then_another_app_in_front_sends_nothing(self):
        for focus in ("com.netflix.ninja", firetv.LAUNCHER):
            with self.subTest(focus=focus):
                self.tv = FakeFireTv(HOST, clock=self.clock)
                ctl, relay, manager = await self.back_on_our_page(focus)
                await self.wait_until(lambda: manager.snapshot()["phase"] == "ended")
                await asyncio.sleep(0.05)
                self.assertEqual(self.tv.keys, [])
                self.assertEqual(self.tv.focus, focus)

    async def test_back_with_a_tv_that_does_not_answer_ends_the_cast_the_same_way(self):
        with self.assertLogs("beamos_web", "INFO") as cm:
            ctl, relay, manager = await self.back_on_our_page()
            self.tv.unreachable = True
            await self.wait_until(lambda: any("home=failed" in line for line in cm.output))
        self.assertEqual(manager.snapshot()["phase"], "ended")
        self.assertIsNone(manager.snapshot()["error"])
        self.assertEqual(relay.stops, ["stream-1"])

    async def test_a_new_cast_after_back_is_never_closed_by_the_old_home(self):
        ctl, relay, manager = await self.back_on_our_page()
        async with ctl._locks[TV.id]:  # the old HOME waits here until the new cast has begun
            await self.wait_until(lambda: manager.snapshot()["phase"] == "ended" and relay.stops)
            manager.start(TV.id, "https://example.com/next", owner="viewer")
            await self.wait_until(lambda: ctl._casts.get(TV.id) == 2)
        await self.wait_until(lambda: manager.snapshot()["phase"] == "playing")
        await asyncio.sleep(0.05)
        self.assertEqual(self.tv.keys, [])
        self.assertEqual(self.tv.focus, firetv.SILK)

    async def test_stop_right_after_back_returns_to_the_home_screen(self):
        self.page_on_open()
        ctl = self.controller()
        await ctl.launch_if_idle(TV, PLAYLIST)
        self.tv.set_page(peer=HOST, page=2000.0, state="left", visible=True)
        await ctl.end(TV)
        self.assertEqual(self.tv.keys, ["HOME"])

    async def test_viewer_opens_another_app_during_recovery_ends_it(self):
        def on_open(url: str) -> None:
            n = len(self.tv.opened)
            if n == 1:
                self.tv.set_page(peer=HOST, page=2000.0, state="playing")
            else:
                self.tv.focus = "com.netflix.ninja"  # the viewer opens another app while we relaunch

        self.tv.on_open = on_open
        ctl = self.controller()
        relay = FakeRelay(self.tv)
        ctl.use_relay(relay.current)
        manager = self.manager(ctl, relay)
        await self.play(manager)
        self.stall()
        await self.wait_until(lambda: manager.snapshot()["phase"] == "ended")
        keys, opened = list(self.tv.keys), list(self.tv.opened)
        await asyncio.sleep(0.05)
        self.assertEqual((self.tv.keys, self.tv.opened), (keys, opened))
        self.assertEqual(relay.stops, [f"stream-1"])

    async def test_cancel_during_the_first_launch_sends_home_once(self):
        self.tv.on_open = None  # nothing reports: the launch is still waiting when we cancel
        ctl = self.controller()
        relay = FakeRelay(self.tv)
        ctl.use_relay(relay.current)
        manager = self.manager(ctl, relay)
        manager.start(TV.id, "https://example.com/show", owner="viewer")
        await self.wait_until(lambda: len(self.tv.opened) == 1)
        await manager.cancel()
        await ctl.close()
        self.assertEqual(self.tv.keys, ["HOME"])
        self.assertEqual(self.tv.focus, firetv.LAUNCHER)

    async def test_close_during_a_recovery_relaunch_sends_no_home(self):
        self.page_on_open(reports_on=lambda n: n != 2)
        ctl = self.controller()
        relay = FakeRelay(self.tv)
        ctl.use_relay(relay.current)
        saved: list = []
        manager = self.manager(ctl, relay, persist=saved.append)
        await self.play(manager)
        self.stall()
        await self.wait_until(lambda: len(self.tv.opened) == 2)
        keys_before = list(self.tv.keys)
        await manager.close()
        self.assertEqual(self.tv.keys, keys_before)
        self.assertEqual(relay.stops, [])

    async def closed_mid_recovery(self):
        """Play, stall into a relaunch, then close: the TV is left on the launcher with a left page."""
        self.page_on_open(reports_on=lambda n: n != 2)
        ctl = self.controller()
        relay = FakeRelay(self.tv)
        ctl.use_relay(relay.current)
        manager = self.manager(ctl, relay)
        await self.play(manager)
        self.stall()
        await self.wait_until(lambda: len(self.tv.opened) == 2)
        await manager.close()
        return relay

    def restored(self, relay):
        # Real clock: the restored heal sleeps for real, so a fake clock would never let the grace run out.
        ctl = firetv.FireTvController(str(self.key_dir), connect=self.tv.connect, verify_gap=0.01, stale_after=0.5)
        ctl.use_relay(relay.current)
        manager = self.manager(ctl, relay)
        manager.restore(TV.id, relay.stream)
        return manager

    async def test_restore_after_such_a_close_resumes_the_cast(self):
        relay = await self.closed_mid_recovery()
        self.tv.focus = firetv.SILK  # the relaunch is reopening Silk; its page has not reported yet
        keys_before = list(self.tv.keys)
        t0 = time.monotonic()

        async def relaunched_page_reports() -> None:
            while time.monotonic() < t0 + 0.2:
                await asyncio.sleep(0.01)
            self.tv.set_page(peer=HOST, page=5000.0, state="playing")

        reporter = asyncio.create_task(relaunched_page_reports())
        manager = self.restored(relay)
        await self.wait_until(lambda: manager.snapshot()["phase"] in ("playing", "ended", "failed"))
        await reporter
        self.assertEqual(manager.snapshot()["phase"], "playing")
        self.assertEqual(self.tv.keys, keys_before)
        self.assertEqual(relay.stops, [])
        await manager.close()

    async def test_restore_left_with_silk_ends_after_the_grace_and_sends_nothing(self):
        relay = await self.closed_mid_recovery()
        self.tv.focus = firetv.SILK  # reopening that never reports
        keys_before, opened_before = list(self.tv.keys), list(self.tv.opened)
        t0 = time.monotonic()
        manager = self.restored(relay)
        await self.wait_until(lambda: manager.snapshot()["phase"] in ("playing", "ended", "failed"))
        self.assertEqual(manager.snapshot()["phase"], "ended")
        self.assertGreaterEqual(time.monotonic() - t0, 0.5)
        self.assertEqual(self.tv.keys, keys_before)
        self.assertEqual(self.tv.opened, opened_before)

    async def test_restore_back_on_our_page_sends_home_after_the_grace(self):
        relay = await self.closed_mid_recovery()
        self.tv.focus = firetv.SILK
        self.tv.set_page(peer=HOST, page=9000.0, state="left", visible=True)
        keys_before = list(self.tv.keys)
        manager = self.restored(relay)
        await self.wait_until(lambda: manager.snapshot()["phase"] == "ended")
        await self.wait_until(lambda: self.tv.keys == keys_before + ["HOME"])

    async def test_restore_left_with_launcher_ends_at_once(self):
        relay = await self.closed_mid_recovery()
        keys_before, opened_before = list(self.tv.keys), list(self.tv.opened)
        manager = self.restored(relay)
        await self.wait_until(lambda: manager.snapshot()["phase"] in ("playing", "ended", "failed"))
        self.assertEqual(manager.snapshot()["phase"], "ended")
        self.assertEqual(self.tv.keys, keys_before)
        self.assertEqual(self.tv.opened, opened_before)

    def am_starts(self) -> int:
        return sum(c.startswith("am start") for c in self.tv.commands)

    def viewer_leaves_after_reads(self, ctl, opens: int, reads: int, to: str = firetv.LAUNCHER) -> None:
        """Once `opens` pages are open and `reads` focus reads have seen Silk, the viewer presses Back (or opens another app)."""
        seen = [0]
        orig = ctl._focus

        async def focus(tv):
            if len(self.tv.opened) == opens and self.tv.focus == firetv.SILK:
                seen[0] += 1
                if seen[0] > reads:
                    self.tv.focus = to
            return await orig(tv)

        ctl._focus = focus

    async def test_viewer_home_while_a_reopen_waits_ends_the_cast(self):
        self.page_on_open(reports_on=lambda n: n != 2)
        ctl = self.controller()
        relay = FakeRelay(self.tv)
        ctl.use_relay(relay.current)
        self.viewer_leaves_after_reads(ctl, opens=2, reads=1)
        manager = self.manager(ctl, relay)
        await self.play(manager)
        self.stall()
        await self.wait_until(lambda: manager.snapshot()["phase"] == "ended")
        self.assertEqual(self.am_starts(), 2)
        self.assertEqual(self.tv.keys, ["HOME"])  # only the recovery's own HOME, before the reopen

    async def test_another_app_while_a_reopen_waits_ends_the_cast(self):
        self.page_on_open(reports_on=lambda n: n != 2)
        ctl = self.controller()
        relay = FakeRelay(self.tv)
        ctl.use_relay(relay.current)
        self.viewer_leaves_after_reads(ctl, opens=2, reads=1, to="com.netflix.ninja")
        manager = self.manager(ctl, relay)
        await self.play(manager)
        self.stall()
        await self.wait_until(lambda: manager.snapshot()["phase"] == "ended")
        self.assertEqual(self.am_starts(), 2)
        self.assertEqual(self.tv.keys, ["HOME"])

    async def test_silk_that_never_comes_in_front_lets_the_recovery_go_on(self):
        self.page_on_open()
        ctl = self.controller()
        relay = FakeRelay(self.tv)
        ctl.use_relay(relay.current)
        manager = self.manager(ctl, relay)
        await self.play(manager)
        self.tv.open_drops = 1  # the next reopen is accepted but nothing opens
        self.stall()
        await self.wait_until(lambda: manager.snapshot()["phase"] == "playing" and len(self.tv.opened) == 2)
        self.assertEqual(self.am_starts(), 3)

    async def test_viewer_home_before_the_first_report_ends_the_cast(self):
        self.page_on_open(reports_on=lambda n: False)
        ctl = self.controller()
        relay = FakeRelay(self.tv)
        ctl.use_relay(relay.current)
        self.viewer_leaves_after_reads(ctl, opens=1, reads=1)
        manager = self.manager(ctl, relay)
        manager.start(TV.id, "https://example.com/show", owner="viewer")
        await self.wait_until(lambda: manager.snapshot()["phase"] == "ended")
        self.assertEqual(self.tv.keys, [])

    async def test_stop_during_a_held_reopen_closes_the_page_once(self):
        self.page_on_open(reports_on=lambda n: n != 2)
        ctl = self.controller()
        relay = FakeRelay(self.tv)
        ctl.use_relay(relay.current)
        manager = self.manager(ctl, relay)
        await self.play(manager)
        self.tv.hold_opens = True
        self.stall()
        await self.wait_until(lambda: self.am_starts() == 2)
        stream = relay.stream
        self.tv.land_at = self.clock.now + 0.5  # the held am start takes effect half a second later
        keys_before = list(self.tv.keys)
        await manager.cancel()
        await relay.stop(stream)
        manager.release_tv(stream)
        await manager.close()
        self.assertEqual(self.tv.keys[len(keys_before):], ["HOME"])
        self.assertNotEqual(self.tv.focus, firetv.SILK)

    async def test_silk_that_comes_in_front_late_is_still_closed_by_the_stop(self):
        self.page_on_open(reports_on=lambda n: n != 2)
        ctl = self.controller()
        relay = FakeRelay(self.tv)
        ctl.use_relay(relay.current)
        manager = self.manager(ctl, relay)
        await self.play(manager)
        self.tv.hold_opens = True
        self.stall()
        await self.wait_until(lambda: self.am_starts() == 2)
        stream = relay.stream
        keys_before = list(self.tv.keys)
        await manager.cancel()
        await relay.stop(stream)
        self.tv.land_at = self.clock.now + 2  # Silk comes in front two seconds after the stop began
        manager.release_tv(stream)
        await manager.close()
        self.assertEqual(self.tv.keys[len(keys_before):], ["HOME"])

    async def test_close_during_a_held_reopen_sends_no_home(self):
        self.page_on_open(reports_on=lambda n: n != 2)
        ctl = self.controller()
        relay = FakeRelay(self.tv)
        ctl.use_relay(relay.current)
        manager = self.manager(ctl, relay)
        await self.play(manager)
        self.tv.hold_opens = True
        self.stall()
        await self.wait_until(lambda: self.am_starts() == 2)
        keys_before = list(self.tv.keys)
        await manager.close()
        self.assertEqual(self.tv.keys, keys_before)


class ReopenCloseRestoreTests(Base):
    """Controller-level: a launch that is cancelled or skipped, a restored cast, and the replay lock."""

    async def until_command(self, prefix: str) -> None:
        for _ in range(2000):
            if any(c.startswith(prefix) for c in self.tv.commands):
                return
            await asyncio.sleep(0)
        self.fail(f"no {prefix} command")

    async def test_skipped_end_then_a_cancelled_reopen_sends_no_home(self):
        self.tv.hold_opens = True
        self.tv.focus = firetv.SILK
        self.tv.set_page(peer=HOST, page=2000.0, state="left", visible=False)
        ctl = self.controller()
        ctl._ours.add(TV.id)
        await ctl.end(TV)  # our page is already gone: skipped, and the TV is not parked
        self.assertEqual(self.tv.keys, [])
        self.tv.focus = firetv.LAUNCHER
        task = asyncio.ensure_future(ctl.launch_if_idle(TV, PLAYLIST))
        await self.until_command("am start")
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await ctl.close()
        self.assertEqual(self.tv.keys, [])

    async def test_cancelled_first_launch_is_closed_once_silk_comes_in_front(self):
        self.tv.hold_opens = True
        ctl = self.controller()
        await ctl.check(TV)  # a new cast: the first launch belongs to it
        task = asyncio.ensure_future(ctl.launch_if_idle(TV, PLAYLIST))
        await self.until_command("am start")
        self.tv.land_at = self.clock.now + 0.5
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await ctl.close()
        self.assertEqual(self.tv.keys, ["HOME"])

    async def test_end_after_a_launch_when_another_app_is_in_front_sends_nothing(self):
        self.tv.on_open = lambda url: setattr(self.tv, "focus", "com.netflix.ninja")  # am start done, Silk never comes
        ctl = self.controller()
        await ctl.check(TV)
        with suppress(TvCommandFailed):
            await ctl.launch_if_idle(TV, PLAYLIST)  # no page: the launch gives up
        await ctl.end(TV)
        self.assertEqual(self.tv.keys, [])

    async def test_restored_stop_before_the_first_reading_sends_one_home(self):
        self.tv.focus = firetv.SILK
        ctl = self.controller()
        ctl.restored(TV)
        await ctl.end(TV)
        self.assertEqual(self.tv.keys, ["HOME"])

    async def test_end_without_a_cast_or_restore_connects_nowhere(self):
        await self.controller().end(TV)
        self.assertEqual(self.tv.connects, 0)

    async def test_restored_then_stopped_reading_then_end_sends_nothing(self):
        self.tv.focus = firetv.LAUNCHER
        ctl = self.controller()
        ctl.restored(TV)
        result = await ctl.playback(TV, PLAYLIST)
        self.assertEqual(result.state, "stopped")
        self.tv.commands.clear()
        await ctl.end(TV)
        self.assertEqual((self.tv.commands, self.tv.keys), ([], []))

    async def test_restored_mark_is_kept_when_the_tv_cannot_be_reached(self):
        self.tv.focus = firetv.SILK
        self.tv.unreachable = True
        ctl = self.controller()
        ctl.restored(TV)
        with self.assertRaises(TvUnreachable):
            await ctl.end(TV)
        self.assertIn(TV.id, ctl._restored)

    def test_restore_hook_reaches_only_a_firetv_controller(self):
        firetv_ctl, apple, chromecast = mock.Mock(), mock.Mock(), mock.Mock()
        routing = RoutingController(appletv=apple, chromecast=chromecast, firetv=firetv_ctl)
        fire = SimpleNamespace(id="den", kind="firetv")
        routing.restored(SimpleNamespace(id="living", kind="appletv"))
        routing.restored(SimpleNamespace(id="kitchen", kind="chromecast"))
        firetv_ctl.restored.assert_not_called()
        self.assertEqual(apple.mock_calls + chromecast.mock_calls, [])
        routing.restored(fire)
        firetv_ctl.restored.assert_called_once_with(fire)

    async def test_replay_reads_the_relay_while_the_tv_lock_is_free(self):
        self.tv.focus = firetv.SILK
        self.tv.on_open = lambda url: self.tv.set_page(peer=HOST, page=1000.0, state="playing")
        ctl = self.controller()
        held: list[bool] = []
        orig = self.tv.relay_current

        async def relay():
            held.append(TV.id in ctl._locks and ctl._locks[TV.id].locked())
            return await orig()

        ctl.use_relay(relay)
        await ctl.replay(TV, PLAYLIST)
        await ctl.close()
        self.assertTrue(held)
        self.assertFalse(any(held))

    async def test_replay_viewer_home_while_it_waits_ends_the_cast(self):
        self.tv.focus = firetv.SILK
        ctl = self.controller()
        reads = [0]
        orig = ctl._focus

        async def focus(tv):
            if self.tv.focus == firetv.SILK and len(self.tv.opened) == 1:
                reads[0] += 1
                if reads[0] > 1:
                    self.tv.focus = firetv.LAUNCHER
            return await orig(tv)

        ctl._focus = focus
        await ctl.replay(TV, PLAYLIST)  # returns normally: the viewer left while it waited
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).state, "stopped")


class ContestedPageTests(Base):
    """Review round 2: a viewer's Home between our polls and cleanup, lost replies, a late retry, and newer launches."""

    async def until_command(self, prefix: str) -> None:
        for _ in range(2000):
            if any(c.startswith(prefix) for c in self.tv.commands):
                return
            await asyncio.sleep(0)
        self.fail(f"no {prefix} command")

    async def test_home_between_the_last_poll_and_the_cleanup_ends_the_cast(self):
        ctl = self.controller()
        orig = ctl._cleanup

        async def cleanup(tv):
            self.tv.focus = firetv.LAUNCHER  # the viewer presses Home after our last poll
            return await orig(tv)

        ctl._cleanup = cleanup
        await ctl.launch_if_idle(TV, PLAYLIST)  # no page ever reports: the wait ends at its deadline
        self.assertEqual(self.tv.keys, [])
        self.assertEqual(len(self.tv.opened), 1)
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).state, "stopped")

    async def test_a_home_whose_reply_is_lost_parks_the_tv_and_the_cast_goes_on(self):
        self.tv.focus = firetv.SILK
        self.tv.set_page(peer=HOST, page=1000.0, state="playing")
        ctl = self.controller()
        ctl._ours.add(TV.id)
        self.tv.drop_home_replies = 1
        with self.assertRaises(TvUnreachable):
            await ctl.end(TV)
        self.assertEqual(self.tv.keys, ["HOME"])
        self.assertIn(TV.id, ctl._parked)
        self.assertIn(TV.id, ctl._ours)
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).state, "gone")

    async def test_a_home_that_cannot_connect_does_not_park_the_tv(self):
        self.tv.focus = firetv.SILK
        self.tv.unreachable = True
        ctl = self.controller()
        ctl._ours.add(TV.id)
        with self.assertRaises(TvUnreachable):
            await ctl.end(TV)
        self.assertNotIn(TV.id, ctl._parked)

    async def test_a_dropped_close_is_retried_while_the_page_is_opening(self):
        self.tv.hold_opens = True
        ctl = self.controller()
        await ctl.check(TV)
        task = asyncio.ensure_future(ctl.launch_if_idle(TV, PLAYLIST))
        await self.until_command("am start")
        self.tv.land_at = self.clock.now + 0.5  # Silk comes in front half a second later
        calls = [0]
        orig = ctl._send_home

        async def flaky(tv, *args):
            calls[0] += 1
            if calls[0] == 1:
                raise TvUnreachable("no answer")
            return await orig(tv, *args)

        ctl._send_home = flaky
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await ctl.close()
        self.assertEqual(self.tv.keys, ["HOME"])

    async def test_a_first_launch_whose_open_reply_is_lost_closes_the_page(self):
        ctl = self.controller()
        await ctl.check(TV)
        self.tv.drop_open_replies = 1
        with self.assertRaises(TvUnreachable):
            await ctl.launch_if_idle(TV, PLAYLIST)
        await ctl.close()
        self.assertEqual(self.tv.keys, ["HOME"])

    async def test_a_cancel_before_am_start_sends_no_home_for_an_older_page(self):
        ctl = self.controller()
        ctl._ours.add(TV.id)
        await ctl.check(TV)  # a first launch, with the TV on the launcher
        self.tv.focus = firetv.SILK  # the old page is in front, but our am start was never sent
        with mock.patch.object(firetv, "_classify", side_effect=asyncio.CancelledError()):
            task = asyncio.ensure_future(ctl.launch_if_idle(TV, PLAYLIST))
            with suppress(asyncio.CancelledError):
                await task
        await ctl.close()
        self.assertEqual(self.tv.keys, [])

    async def test_an_old_end_stops_when_a_newer_launch_owns_the_tv(self):
        self.tv.hold_opens = True
        ctl = self.controller()
        a = asyncio.ensure_future(ctl.launch_if_idle(TV, PLAYLIST))  # the old launch: its am start never returns
        await self.until_command("am start")
        a.cancel()
        with suppress(asyncio.CancelledError):
            await a
        reached, gate = asyncio.Event(), asyncio.Event()
        orig = ctl._focus_or_none

        async def gated(tv):
            reached.set()
            await gate.wait()  # the old end stops here, between two polls, before it reads focus again
            return await orig(tv)

        ctl._focus_or_none = gated
        end = asyncio.ensure_future(ctl.end(TV))
        await reached.wait()
        await ctl.check(TV)  # a new cast starts
        self.tv.hold_opens = False
        self.tv.on_open = lambda url: self.tv.set_page(peer=HOST, page=3000.0, state="playing")
        await ctl.launch_if_idle(TV, PLAYLIST)
        gate.set()
        await end
        await ctl.close()
        self.assertEqual(self.tv.keys, [])
        self.assertEqual(len(self.tv.opened), 1)
        self.assertIn(TV.id, ctl._ours)


    async def test_a_stale_close_does_not_connect_once_a_newer_launch_holds_the_tv(self):
        self.tv.hold_opens = True
        ctl = self.controller()
        ctl._ours.add(TV.id)  # an older page of ours: the end below is about it
        lock = ctl._locks.setdefault(TV.id, asyncio.Lock())
        await lock.acquire()  # the TV is busy when the end starts
        launch = asyncio.ensure_future(ctl.launch_if_idle(TV, PLAYLIST))
        while not lock._waiters:
            await asyncio.sleep(0)
        end = asyncio.ensure_future(ctl.end(TV))  # reads "no opening" before the newer launch starts
        while len(lock._waiters) < 2:
            await asyncio.sleep(0)
        lock.release()  # the newer launch takes the lock first, sets its opening and sends am start
        await self.until_command("am start")
        self.tv.land_at = self.clock.now  # if anything ran now, its Silk would be in front
        launch.cancel()
        with suppress(asyncio.CancelledError):
            await launch
        await end
        self.assertEqual((self.tv.keys, self.tv.opened), ([], []))

    async def test_an_error_page_after_silk_was_seen_with_home_ends_the_cast(self):
        ctl = self.controller()
        orig_focus, orig_cleanup = ctl._focus, ctl._cleanup
        polls = [0]

        async def focus(tv):
            polls[0] += 1
            result = await orig_focus(tv)
            if polls[0] == 1:  # Silk seen; then the page reports an error, and the viewer presses Home
                self.tv.set_page(peer=HOST, page=2000.0, state="error")
            return result

        async def cleanup(tv):
            self.tv.focus = firetv.LAUNCHER
            return await orig_cleanup(tv)

        ctl._focus, ctl._cleanup = focus, cleanup
        await ctl.launch_if_idle(TV, PLAYLIST)  # returns: the viewer left, not a launch failure
        self.assertEqual(self.tv.keys, [])
        self.assertEqual((await ctl.playback(TV, PLAYLIST)).state, "stopped")


class KeyFileTests(Base):
    """An ADB key the server cannot read or save: a clear reason, and the TV is never contacted."""

    async def assert_key_unavailable(self, ctl, reason: str) -> None:
        with self.assertLogs("beamos_web", "WARNING") as cm:
            with self.assertRaises(KeyUnavailable):
                await ctl.start_pairing(HOST)
        text = "\n".join(cm.output)
        self.assertIn(f"adb key unavailable reason={reason}", text)
        self.assertNotIn("PRIVATE", text)
        self.assertEqual(self.tv.connects, 0)

    async def test_no_state_directory(self):
        await self.assert_key_unavailable(self.controller(state_dir=None), "no_state_dir")

    async def test_key_file_that_cannot_be_parsed(self):
        self.write_key("not a key")
        await self.assert_key_unavailable(self.controller(), "unreadable")
        self.assertEqual((self.key_dir / firetv.KEY_FILE).read_text(), "not a key")

    @unittest.skipIf(os.name == "nt", "chmod does not lock a folder on Windows")
    async def test_state_directory_that_cannot_be_read(self):
        os.chmod(self.key_dir, 0)
        self.addCleanup(os.chmod, self.key_dir, 0o700)
        ctl = self.controller()
        self.assertTrue(ctl.needs_pairing(TV))  # must not raise
        await self.assert_key_unavailable(ctl, "unreadable")

    @unittest.skipIf(os.name == "nt", "chmod does not lock a folder on Windows")
    async def test_state_directory_that_cannot_be_written(self):
        (self.key_dir / firetv.KEY_FILE).unlink()
        os.chmod(self.key_dir, 0o500)
        self.addCleanup(os.chmod, self.key_dir, 0o700)
        await self.assert_key_unavailable(self.controller(), "unwritable")



class SerialTests(Base):
    """The TV's serial, read with our existing key only: a TV that refuses it is never sent our public key."""

    async def test_accepted_key_reads_the_serial(self):
        self.assertEqual(await self.controller().serial(HOST), self.tv.serial)
        self.assertEqual(self.tv.prompts, 0)

    async def test_refused_key_gives_none_and_never_prompts(self):
        self.tv.key_ok = False
        self.tv.prompt = "allow"
        self.assertIsNone(await self.controller().serial(HOST))
        self.assertEqual(self.tv.prompts, 0)

    async def test_no_key_file_gives_none_without_connecting(self):
        (self.key_dir / firetv.KEY_FILE).unlink()
        self.assertIsNone(await self.controller().serial(HOST))
        self.assertEqual(self.tv.connects, 0)

    async def test_session_is_closed_after_the_read(self):
        sessions = []

        async def connect(host, signer, on_prompt, timeout, max_read=None):
            session = await self.tv.connect(host, signer, on_prompt, timeout)
            sessions.append(session)
            return session

        await self.controller(connect=connect).serial(HOST)
        self.assertEqual([s.closed for s in sessions], [True])


if __name__ == "__main__":
    unittest.main()
