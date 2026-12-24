"""Offline tests for beamos_web.roku against tests/fake_roku.FakeRoku (loopback only, no real host)."""

import asyncio
import dataclasses
import socket
import unittest
from unittest.mock import AsyncMock, patch

from beamos_web.config import TvConfig
from beamos_web.tv import PairError
from beamos_web.devices.roku import RokuController
from beamos_web.tv import (
    Playback,
    TvCommandFailed,
    TvNeedsPairing,
    TvState,
    TvUnreachable,
    TvWakeRefused,
)
from tests.fake_roku import AIRPLAY_APP, HOME_SCREEN, FakeRoku

PLAYLIST = "http://192.0.2.1:18763/" + "ab" * 32 + "/live.m3u8"
BUSY_APP = '<app id="12" type="appl" version="1.0.0">Netflix</app>'
HULU_APP = '<app id="13" type="appl" version="1.0.0">Hulu</app>'
HDMI_APP = '<app id="tvinput.hdmi1" type="tvin" version="1.0.0" ui-location="tvinput.hdmi1">Receiver</app>'


class RokuTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeRoku()
        await self.fake.start()
        self.addAsyncCleanup(self.fake.stop)
        self.scan = AsyncMock()
        for target, new in (
            ("beamos_web.devices.airplay.fetch_info", self.fake.fetch_info),
            ("pyatv.connect", self.fake.connect),
            ("pyatv.scan", self.scan),
        ):
            patcher = patch(target, new)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.controller = RokuController(
            dial=self.fake.dial, play_wait=2, wake_wait=1, airplay_wake_wait=0.5,
            settle_for=0.2, settle_max=1.0, startup_window=10.0, home_wait=0.5,
        )
        self.tv = TvConfig(
            id="den", name="Den", host=self.fake.host, identifier="", credentials="",
            kind="roku", airplay_credentials=self.fake.credentials,
        )

    def _reset(self):
        """Back to a plain home screen with every reply answering normally."""
        self.fake.power = "PowerOn"
        self.fake.app = HOME_SCREEN
        self.fake.screensaver = False
        self.fake.device_info_status = 200
        self.fake.active_app_status = 200
        self.fake.replies.clear()
        self.fake.requests.clear()

    async def _launch(self, tv=None):
        return await self.controller.launch_if_idle(tv or self.tv, PLAYLIST)

    async def _state_becomes(self, want):
        for _ in range(300):
            if (await self.controller.playback(self.tv, PLAYLIST)).state == want:
                return
            await asyncio.sleep(0.01)
        self.fail(f"playback never reached {want}")

    async def _until(self, predicate):
        for _ in range(300):
            if predicate():
                return
            await asyncio.sleep(0.01)
        self.fail("condition never held")


class ReadingTest(RokuTestCase):
    async def test_home_screen_is_idle(self):
        self.assertIs((await self.controller.check(self.tv)).state, TvState.IDLE)

    async def test_home_screen_without_an_id_is_idle(self):
        self.fake.app = "<app>Roku</app>"
        self.assertIs((await self.controller.check(self.tv)).state, TvState.IDLE)

    async def test_screensaver_is_idle(self):
        self.fake.screensaver = True
        self.assertIs((await self.controller.check(self.tv)).state, TvState.IDLE)

    async def test_hdmi_input_is_idle(self):
        self.fake.app = HDMI_APP
        self.assertIs((await self.controller.check(self.tv)).state, TvState.IDLE)

    async def test_leftover_airplay_screen_is_idle(self):
        self.fake.app = AIRPLAY_APP
        self.assertIs((await self.controller.check(self.tv)).state, TvState.IDLE)

    async def test_another_app_is_busy_and_nothing_is_launched(self):
        self.fake.app = BUSY_APP
        check = await self._launch()
        self.assertIs(check.state, TvState.BUSY)
        self.assertEqual(self.fake.plays, [])
        self.assertEqual(self.fake.sessions_open, 0)
        self.scan.assert_not_awaited()

    async def test_power_off_modes_are_asleep(self):
        for mode in ("DisplayOff", "Ready"):
            with self.subTest(mode=mode):
                self._reset()
                self.fake.power = mode
                check = await self.controller.check(self.tv)
                self.assertIs(check.state, TvState.ASLEEP)
                self.assertEqual(check.power, "off")

    async def test_unreadable_replies_are_unknown(self):
        big = b'<active-app><app id="1">' + b"x" * (64 * 1024) + b"</app></active-app>"
        dtd = (b'<!DOCTYPE active-app [<!ENTITY a "xx"><!ENTITY b "&a;&a;&a;&a;">]>'
               b'<active-app><app id="1">&b;</app></active-app>')  # would read BUSY if entities expanded
        cases = {
            "missing power-mode": lambda: setattr(self.fake, "power", None),
            "device-info 403": lambda: setattr(self.fake, "device_info_status", 403),
            "active-app 403": lambda: setattr(self.fake, "active_app_status", 403),
            "malformed XML": lambda: self.fake.replies.update({"/query/active-app": b"<active-app><app id='1'>"}),
            "unknown encoding": lambda: self.fake.replies.update({"/query/active-app": (
                b'<?xml version="1.0" encoding="x-nope"?><active-app><app id="1">a</app></active-app>')}),
            "body above 64 KB": lambda: self.fake.replies.update({"/query/active-app": big}),
            "DTD with nested entities": lambda: self.fake.replies.update({"/query/active-app": dtd}),
            "wrong root tag": lambda: self.fake.replies.update({"/query/active-app": b'<device><app id="1"/></device>'}),
        }
        for name, break_it in cases.items():
            with self.subTest(name):
                self._reset()
                break_it()
                self.assertIs((await self.controller.check(self.tv)).state, TvState.UNKNOWN)

    async def test_redirect_is_not_followed_and_reads_unknown(self):
        self.fake.active_app_status = 302
        self.assertIs((await self.controller.check(self.tv)).state, TvState.UNKNOWN)
        self.assertEqual(self.fake.requests, ["GET /query/device-info", "GET /query/active-app"])

    async def test_nobody_listening_is_unreachable_without_the_host(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
        probe.close()  # nothing listens on this port any more
        controller = RokuController(dial=lambda host, port: ("127.0.0.1", closed_port))
        with self.assertRaises(TvUnreachable) as ctx:
            await controller.check(self.tv)
        self.assertNotIn(self.fake.host, str(ctx.exception))
        self.assertNotIn("127.0.0.1", str(ctx.exception))

    async def test_no_dial_target_is_unreachable(self):
        controller = RokuController(dial=lambda host, port: None)
        with self.assertRaises(TvUnreachable):
            await controller.check(self.tv)


class PlaybackTest(RokuTestCase):
    async def test_launch_plays_the_playlist_with_saved_credentials(self):
        check = await self._launch()
        self.assertIs(check.state, TvState.IDLE)
        self.assertEqual(self.fake.plays, [PLAYLIST])
        self.scan.assert_not_awaited()
        await self.controller.end(self.tv)

    async def test_while_our_video_plays_check_is_idle_even_if_another_app_shows(self):
        await self._launch()
        self.fake.app = BUSY_APP
        self.assertIs((await self.controller.check(self.tv)).state, TvState.IDLE)
        await self.controller.end(self.tv)

    async def test_playback_reads_playing_without_position(self):
        await self._launch()
        self.assertEqual(await self.controller.playback(self.tv, PLAYLIST), Playback("playing"))
        await self.controller.end(self.tv)

    async def test_loading_reads_buffering_and_playing_reads_playing_again(self):
        await self._launch()
        self.fake.emit("playbackState", "loading")
        buffering = await self.controller.playback(self.tv, PLAYLIST)
        self.assertEqual(buffering.state, "buffering")
        self.assertEqual(buffering.events, ("playbackState:loading",))
        self.fake.emit("playbackState", "playing")
        self.assertEqual((await self.controller.playback(self.tv, PLAYLIST)).state, "playing")
        await self.controller.end(self.tv)

    async def test_replay_sends_again_on_the_same_session(self):
        await self._launch()
        await self.controller.replay(self.tv, PLAYLIST)
        inserts = [c for c in self.fake.commands if c["type"] == "insertPlayQueueItem"]
        self.assertEqual(len(inserts), 2)
        self.assertEqual(self.fake.sessions_open, 1)
        self.assertEqual(self.fake.plays, [PLAYLIST])
        await self.controller.end(self.tv)

    async def test_dropped_video_reads_dropped_until_a_replay_brings_it_back(self):
        await self._launch()
        self.fake.freeze_drop()
        self.assertEqual((await self.controller.playback(self.tv, PLAYLIST)).state, "dropped")
        await self.controller.replay(self.tv, PLAYLIST)
        self.assertEqual((await self.controller.playback(self.tv, PLAYLIST)).state, "playing")
        await self.controller.end(self.tv)

    async def test_old_item_removed_after_a_replay_does_not_drop_the_playing_video(self):
        await self._launch()
        self.fake.freeze_drop()
        await self.controller.replay(self.tv, PLAYLIST)
        self.assertEqual((await self.controller.playback(self.tv, PLAYLIST)).state, "playing")
        self.fake.emit("notification", "itemRemoved")  # the TV reports the old item after playing again
        self.assertEqual((await self.controller.playback(self.tv, PLAYLIST)).state, "playing")
        await self.controller.end(self.tv)

    async def test_replay_needs_the_tv_on_and_sends_nothing_otherwise(self):
        for mode in ("Ready", None):
            with self.subTest(power=mode):
                await self._launch()
                self.fake.freeze_drop()
                self.fake.power = mode
                sent = len(self.fake.commands)
                with self.assertRaises(TvCommandFailed):
                    await self.controller.replay(self.tv, PLAYLIST)
                self.assertEqual(len(self.fake.commands), sent)
                self.assertEqual((await self.controller.playback(self.tv, PLAYLIST)).state, "dropped")
                await self.controller.end(self.tv)
                self._reset()

    async def test_session_lost_with_an_error_then_end_sends_home_and_reports_the_screen(self):
        await self._launch()
        self.fake.close_session(ConnectionResetError())
        await self._state_becomes("gone")
        self.fake.network_access = True
        self.assertIs(await self.controller.end(self.tv), False)
        self.assertEqual(self.fake.keys, ["Home"])
        self.assertEqual(self.fake.app, HOME_SCREEN)

    async def test_session_lost_with_an_error_then_end_reports_the_screen_when_home_is_refused(self):
        await self._launch()
        self.fake.close_session(ConnectionResetError())
        await self._state_becomes("gone")
        self.assertIs(await self.controller.end(self.tv), True)  # network access is off: 403
        self.assertEqual(self.fake.keys, ["Home"])

    async def test_end_cancelled_inside_the_home_step_is_finished_by_the_next_end(self):
        await self._launch()
        self.fake.network_access = True

        async def stuck(tv, key):
            await asyncio.sleep(10)

        with patch.object(self.controller, "_key", stuck):
            task = asyncio.create_task(self.controller.end(self.tv))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIs(await self.controller.end(self.tv), False)
        self.assertEqual(self.fake.keys, ["Home"])
        self.assertEqual(self.fake.app, HOME_SCREEN)

    async def test_viewer_back_then_someone_elses_airplay_app_is_left_alone(self):
        await self._launch()
        self.fake.emit("playbackState", "stopped")
        await self._state_becomes("stopped")
        self.fake.network_access = True
        self.assertIsNone(await self.controller.end(self.tv))
        self.assertEqual(self.fake.keys, [])

    async def test_viewer_stop_reads_stopped(self):
        await self._launch()
        self.fake.emit("playbackState", "stopped")
        await self._state_becomes("stopped")

    async def test_stop_on_a_tv_that_was_already_on_reads_stopped(self):
        await self._launch()
        self.fake.emit("playbackState", "stopped")
        await self._state_becomes("stopped")
        await self._launch()
        self.fake.emit("playbackState", "stopped")
        await self._state_becomes("stopped")

    async def test_tv_closing_cleanly_with_info_answering_reads_stopped(self):
        await self._launch()
        self.fake.close_session()
        await self._state_becomes("stopped")

    async def test_tv_closing_with_an_error_reads_gone(self):
        await self._launch()
        self.fake.close_session(ConnectionResetError())
        await self._state_becomes("gone")

    async def test_end_closes_the_session(self):
        await self._launch()
        await self.controller.end(self.tv)
        self.assertEqual(self.fake.sessions_open, 0)

    async def test_launch_with_other_credentials_needs_pairing_and_leaves_no_session(self):
        tv = dataclasses.replace(self.tv, airplay_credentials="NOT-THE-KEY")
        with self.assertRaises(TvNeedsPairing) as ctx:
            await self._launch(tv)
        self.assertNotIn(self.fake.credentials, str(ctx.exception))
        self.assertEqual(self.fake.sessions_open, 0)
        self.assertEqual(self.fake.plays, [])

    async def test_missing_credentials_fails_before_any_request(self):
        tv = dataclasses.replace(self.tv, airplay_credentials=None)
        with self.assertRaises(TvCommandFailed):
            await self._launch(tv)
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(self.fake.sessions_open, 0)


class WakeTest(RokuTestCase):
    async def test_wake_accepted_turns_on(self):
        self.fake.power = "DisplayOff"
        self.fake.network_access = True
        await self.controller.wake(self.tv)
        self.assertEqual(self.fake.keys, ["PowerOn"])
        self.assertEqual(self.fake.power, "PowerOn")
        self.assertIs((await self.controller.check(self.tv)).state, TvState.IDLE)

    async def test_refused_wake_then_launch_plays_twice_and_the_second_after_settling(self):
        self.fake.power = "DisplayOff"
        await self.controller.wake(self.tv)  # 403: refused, no error
        self.assertEqual(self.fake.keys, ["PowerOn"])
        self.assertIs((await self.controller.check(self.tv)).state, TvState.IDLE)
        check = await self._launch()
        self.assertIs(check.state, TvState.IDLE)
        self.assertEqual(self.fake.plays, [PLAYLIST, PLAYLIST])
        self.assertGreaterEqual(self.fake.plays_at[1] - self.fake.plays_at[0], 0.2)  # settle_for
        self.assertEqual(self.fake.power, "PowerOn")
        self.assertEqual((await self.controller.playback(self.tv, PLAYLIST)).state, "playing")
        await self.controller.end(self.tv)

    async def test_refused_wake_and_airplay_not_waking_raises_and_closes(self):
        self.fake.power = "DisplayOff"
        self.fake.airplay_wakes = False
        await self.controller.wake(self.tv)
        with self.assertRaises(TvWakeRefused):
            await self._launch()
        self.assertEqual(self.fake.sessions_open, 0)
        self.assertEqual(self.fake.power, "DisplayOff")
        self.assertNotIn(self.tv.id, self.controller._woken)

    async def test_asleep_without_a_wake_call_returns_asleep_and_plays_nothing(self):
        self.fake.power = "DisplayOff"
        check = await self._launch()
        self.assertIs(check.state, TvState.ASLEEP)
        self.assertEqual(self.fake.plays, [])
        self.assertEqual(self.fake.sessions_open, 0)
        self.assertFalse([r for r in self.fake.requests if r.startswith("POST")])

    async def test_cancelled_launch_leaves_no_open_session(self):
        self.fake.airplay_starts = False
        task = asyncio.create_task(self._launch())
        await self._until(lambda: self.fake.sessions_open == 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await self._until(lambda: self.fake.sessions_open == 0)

    async def test_refusal_mark_expires(self):
        self.fake.power = "DisplayOff"
        await self.controller.wake(self.tv)
        at, app = self.controller._woken[self.tv.id]
        self.controller._woken[self.tv.id] = (at - 121, app)  # older than the 120 s the mark lasts
        self.assertIs((await self.controller.check(self.tv)).state, TvState.ASLEEP)
        check = await self._launch()
        self.assertIs(check.state, TvState.ASLEEP)
        self.assertEqual(self.fake.plays, [])

    async def test_leftover_airplay_screen_does_not_block_the_next_launch(self):
        await self._launch()
        await self.controller.end(self.tv)  # Home is refused (403): the AirPlay screen stays up
        self.assertEqual(self.fake.app, AIRPLAY_APP)
        self.assertIs((await self.controller.check(self.tv)).state, TvState.IDLE)
        self.assertIs((await self._launch()).state, TvState.IDLE)
        self.assertEqual(self.fake.plays, [PLAYLIST, PLAYLIST])
        await self.controller.end(self.tv)

    async def test_tv_that_comes_up_in_another_app_after_a_wake_is_still_played_to(self):
        self.fake.power = "DisplayOff"
        self.fake.startup_kills = True  # the TV's start-up switches to Netflix after the wake play
        self.fake.startup_app = BUSY_APP
        await self.controller.wake(self.tv)
        self.assertIs((await self._launch()).state, TvState.IDLE)
        self.assertEqual(self.fake.plays, [PLAYLIST, PLAYLIST])
        await self.controller.end(self.tv)

    async def test_viewer_switching_app_after_a_wake_makes_the_tv_busy(self):
        self.fake.power = "DisplayOff"
        self.fake.network_access = True
        self.fake.app = BUSY_APP
        await self.controller.wake(self.tv)  # accepted: the TV settles on Netflix
        self.assertIs((await self.controller.check(self.tv)).state, TvState.IDLE)
        self.fake.app = HULU_APP
        self.assertIs((await self.controller.check(self.tv)).state, TvState.BUSY)
        self.assertIs((await self._launch()).state, TvState.BUSY)
        self.assertEqual(self.fake.plays, [])

    async def test_stop_within_the_window_after_a_wake_reads_gone_once_then_stopped(self):
        self.fake.power = "DisplayOff"
        self.fake.startup_kills_again = True  # the start-up ends the video we play after the wake
        await self.controller.wake(self.tv)  # refused
        await self._launch()
        await self._state_becomes("gone")
        self.assertIs((await self._launch()).state, TvState.IDLE)  # the cast reconnects once
        self.fake.emit("playbackState", "stopped")
        await self._state_becomes("stopped")


class HomeTest(RokuTestCase):
    async def test_end_sends_home_from_the_airplay_screen_and_waits_for_it_to_leave(self):
        self.fake.network_access = True
        await self._launch()
        await self.controller.end(self.tv)
        self.assertEqual(self.fake.keys, ["Home"])
        self.assertEqual(self.fake.app, HOME_SCREEN)
        self.assertEqual(self.fake.sessions_open, 0)

    async def test_home_refused_is_fine_and_the_session_still_closes(self):
        await self._launch()
        await self.controller.home(self.tv)  # 403 in limited mode
        self.assertEqual(self.fake.keys, ["Home"])
        self.assertEqual(self.fake.sessions_open, 0)

    async def test_end_and_home_send_nothing_when_another_app_is_in_front(self):
        self.fake.app = BUSY_APP
        await self.controller.end(self.tv)
        await self.controller.home(self.tv)
        self.assertEqual(self.fake.keys, [])

    async def test_end_reports_the_airplay_screen_left_behind_when_home_is_refused(self):
        await self._launch()
        self.assertIs(await self.controller.end(self.tv), True)  # 403: the screen stays up

    async def test_end_reports_nothing_when_home_is_allowed(self):
        self.fake.network_access = True
        await self._launch()
        self.assertIs(await self.controller.end(self.tv), False)
        self.assertEqual(self.fake.app, HOME_SCREEN)

    async def test_end_reports_nothing_when_another_app_is_in_front(self):
        self.fake.app = BUSY_APP
        self.assertIsNone(await self.controller.end(self.tv))  # no session of ours: nothing read, nothing sent
        self.assertEqual(self.fake.keys, [])

    async def test_end_reports_the_screen_when_home_is_accepted_but_it_never_leaves(self):
        await self._launch()
        with patch.object(self.controller, "_key", AsyncMock(return_value=True)):
            self.assertIs(await self.controller.end(self.tv), True)  # still in front after home_wait

    async def test_no_key_is_sent_without_an_open_session(self):
        # Another app's AirPlay video shows the same screen id: without a session of ours, nothing may be closed.
        self.fake.app = AIRPLAY_APP
        self.fake.network_access = True
        self.assertIsNone(await self.controller.end(self.tv))
        self.assertIsNone(await self.controller.home(self.tv))
        self.assertEqual(self.fake.keys, [])
        self.assertEqual(self.fake.app, AIRPLAY_APP)

    async def test_end_with_a_session_sends_no_key_when_the_tv_is_asleep(self):
        self.fake.network_access = True
        await self._launch()
        self.fake.power = "Ready"
        self.assertIs(await self.controller.end(self.tv), False)
        self.assertEqual(self.fake.keys, [])
        self.assertEqual(self.fake.sessions_open, 0)

    async def test_no_key_other_than_poweron_or_home_is_ever_sent(self):
        with self.assertRaises(ValueError):
            await self.controller._key(self.tv, "Back")


class PairingTest(RokuTestCase):
    async def test_start_pairing_on_a_non_roku_raises_and_never_begins(self):
        self.fake.info = {"name": "Living Room", "model": "AppleTV6,2"}
        with patch("beamos_web.devices.pairing.begin", AsyncMock()) as begin:
            with self.assertRaises(PairError):
                await self.controller.start_pairing(self.fake.host, "roku")
        begin.assert_not_awaited()

    async def test_start_pairing_on_a_roku_begins_airplay_pairing(self):
        sentinel = object()
        with patch("beamos_web.devices.pairing.begin", AsyncMock(return_value=sentinel)) as begin:
            self.assertIs(await self.controller.start_pairing(self.fake.host, "roku"), sentinel)
        begin.assert_awaited_once_with(self.fake.host, "airplay")


class LeakTest(RokuTestCase):
    async def test_logs_and_errors_never_name_the_host_playlist_or_credentials(self):
        texts = []
        with self.assertLogs("beamos_web", level="DEBUG") as logs:
            await self._launch()
            self.fake.emit("playbackState", "loading")
            await self.controller.playback(self.tv, PLAYLIST)
            await self.controller.end(self.tv)
            await self.controller.check(self.tv)
            try:
                await self._launch(dataclasses.replace(self.tv, airplay_credentials="NOT-THE-KEY"))
            except TvNeedsPairing as exc:
                texts.append(str(exc))
            self.fake.power = "DisplayOff"
            self.fake.airplay_wakes = False
            await self.controller.wake(self.tv)
            try:
                await self._launch()
            except TvWakeRefused as exc:
                texts.append(str(exc))
        texts.extend(logs.output)
        self.assertTrue(texts)
        for text in texts:
            for secret in (self.fake.host, PLAYLIST, self.fake.credentials):
                self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main()
