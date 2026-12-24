"""Offline tests for beamos_web.devices.chromecast and TvController routing. pychromecast is mocked; no device or network is touched."""

import asyncio
import threading
import time
import unittest
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

from pychromecast.error import RequestTimeout
from pychromecast.models import HostServiceInfo

from beamos_web.devices.chromecast import HLS_CONTENT_TYPE, ChromecastController
from beamos_web.devices import RoutingController
from beamos_web.tv import Playback, TvCheck, TvCommandFailed, TvState, TvUnreachable

HOST = "192.0.2.20"
PLAYLIST = "http://192.0.2.1:18763/" + "cd" * 32 + "/live.m3u8"
TV = SimpleNamespace(id="porch", name="Porch", host=HOST, kind="chromecast")
BACKDROP = "E8C28D3C"
OTHER_APP = "CC1AD845"
MEDIA_RECEIVER = "CC1AD845"
NETFLIX = "CA5E8412"


def _status(app_id=None, standby=False):
    return SimpleNamespace(app_id=app_id, is_stand_by=standby)


def _ok_play(url, content_type, **kwargs):
    kwargs["callback_function"](True, None)


def _cast(status):
    cast = MagicMock()
    cast.status = status
    cast.media_controller.play_media.side_effect = _ok_play
    return cast


class ChromecastTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cast = _cast(_status())
        patcher = patch("beamos_web.devices.chromecast.get_chromecast_from_cast_info", return_value=self.cast)
        self.connect = patcher.start()
        self.addCleanup(patcher.stop)

    def _ctl(self, **kwargs):
        return ChromecastController(connect_timeout=1, command_timeout=0.05, **kwargs)


class ClassifyTest(ChromecastTestCase):
    async def test_no_app_is_idle_and_powered_on(self):
        self.cast.status = _status(app_id=None)
        check = await self._ctl().check(TV)
        self.assertEqual((check.state, check.power, check.flags), (TvState.IDLE, "on", None))
        self.cast.disconnect.assert_called_once_with(timeout=5)

    async def test_idle_backdrop_is_idle(self):
        self.cast.status = _status(app_id=BACKDROP)
        self.assertIs((await self._ctl().check(TV)).state, TvState.IDLE)

    async def test_other_app_is_busy(self):
        self.cast.status = _status(app_id=OTHER_APP)
        self.assertIs((await self._ctl().check(TV)).state, TvState.BUSY)

    async def test_no_status_is_unknown(self):
        self.cast.status = None
        check = await self._ctl().check(TV)
        self.assertEqual((check.state, check.power), (TvState.UNKNOWN, "unknown"))

    async def test_standby_without_app_is_idle_and_power_off(self):
        self.cast.status = _status(app_id=None, standby=True)
        check = await self._ctl().check(TV)
        self.assertEqual((check.state, check.power), (TvState.IDLE, "off"))

    async def test_connect_timeout_is_unreachable(self):
        self.connect.side_effect = RequestTimeout(1, 1)
        with self.assertRaises(TvUnreachable) as ctx:
            await self._ctl().check(TV)
        self.assertEqual(str(ctx.exception), "connect failed")
        self.cast.disconnect.assert_not_called()

    async def test_wait_error_disconnects_and_is_unreachable(self):
        self.cast.wait.side_effect = OSError("no route to " + HOST)
        with self.assertRaises(TvUnreachable) as ctx:
            await self._ctl().check(TV)
        self.assertEqual(str(ctx.exception), "connect failed")
        self.assertNotIn(HOST, str(ctx.exception))
        self.cast.disconnect.assert_called_once_with(timeout=5)

    async def test_disconnect_error_never_raises(self):
        self.cast.disconnect.side_effect = OSError("boom")
        self.assertIs((await self._ctl().check(TV)).state, TvState.IDLE)

    async def test_connects_by_address_on_port_8009_without_discovery(self):
        await self._ctl().check(TV)
        self.connect.assert_called_once()
        info = self.connect.call_args.args[0]
        self.assertEqual(info.services, {HostServiceInfo(HOST, 8009)})
        self.assertEqual((info.host, info.port, info.cast_type), (HOST, 8009, "cast"))
        self.assertIsNone(self.connect.call_args.args[1])
        self.assertEqual(
            self.connect.call_args.kwargs, {"tries": 1, "timeout": 1, "retry_wait": 1}
        )
        self.cast.wait.assert_called_once_with(timeout=1)

    async def test_operation_budget_expiry_is_unreachable(self):
        # Budget is connect + command + 5 seconds; a negative connect timeout leaves none.
        controller = ChromecastController(connect_timeout=-5, command_timeout=0)
        with patch("beamos_web.devices.chromecast._in_cast", side_effect=lambda *a, **k: time.sleep(0.2)):
            with self.assertRaises(TvUnreachable) as ctx:
                await controller.check(TV)
        self.assertEqual(str(ctx.exception), "timed out")


class LaunchTest(ChromecastTestCase):
    async def test_idle_plays_playlist_as_live_hls(self):
        check = await self._ctl().launch_if_idle(TV, PLAYLIST)
        self.assertIs(check.state, TvState.IDLE)
        self.cast.media_controller.play_media.assert_called_once_with(
            PLAYLIST,
            "application/x-mpegURL",
            stream_type="LIVE",
            media_info={"hlsSegmentFormat": "ts"},
            callback_function=ANY,
        )
        self.cast.disconnect.assert_called_once_with(timeout=5)

    async def test_busy_does_not_play(self):
        self.cast.status = _status(app_id=OTHER_APP)
        check = await self._ctl().launch_if_idle(TV, PLAYLIST)
        self.assertIs(check.state, TvState.BUSY)
        self.cast.media_controller.play_media.assert_not_called()
        self.cast.disconnect.assert_called_once_with(timeout=5)

    async def test_callback_not_ok_is_launch_failed(self):
        self.cast.media_controller.play_media.side_effect = lambda url, ct, **kw: kw["callback_function"](False, None)
        with self.assertRaises(TvCommandFailed) as ctx:
            await self._ctl().launch_if_idle(TV, PLAYLIST)
        self.assertEqual(str(ctx.exception), "launch failed")
        self.cast.disconnect.assert_called_once_with(timeout=5)

    async def test_load_failed_reply_quits_our_player_and_fails(self):
        def load_failed(url, content_type, **kwargs):
            self.cast.status = _status(app_id=MEDIA_RECEIVER)  # the player started before the load failed
            kwargs["callback_function"](True, {"type": "LOAD_FAILED"})

        self.cast.media_controller.play_media.side_effect = load_failed
        with self.assertRaises(TvCommandFailed) as ctx:
            await self._ctl().launch_if_idle(TV, PLAYLIST)
        self.assertEqual(str(ctx.exception), "launch failed")
        self.cast.quit_app.assert_called_once_with(timeout=0.05)
        self.cast.disconnect.assert_called_once_with(timeout=5)

    async def test_media_status_reply_is_success(self):
        def media_status(url, content_type, **kwargs):
            kwargs["callback_function"](True, {"type": "MEDIA_STATUS"})

        self.cast.media_controller.play_media.side_effect = media_status
        check = await self._ctl().launch_if_idle(TV, PLAYLIST)
        self.assertIs(check.state, TvState.IDLE)
        self.cast.quit_app.assert_not_called()

    async def test_cancelled_launch_keeps_the_tv_locked_until_its_thread_finishes(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def blocking_play(url, content_type, **kwargs):
            self.cast.status = _status(app_id=MEDIA_RECEIVER)
            started.set()
            release.wait(5)
            kwargs["callback_function"](True, None)

        self.cast.media_controller.play_media.side_effect = blocking_play
        ctl = self._ctl()
        launch = asyncio.ensure_future(ctl.launch_if_idle(TV, PLAYLIST))
        await asyncio.to_thread(started.wait, 5)
        launch.cancel()
        with suppress(asyncio.CancelledError):
            await launch
        end = asyncio.ensure_future(ctl.end(TV))
        await asyncio.sleep(0.1)
        self.assertEqual(self.connect.call_count, 1)  # end waits for the launch thread
        self.assertFalse(end.done())
        release.set()
        await end
        self.assertEqual(self.connect.call_count, 2)
        self.cast.quit_app.assert_called_once_with(timeout=0.05)

    async def test_callback_never_fires_is_launch_failed(self):
        self.cast.media_controller.play_media.side_effect = None
        with self.assertRaises(TvCommandFailed) as ctx:
            await self._ctl().launch_if_idle(TV, PLAYLIST)
        self.assertEqual(str(ctx.exception), "launch failed")
        self.cast.disconnect.assert_called_once_with(timeout=5)


class QuitTest(ChromecastTestCase):
    async def test_home_quits_busy_app(self):
        self.cast.status = _status(app_id=OTHER_APP)
        await self._ctl().home(TV)
        self.cast.quit_app.assert_called_once_with(timeout=0.05)
        self.cast.disconnect.assert_called_once_with(timeout=5)

    async def test_end_quits_busy_app(self):
        self.cast.status = _status(app_id=OTHER_APP)
        await self._ctl().end(TV)
        self.cast.quit_app.assert_called_once_with(timeout=0.05)

    async def test_home_and_end_never_quit_another_app(self):
        self.cast.status = _status(app_id=NETFLIX)
        await self._ctl().home(TV)
        await self._ctl().end(TV)
        self.cast.quit_app.assert_not_called()
        self.cast.disconnect.assert_called()

    async def test_home_and_end_leave_idle_alone(self):
        self.cast.status = _status(app_id=None)
        await self._ctl().home(TV)
        await self._ctl().end(TV)
        self.cast.quit_app.assert_not_called()

    async def test_quit_error_is_command_failed(self):
        self.cast.status = _status(app_id=OTHER_APP)
        self.cast.quit_app.side_effect = RequestTimeout(1, 1)
        with self.assertRaises(TvCommandFailed) as ctx:
            await self._ctl().end(TV)
        self.assertEqual(str(ctx.exception), "quit failed")
        self.cast.disconnect.assert_called_once_with(timeout=5)


class PlaybackTest(ChromecastTestCase):
    def _media(self, state, reason=None, current=12.5, content=PLAYLIST, app=MEDIA_RECEIVER):
        self.cast.status = _status(app_id=app)
        mc = self.cast.media_controller
        mc.status = SimpleNamespace(content_id=content, player_state=state, idle_reason=reason, current_time=current)
        mc.update_status.side_effect = lambda callback_function: callback_function(True, None)

    async def _read(self, **kwargs):
        self._media(**kwargs)
        return await self._ctl().playback(TV, PLAYLIST)

    async def test_playing_reports_current_time_and_state_event(self):
        self.assertEqual(await self._read(state="PLAYING"), Playback("playing", 12.5, ("state:PLAYING",)))

    async def test_playing_without_number_time_has_no_position(self):
        check = await self._read(state="PLAYING", current=None)
        self.assertEqual(check, Playback("playing", None, ("state:PLAYING",)))

    async def test_buffering_is_buffering(self):
        self.assertEqual(await self._read(state="BUFFERING"), Playback("buffering", None, ("state:BUFFERING",)))

    async def test_paused_is_paused(self):
        self.assertEqual(await self._read(state="PAUSED"), Playback("paused", None, ("state:PAUSED",)))

    async def test_idle_cancelled_is_stopped(self):
        check = await self._read(state="IDLE", reason="CANCELLED")
        self.assertEqual(check, Playback("stopped", None, ("state:IDLE", "idle:CANCELLED")))

    async def test_idle_interrupted_is_stopped(self):
        self.assertEqual((await self._read(state="IDLE", reason="INTERRUPTED")).state, "stopped")

    async def test_idle_error_is_error(self):
        check = await self._read(state="IDLE", reason="ERROR")
        self.assertEqual(check, Playback("error", None, ("state:IDLE", "idle:ERROR")))

    async def test_idle_finished_is_error(self):
        self.assertEqual((await self._read(state="IDLE", reason="FINISHED")).state, "error")

    async def test_idle_without_reason_is_buffering(self):
        self.assertEqual(await self._read(state="IDLE"), Playback("buffering", None, ("state:IDLE",)))

    async def test_unknown_state_is_buffering(self):
        self.assertEqual((await self._read(state="UNKNOWN")).state, "buffering")

    async def test_other_app_is_stopped_and_never_quit(self):
        check = await self._read(state="PLAYING", app=NETFLIX)
        self.assertEqual(check, Playback("stopped", None, ("app:other",)))
        self.cast.quit_app.assert_not_called()

    async def test_idle_screen_is_stopped(self):
        self.assertEqual(await self._read(state="IDLE", app=BACKDROP), Playback("stopped", None, ("app:none",)))

    async def test_other_media_is_stopped_and_content_id_never_logged(self):
        self._media(state="PLAYING", content=NETFLIX)
        with self.assertNoLogs("beamos_web", level="DEBUG"):
            check = await self._ctl().playback(TV, PLAYLIST)
        self.assertEqual(check, Playback("stopped", None, ("media:other",)))
        self.assertNotIn(PLAYLIST, repr(check))

    async def test_no_status_is_unreachable(self):
        self.cast.status = None
        with self.assertRaises(TvUnreachable) as ctx:
            await self._ctl().playback(TV, PLAYLIST)
        self.assertEqual(str(ctx.exception), "no status")

    async def test_status_reply_timeout_is_unreachable(self):
        self._media(state="PLAYING")
        self.cast.media_controller.update_status.side_effect = None  # the reply never arrives
        with self.assertRaises(TvUnreachable) as ctx:
            await self._ctl().playback(TV, PLAYLIST)
        self.assertEqual(str(ctx.exception), "no media status")

    async def test_connection_lost_is_unreachable_not_gone(self):
        # The device may keep playing without our connection: the controller only reports it cannot read.
        self.connect.side_effect = RequestTimeout(1, 1)
        with self.assertRaises(TvUnreachable) as ctx:
            await self._ctl().playback(TV, PLAYLIST)
        self.assertEqual(str(ctx.exception), "connect failed")
        self.cast.media_controller.play_media.assert_not_called()

    async def test_reading_never_plays_or_quits(self):
        for state in ("PLAYING", "BUFFERING", "PAUSED", "IDLE", "UNKNOWN"):
            with self.subTest(state=state):
                self._media(state=state, reason="ERROR" if state == "IDLE" else None)
                await self._ctl().playback(TV, PLAYLIST)
                self.cast.media_controller.play_media.assert_not_called()
                self.cast.quit_app.assert_not_called()

    async def test_fresh_controller_reattaches_to_playing_stream(self):
        # After a web restart there is no memory: a new controller reads the same playing stream.
        self._media(state="PLAYING", current=99.0)
        check = await ChromecastController(connect_timeout=1, command_timeout=0.05).playback(TV, PLAYLIST)
        self.assertEqual(check, Playback("playing", 99.0, ("state:PLAYING",)))


class ReplayTest(ChromecastTestCase):
    async def test_replay_plays_playlist_on_media_receiver_and_logs(self):
        with self.assertLogs("beamos_web", level="INFO") as logs:
            await self._ctl().replay(TV, PLAYLIST)
        self.cast.media_controller.play_media.assert_called_once_with(
            PLAYLIST,
            HLS_CONTENT_TYPE,
            stream_type="LIVE",
            media_info={"hlsSegmentFormat": "ts"},
            callback_function=ANY,
        )
        self.assertEqual(logs.output, ["INFO:beamos_web:tv=porch cast=replayed"])
        self.cast.disconnect.assert_called_once_with(timeout=5)

    async def test_replay_load_failed_is_command_failed(self):
        def load_failed(url, content_type, **kwargs):
            kwargs["callback_function"](True, {"type": "LOAD_FAILED"})

        self.cast.media_controller.play_media.side_effect = load_failed
        with self.assertRaises(TvCommandFailed) as ctx:
            await self._ctl().replay(TV, PLAYLIST)
        self.assertEqual(str(ctx.exception), "launch failed")

    async def test_replay_connect_failure_is_unreachable(self):
        self.connect.side_effect = RequestTimeout(1, 1)
        with self.assertRaises(TvUnreachable):
            await self._ctl().replay(TV, PLAYLIST)


class WakeTest(ChromecastTestCase):
    async def test_wake_is_a_no_op(self):
        await self._ctl().wake(TV)
        self.connect.assert_not_called()


class IdentifyTest(ChromecastTestCase):
    async def test_returns_friendly_name_stripped_and_capped(self):
        info = SimpleNamespace(friendly_name="  " + "P" * 50 + "  ")
        with patch("beamos_web.devices.chromecast.dial.get_device_info", return_value=info) as device_info:
            name = await self._ctl().identify(HOST)
        self.assertEqual(name, "P" * 40)
        device_info.assert_called_once_with(HOST, timeout=4)
        self.cast.disconnect.assert_called_once_with(timeout=5)

    async def test_missing_device_info_falls_back(self):
        with patch("beamos_web.devices.chromecast.dial.get_device_info", return_value=None):
            self.assertEqual(await self._ctl().identify(HOST), "Chromecast")

    async def test_connect_failure_is_unreachable(self):
        self.connect.side_effect = RequestTimeout(1, 1)
        with patch("beamos_web.devices.chromecast.dial.get_device_info") as device_info:
            with self.assertRaises(TvUnreachable):
                await self._ctl().identify(HOST)
        device_info.assert_not_called()

    async def test_pairing_is_refused(self):
        with self.assertRaises(TvUnreachable):
            await self._ctl().start_pairing(HOST)


def _fake_controller(name):
    return SimpleNamespace(
        check=AsyncMock(return_value=TvCheck(TvState.IDLE, "on", None)),
        wake=AsyncMock(),
        launch_if_idle=AsyncMock(return_value=TvCheck(TvState.IDLE, "on", None)),
        home=AsyncMock(),
        end=AsyncMock(),
        start_pairing=AsyncMock(return_value=name),
        identify=AsyncMock(return_value=name),
    )


class RoutingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.appletv = _fake_controller("appletv")
        self.chromecast = _fake_controller("chromecast")
        self.router = RoutingController(appletv=self.appletv, chromecast=self.chromecast)
        self.apple_tv = SimpleNamespace(id="living", kind="appletv")
        self.cast_tv = SimpleNamespace(id="porch", kind="chromecast")

    async def test_chromecast_tv_goes_to_chromecast(self):
        await self.router.check(self.cast_tv)
        await self.router.wake(self.cast_tv)
        await self.router.launch_if_idle(self.cast_tv, PLAYLIST)
        await self.router.home(self.cast_tv)
        await self.router.end(self.cast_tv)
        for method in ("check", "wake", "home", "end"):
            getattr(self.chromecast, method).assert_awaited_once_with(self.cast_tv)
        self.chromecast.launch_if_idle.assert_awaited_once_with(self.cast_tv, PLAYLIST)
        self.appletv.check.assert_not_awaited()
        self.appletv.launch_if_idle.assert_not_awaited()

    async def test_apple_tv_goes_to_appletv(self):
        await self.router.check(self.apple_tv)
        await self.router.wake(self.apple_tv)
        await self.router.launch_if_idle(self.apple_tv, PLAYLIST)
        await self.router.home(self.apple_tv)
        await self.router.end(self.apple_tv)
        for method in ("check", "wake", "home", "end"):
            getattr(self.appletv, method).assert_awaited_once_with(self.apple_tv)
        self.appletv.launch_if_idle.assert_awaited_once_with(self.apple_tv, PLAYLIST)
        self.chromecast.check.assert_not_awaited()
        self.chromecast.launch_if_idle.assert_not_awaited()

    async def test_pairing_goes_to_appletv(self):
        self.assertEqual(await self.router.start_pairing("192.0.2.5", "companion"), "appletv")
        self.appletv.start_pairing.assert_awaited_once_with("192.0.2.5", "companion")
        self.chromecast.start_pairing.assert_not_awaited()

    async def test_identify_goes_to_chromecast(self):
        self.assertEqual(await self.router.identify("192.0.2.6"), "chromecast")
        self.chromecast.identify.assert_awaited_once_with("192.0.2.6")
        self.appletv.identify.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
