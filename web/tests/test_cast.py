import asyncio
import contextlib
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, mock

import aiohttp
from aiohttp.test_utils import TestServer

from beamos_web.cast import ACTIVE, MESSAGES, CastBusy, CastConflict, CastManager, CastNotFound
from beamos_web.config import TvConfig
from beamos_web.devices.appletv import AppleTv
from beamos_web.relay import RelayClient, RelayError
from beamos_web.tv import Playback, TvCommandFailed, TvState, TvUnreachable, TvWakeRefused
from tests.fakes import TOKEN, FakeTv, SyntheticRelay, unused_origin

HEADERS = {"Authorization": f"Bearer {TOKEN}"}


class EndsWith(FakeTv):
    """A FakeTv whose end() answers `answer`, as the controller does when a screen is left behind."""

    def __init__(self, answer, states, **kwargs):
        super().__init__(states, **kwargs)
        self.answer = answer

    async def end(self, tv):
        await super().end(tv)
        return self.answer


class HeldTv(FakeTv):
    """A sleeping FakeTv that stops at one step ("check", "wake", or "recheck" after the wake) until `go` is set."""

    def __init__(self, step):
        super().__init__([TvState.ASLEEP, TvState.IDLE])
        self.step = step
        self.reached, self.go = asyncio.Event(), asyncio.Event()
        self.cancelled = False

    async def _hold(self, step):
        if step != self.step:
            return
        self.reached.set()
        try:
            await self.go.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise

    async def check(self, tv):
        await self._hold("recheck" if self.wake_calls else "check")
        return await super().check(tv)

    async def wake(self, tv):
        await self._hold("wake")
        await super().wake(tv)


class ScriptedTv(FakeTv):
    """A FakeTv whose player script is cleared by a successful relaunch: the TV plays again after a heal."""

    async def launch_if_idle(self, tv, playlist):
        check = await super().launch_if_idle(tv, playlist)
        if check.state is TvState.IDLE:
            self.playbacks = []
        return check

URL = "https://example.com/show"
TVS = (SimpleNamespace(id="living-room", name="Living Room", kind="appletv", airplay_credentials="ap-lr"),
       SimpleNamespace(id="den", name="Den", kind="appletv", airplay_credentials="ap-den"),
       SimpleNamespace(id="office", name="Office", kind="appletv", airplay_credentials="ap-of"))
NEVER = 10**9


async def settle(manager, timeout=5.0):
    deadline = time.monotonic() + timeout
    while manager.snapshot()["phase"] in ACTIVE:
        if time.monotonic() > deadline:
            raise AssertionError("cast job did not finish")
        await asyncio.sleep(0.01)
    # "failed" is set before the scoped relay cleanup is awaited, so wait for the job task too.
    task = manager._task
    if task is not None:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), max(deadline - time.monotonic(), 0.1))
    return manager.snapshot()


class CastTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.http = aiohttp.ClientSession()
        self.addAsyncCleanup(self.http.close)
        await self.start_relay()

    def manager(self, tv, relay=None, tvs=TVS, **overrides):
        options = {"ready_timeout": 0.3, "poll_interval": 0.01, "tv_timeout": 1.0}
        options.update(overrides)
        manager = CastManager(relay or self.client, tv, tvs, **options)
        self.addAsyncCleanup(manager.close)
        return manager

    def assert_no_secrets(self, lines, playlist):
        token = playlist.split("/")[-2]
        for line in lines:
            self.assertNotIn("http", line)
            self.assertNotIn(token, line)

    async def cast(self, manager, tv_id="living-room"):
        manager.start(tv_id, URL)
        return await settle(manager)

    def assert_failed(self, snap, code, message):
        self.assertEqual(snap["phase"], "failed")
        self.assertEqual(snap["error"], {"code": code, "message": message})

    def assert_own_stream_stopped(self, snap, tv):
        """The stream had started beside the TV check: it is stopped, no other is, and the TV got nothing."""
        self.assertEqual(self.relay.received_urls, [URL])
        self.assertIsNotNone(snap["streamId"])
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(tv.launched, [])

    async def test_success_hands_playlist_to_tv(self):
        tv = FakeTv([TvState.IDLE])
        m = self.manager(tv)
        with self.assertLogs("beamos_web", level="INFO") as logs:
            snap = m.start("living-room", URL)
            self.assertEqual(snap["phase"], "checking_tv")
            self.assertEqual(snap["tv"], {"id": "living-room", "name": "Living Room", "kind": "appletv"})
            final = await settle(m)
        playlist = self.relay.playlists[-1]
        self.assertEqual(final["phase"], "playing")
        self.assertIsNone(final["error"])
        self.assertTrue(final["startedAt"].endswith("Z"))
        self.assertEqual(set(final), {"phase", "tv", "streamId", "error", "startedAt", "waitedSeconds", "moveError", "finding", "found", "screen", "waitingFor", "leftOpen"})
        self.assertEqual(final["streamId"], self.relay.stream_id)
        self.assertEqual(self.relay.received_urls, [URL])
        self.assertEqual(tv.launched, [("living-room", playlist)])
        self.assertEqual(self.relay.stop_requests, [])
        m.mark_ended()
        self.assertEqual(m.snapshot()["phase"], "ended")
        self.assert_no_secrets(logs.output, playlist)

    async def test_relay_busy(self):
        self.relay.start_status = 409
        tv = FakeTv([TvState.IDLE])
        snap = await self.cast(self.manager(tv))
        self.assert_failed(snap, "relay_busy", "Another stream is already running. Stop it first.")
        self.assertEqual(tv.launched, [])
        self.assertEqual(self.relay.stop_requests, [])

    async def test_relay_offline(self):
        client = RelayClient(unused_origin(), TOKEN, self.http, timeout=2.0)
        tv = FakeTv([TvState.IDLE])
        snap = await self.cast(self.manager(tv, relay=client))
        self.assert_failed(snap, "relay_unreachable", "Can't reach the Beamos service.")
        self.assertEqual(tv.check_calls, 0)
        self.assertEqual(tv.wake_calls, 0)
        self.assertEqual(tv.launched, [])

    async def test_relay_already_running_is_busy_before_tv(self):
        async with self.http.post(f"{self.api}/streams", json={"url": "https://other.example/x"},
                                  headers=HEADERS) as resp:
            self.assertEqual(resp.status, 202)
        tv = FakeTv([TvState.ASLEEP])
        snap = await self.cast(self.manager(tv))
        self.assert_failed(snap, "relay_busy", "Another stream is already running. Stop it first.")
        self.assertEqual(tv.check_calls, 0)
        self.assertEqual(tv.wake_calls, 0)
        self.assertEqual(self.relay.stop_requests, [])

    async def test_bad_playlist_url_stops_own_stream(self):
        self.relay.playlist_override = "http://192.0.2.5:18763/abc/index.m3u8"
        tv = FakeTv([TvState.IDLE])
        snap = await self.cast(self.manager(tv))
        self.assert_failed(snap, "stream_failed", "The stream failed to start.")
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(tv.launched, [])

    async def test_unexpected_error_stops_own_stream(self):
        class BrokenTv(FakeTv):
            async def launch_if_idle(self, tv, url):
                raise RuntimeError("bug")

        snap = await self.cast(self.manager(BrokenTv([TvState.IDLE])))
        self.assert_failed(snap, "internal", "Something went wrong. Try again.")
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])
        self.assertIsNone(self.relay.stream_id)

    async def test_tv_busy_stops_own_stream(self):
        tv = FakeTv([TvState.BUSY])
        snap = await self.cast(self.manager(tv))
        self.assert_failed(snap, "tv_busy", "Living Room is playing something, so nothing was sent to it.")
        self.assert_own_stream_stopped(snap, tv)

    async def test_tv_unknown(self):
        tv = FakeTv([TvState.UNKNOWN])
        snap = await self.cast(self.manager(tv))
        self.assert_failed(snap, "tv_unknown",
                           "Couldn't tell whether Living Room is playing, so nothing was sent to it.")
        self.assert_own_stream_stopped(snap, tv)

    async def test_tv_unreachable(self):
        tv = FakeTv([TvState.IDLE], unreachable=True)
        snap = await self.cast(self.manager(tv))
        self.assert_failed(snap, "tv_unreachable", "Can't reach Living Room. Check that it is on and connected.")
        self.assert_own_stream_stopped(snap, tv)

    async def test_tv_needs_pairing(self):
        tv = FakeTv([TvState.IDLE], needs_pairing_ids={"living-room"})
        snap = await self.cast(self.manager(tv))
        self.assert_failed(snap, "tv_needs_pairing",
                           "Living Room needs to be paired again before it can play. Open Settings and choose Pair again.")
        self.assert_own_stream_stopped(snap, tv)
        self.assertEqual(tv.launched, [])

    async def test_tv_check_timeout_is_unreachable(self):
        tv = FakeTv([TvState.IDLE], delay=1.0)
        snap = await self.cast(self.manager(tv, tv_timeout=0.05))
        self.assert_failed(snap, "tv_unreachable", "Can't reach Living Room. Check that it is on and connected.")
        self.assert_own_stream_stopped(snap, tv)

    async def test_asleep_then_woken_then_plays(self):
        tv = FakeTv([TvState.ASLEEP, TvState.IDLE])
        snap = await self.cast(self.manager(tv))
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(tv.wake_calls, 1)
        self.assertEqual(len(tv.launched), 1)

    async def test_asleep_and_wake_does_not_change_state(self):
        tv = FakeTv([TvState.ASLEEP])
        snap = await self.cast(self.manager(tv))
        self.assert_failed(snap, "tv_wake_failed", "Living Room didn't wake up.")
        self.assertEqual(tv.wake_calls, 1)
        self.assert_own_stream_stopped(snap, tv)
        self.assertEqual(tv.launched, [])

    async def test_tv_busy_at_launch_stops_own_stream(self):
        tv = FakeTv([TvState.IDLE, TvState.BUSY])
        snap = await self.cast(self.manager(tv))
        self.assert_failed(snap, "tv_busy", "Living Room is playing something, so nothing was sent to it.")
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(tv.launched, [])

    async def test_launch_failure_stops_own_stream(self):
        tv = FakeTv([TvState.IDLE], launch_raises=True)
        snap = await self.cast(self.manager(tv))
        self.assert_failed(snap, "launch_failed", "Couldn't start the video on Living Room.")
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])

    async def test_cast_to_roku_without_airplay_credentials_needs_pairing(self):
        tvs = (SimpleNamespace(id="den", name="Den", kind="roku", airplay_credentials=None),)
        tv = FakeTv([TvState.IDLE])
        snap = await self.cast(self.manager(tv, tvs=tvs), "den")
        self.assert_failed(snap, "tv_needs_pairing",
                           "Den needs to be paired again before it can play. Open Settings and choose Pair again.")
        self.assertEqual(self.relay.received_urls, [])
        self.assertEqual(tv.check_calls, 0)
        self.assertEqual(tv.launched, [])

    async def test_launch_wake_refused_stops_own_stream(self):
        class WakeRefused(FakeTv):
            async def launch_if_idle(self, tv, url):
                raise TvWakeRefused("Den refused")

        snap = await self.cast(self.manager(WakeRefused([TvState.IDLE])))
        self.assert_failed(snap, "tv_wake_refused",
                           "Living Room didn't wake up. Turn it on with its remote, then try again. To let Beamos "
                           "turn it on, allow Network access on the Roku in Settings › System › Advanced system "
                           "settings › Control by mobile apps.")
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])

    async def test_ready_timeout_stops_own_stream(self):
        self.relay.ready_after = NEVER
        tv = FakeTv([TvState.IDLE])
        m = self.manager(tv)
        with self.assertLogs("beamos_web", level="INFO") as logs:
            snap = await self.cast(m)
        self.assert_failed(snap, "stream_timeout",
                           "The stream wasn't ready after 90 seconds.")
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])
        self.assertEqual(tv.launched, [])
        self.assert_no_secrets(logs.output, self.relay.playlists[-1])

    async def test_stream_replaced_during_wait_does_not_touch_relay(self):
        self.relay.ready_after = NEVER
        self.relay.replace_after = 1
        snap = await self.cast(self.manager(FakeTv([TvState.IDLE])))
        self.assert_failed(snap, "stream_replaced",
                           "Another stream replaced this one before it was ready.")
        self.assertEqual(self.relay.stop_requests, [])

    async def test_stream_failed_known_code_uses_fixed_text(self):
        self.relay.fail_with = "no_stream_found"
        tv = FakeTv([TvState.IDLE])
        snap = await self.cast(self.manager(tv))
        self.assert_failed(snap, "stream_failed",
                           "The stream failed to start. No video stream was found on that page.")
        self.assertEqual(self.relay.stop_requests, [])
        self.assertEqual(tv.launched, [])

    async def test_stream_failed_hides_unknown_service_text(self):
        self.relay.fail_with = "boom at https://secret.example/source"
        tv = FakeTv([TvState.IDLE])
        snap = await self.cast(self.manager(tv))
        self.assert_failed(snap, "stream_failed", "The stream failed to start.")
        self.assertNotIn("secret.example", str(snap))
        self.assertEqual(self.relay.stop_requests, [])
        self.assertEqual(tv.launched, [])

    async def test_precheck_allows_stale_failed_relay_stream(self):
        self.relay.stream_id = "a" * 24
        self.relay._state = "failed"
        self.relay._error = "no_stream_found"
        snap = await self.cast(self.manager(FakeTv([TvState.IDLE])))
        self.assertEqual(snap["phase"], "playing")
        self.assertNotEqual(self.relay.stream_id, "a" * 24)

    async def test_poll_errors_are_tolerated_until_ready(self):
        class PollBreakingTv(FakeTv):
            async def check(self, tv):
                # Runs after the relay precheck and before the stream starts, so the errors hit the wait loop.
                relay.fail_polls = 2
                return await super().check(tv)

        relay = self.relay
        snap = await self.cast(self.manager(PollBreakingTv([TvState.IDLE])))
        self.assertEqual(snap["phase"], "playing")

    async def test_cast_while_active_is_busy(self):
        self.relay.ready_after = NEVER
        m = self.manager(FakeTv([TvState.IDLE]), ready_timeout=5.0)
        m.start("living-room", URL)
        with self.assertRaises(CastBusy):
            m.start("den", URL)
        self.assertTrue(await m.cancel())

    async def test_cancel_during_starting_stream_stops_issued_stream(self):
        self.relay.start_delay = 0.2
        tv = FakeTv([TvState.IDLE])
        m = self.manager(tv, ready_timeout=5.0)
        m.start("living-room", URL)
        while m.snapshot()["phase"] != "starting_stream":
            await asyncio.sleep(0.005)
        self.assertTrue(await m.cancel())
        snap = m.snapshot()
        self.assertEqual(snap["phase"], "cancelled")
        self.assertIsNotNone(snap["streamId"])
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(tv.launched, [])
        self.assertEqual(tv.check_calls, 0)
        self.assertEqual(tv.wake_calls, 0)
        self.assertFalse(await m.cancel())

    async def test_start_while_previous_cleanup_is_running_is_busy(self):
        self.relay.ready_after = NEVER
        release = asyncio.Event()
        real_stop = self.client.stop

        async def slow_stop(stream_id):
            await release.wait()
            return await real_stop(stream_id)

        self.client.stop = slow_stop
        m = self.manager(FakeTv([TvState.IDLE]), ready_timeout=0.05)
        m.start("living-room", URL)
        while m.snapshot()["phase"] in ACTIVE:
            await asyncio.sleep(0.005)
        self.assertEqual(m.snapshot()["phase"], "failed")
        with self.assertRaises(CastBusy):
            m.start("den", URL)
        release.set()
        deadline = time.monotonic() + 5.0
        while self.relay.stream_id is not None:
            if time.monotonic() > deadline:
                raise AssertionError("cleanup stop did not run")
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)  # the answer to that stop is still on its way
        self.assertIsNotNone(m.start("den", URL))

    async def test_unknown_tv_raises_key_error(self):
        m = self.manager(FakeTv([TvState.IDLE]))
        with self.assertRaises(KeyError):
            m.start("nope", URL)
        self.assertEqual(m.snapshot()["phase"], "idle")
        self.assertEqual(self.relay.received_urls, [])

    async def wait_phase(self, m, phase):
        while m.snapshot()["phase"] != phase:
            await asyncio.sleep(0.005)

    async def test_close_during_starting_stream_stops_issued_stream(self):
        self.relay.start_delay = 0.2
        tv = FakeTv([TvState.IDLE])
        m = self.manager(tv, ready_timeout=5.0)
        m.start("living-room", URL)
        await self.wait_phase(m, "starting_stream")
        await m.close()
        snap = m.snapshot()
        self.assertEqual(snap["phase"], "cancelled")
        self.assertIsNotNone(snap["streamId"])
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(tv.launched, [])

    async def test_close_during_wait_stops_own_stream_once(self):
        self.relay.ready_after = NEVER
        tv = FakeTv([TvState.IDLE])
        m = self.manager(tv, ready_timeout=5.0)
        m.start("living-room", URL)
        await self.wait_phase(m, "waiting_for_stream")
        own = m.stream_id
        await m.close()
        await m.close()
        self.assertEqual(m.snapshot()["phase"], "cancelled")
        self.assertEqual(self.relay.stop_requests, [own])
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(tv.launched, [])

    async def test_close_during_wait_never_stops_a_replacement(self):
        self.relay.ready_after = NEVER
        m = self.manager(FakeTv([TvState.IDLE]), ready_timeout=5.0, poll_interval=10.0)
        m.start("living-room", URL)
        await self.wait_phase(m, "waiting_for_stream")
        own = m.stream_id
        self.relay.stream_id = "s-replacement"  # another session replaced it before the job polled again
        await m.close()
        self.assertEqual(self.relay.stop_requests, [own])  # scoped request, refused with 409
        self.assertEqual(self.relay.stream_id, "s-replacement")

    async def test_close_after_cancel_does_not_stop_again(self):
        self.relay.ready_after = NEVER
        m = self.manager(FakeTv([TvState.IDLE]), ready_timeout=5.0)
        m.start("living-room", URL)
        await self.wait_phase(m, "waiting_for_stream")
        self.assertTrue(await m.cancel())
        await m.close()
        self.assertEqual(self.relay.stop_requests, [])

    async def test_close_while_playing_preserves_playback(self):
        tv = FakeTv([TvState.IDLE])
        m = self.manager(tv)
        snap = await self.cast(m)
        self.assertEqual(snap["phase"], "playing")
        await m.close()
        self.assertEqual(m.snapshot()["phase"], "playing")
        self.assertEqual(self.relay.stop_requests, [])
        self.assertEqual(self.relay.stream_id, snap["streamId"])

    async def test_close_while_launching_does_not_stop_stream(self):
        tv = FakeTv([TvState.IDLE], delay=0.3)
        m = self.manager(tv, ready_timeout=5.0)
        m.start("living-room", URL)
        await self.wait_phase(m, "launching")
        await m.close()
        self.assertEqual(m.snapshot()["phase"], "cancelled")
        self.assertEqual(self.relay.stop_requests, [])

    async def test_close_before_the_first_step_never_touches_relay(self):
        m = self.manager(FakeTv([TvState.IDLE]))
        m.start("living-room", URL)
        await m.close()
        self.assertEqual(m.snapshot()["phase"], "cancelled")
        self.assertEqual(self.relay.received_urls, [])
        self.assertEqual(self.relay.stop_requests, [])

    # ---- the stream starts while the TV is checked and woken ----

    async def reach(self, step, ready_after=0, **overrides):
        """A cast held at one step of the overlap: its TV answers nothing more."""
        self.relay.ready_after = ready_after
        tv = HeldTv(step)
        m = self.manager(tv, ready_timeout=5.0, tv_timeout=30.0, **overrides)
        m.start("living-room", URL, owner=self.OWNER)
        await asyncio.wait_for(tv.reached.wait(), 5)
        return m, tv

    async def test_a_refused_cast_never_touches_a_sleeping_tv(self):
        for status, code in ((400, "relay_rejected"), (401, "relay_auth"), (409, "relay_busy"), (500, "relay_bad_response")):
            self.relay.start_status = status
            tv = FakeTv([TvState.ASLEEP, TvState.IDLE])
            snap = await self.cast(self.manager(tv))
            self.assertEqual((snap["phase"], snap["error"]["code"]), ("failed", code))
            self.assertEqual((tv.check_calls, tv.wake_calls, tv.launch_calls), (0, 0, 0))

    async def test_a_tv_that_fails_leaves_the_relay_free_for_the_next_cast(self):
        for tv, code in ((FakeTv([TvState.IDLE], unreachable=True), "tv_unreachable"),
                         (FakeTv([TvState.ASLEEP, TvState.ASLEEP]), "tv_wake_failed"),
                         (FakeTv([TvState.BUSY]), "tv_busy")):
            with self.subTest(code):
                self.relay.received_urls.clear()
                self.relay.stop_requests.clear()
                snap = await self.cast(self.manager(tv))
                self.assertEqual((snap["phase"], snap["error"]["code"]), ("failed", code))
                self.assert_own_stream_stopped(snap, tv)
                following = FakeTv([TvState.IDLE])
                self.assertEqual((await self.cast(self.manager(following)))["phase"], "playing")
                self.assertEqual(len(following.launched), 1)
                self.relay.stream_id, self.relay._state = None, "idle"

    async def test_stream_becomes_ready_while_the_tv_wakes_and_is_launched_once(self):
        m, tv = await self.reach("wake")
        while self.relay._state != "ready":
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)
        snap = m.snapshot()
        self.assertEqual(snap["phase"], "waking_tv")  # what the page shows stays true
        self.assertEqual(snap["streamId"], self.relay.stream_id)
        self.assertEqual(tv.launched, [])
        tv.go.set()
        self.assertEqual((await settle(m))["phase"], "playing")
        self.assertEqual(tv.launched, [("living-room", self.relay.playlists[-1])])
        self.assertEqual(self.relay.received_urls, [URL])

    async def test_cancel_during_each_overlapping_step_sends_the_tv_nothing_more(self):
        for step, phase in (("check", "checking_tv"), ("wake", "waking_tv"), ("recheck", "waking_tv")):
            for ready_after in (0, NEVER):
                with self.subTest(step=step, stream="ready" if ready_after == 0 else "starting"):
                    self.relay.stop_requests.clear()
                    m, tv = await self.reach(step, ready_after)
                    own = m.stream_id
                    self.assertEqual(m.snapshot()["phase"], phase)
                    view = await asyncio.wait_for(m.stop_cast(m.cast_id, self.OWNER), 2)
                    self.assertEqual(view["phase"], "cancelled")
                    self.assertTrue(tv.cancelled)
                    self.assertEqual(self.relay.stop_requests, [own])
                    self.assertIsNone(self.relay.stream_id)
                    self.assertEqual(tv.launch_calls, 0)

    async def test_page_cancel_during_the_tv_check_leaves_the_stop_to_the_stop_route(self):
        m, tv = await self.reach("check")
        self.assertTrue(await m.cancel())
        self.assertEqual(m.snapshot()["phase"], "cancelled")
        self.assertTrue(tv.cancelled)
        self.assertEqual(self.relay.stop_requests, [])

    async def test_close_during_the_tv_steps_stops_own_stream_only(self):
        for step in ("check", "wake"):
            for replaced in (False, True):
                with self.subTest(step=step, replaced=replaced):
                    self.relay.stop_requests.clear()
                    self.relay.stream_id = None
                    m, tv = await self.reach(step, NEVER, poll_interval=10.0)
                    own = m.stream_id
                    if replaced:
                        self.relay.stream_id = "s-replacement"
                    await m.close()
                    self.assertEqual(self.relay.stop_requests, [own])
                    self.assertEqual(self.relay.stream_id, "s-replacement" if replaced else None)
                    self.assertTrue(tv.cancelled)

    async def test_stream_that_fails_while_the_tv_wakes_ends_the_cast_at_once(self):
        for change, code in (("failed", "stream_failed"), ("replaced", "stream_replaced"), ("idle", "stream_stopped")):
            with self.subTest(change):
                self.relay.stop_requests.clear()
                self.relay.stream_id = None
                m, tv = await self.reach("wake", NEVER)
                if change == "failed":
                    self.relay._state, self.relay._error = "failed", "not_live"
                elif change == "replaced":
                    self.relay.stream_id = "s-replacement"
                else:
                    self.relay._state = "idle"
                with self.assertLogs("beamos_web", level="INFO"):
                    snap = await settle(m)
                self.assertEqual((snap["phase"], snap["error"]["code"]), ("failed", code))
                self.assertTrue(tv.cancelled)
                self.assertEqual(tv.launch_calls, 0)
                self.assertEqual(self.relay.stop_requests, [])
                self.relay._error = None

    async def test_a_stream_lost_after_it_was_ready_is_not_launched(self):
        m, tv = await self.reach("wake", poll_interval=0.2)
        while self.relay._state != "ready":
            await asyncio.sleep(0.005)
        self.relay.stream_id = "s-replacement"
        tv.go.set()  # the TV is ready before the next poll
        snap = await settle(m)
        self.assertEqual(snap["error"]["code"], "stream_replaced")
        self.assertEqual(tv.launch_calls, 0)

    async def test_a_slow_tv_does_not_time_out_a_ready_stream_but_a_late_stream_does(self):
        tv = HeldTv("wake")
        m = self.manager(tv, ready_timeout=0.1, tv_timeout=30.0)
        m.start("living-room", URL)
        await asyncio.sleep(0.3)  # three times the limit
        self.relay.offline = True  # one lost poll after the first limit is still tolerated
        await asyncio.sleep(0.03)
        self.relay.offline = False
        self.assertEqual(m.snapshot()["phase"], "waking_tv")
        tv.go.set()
        self.assertEqual((await settle(m))["phase"], "playing")
        self.relay.ready_after = NEVER
        tv = HeldTv("wake")
        m = self.manager(tv, ready_timeout=0.1, tv_timeout=30.0)
        self.relay.stream_id = None
        self.relay._state = "idle"
        snap = await self.cast(m)
        self.assertEqual(snap["error"]["code"], "stream_timeout")
        self.assertTrue(tv.cancelled)

    async def test_start_times_are_logged_without_addresses(self):
        with self.assertLogs("beamos_web", level="INFO") as logs:
            m = self.manager(FakeTv([TvState.ASLEEP, TvState.IDLE]), monitor_interval=0.02)
            await self.cast(m)
            while not any("picture" in line for line in logs.output):
                await asyncio.sleep(0.01)
        [line] = [line for line in logs.output if "start_times" in line]
        self.assertRegex(line, r"cast tv=living-room start_times result=playing accepted=\d+\.\d tv_checked=\S+ tv_woken=\S+ "
                               r"tv_ready=\S+ stream_ready=\S+ launching=\S+ total=\d+\.\d$")
        self.assert_no_secrets(logs.output, self.relay.playlists[-1])
        with self.assertLogs("beamos_web", level="INFO") as logs:
            await self.cast(self.manager(FakeTv([TvState.BUSY])))
        self.assertTrue(any("start_times result=relay_busy" in line for line in logs.output))

    async def test_cancel_during_wait_leaves_relay_alone(self):
        self.relay.ready_after = NEVER
        m = self.manager(FakeTv([TvState.IDLE]), ready_timeout=5.0)
        m.start("living-room", URL)
        await asyncio.sleep(0.05)
        self.assertTrue(await m.cancel())
        self.assertEqual(m.snapshot()["phase"], "cancelled")
        self.assertEqual(m.stream_id, self.relay.stream_id)
        self.assertIsNotNone(self.relay.stream_id)
        self.assertEqual(self.relay.stop_requests, [])
        self.assertFalse(await m.cancel())

    # ---- project API: ownership, scoped pause, live-edge resume ----

    OWNER = "proj"

    async def api_cast(self, tv, **overrides):
        m = self.manager(tv, **overrides)
        m.start("living-room", URL, owner=self.OWNER)
        cid = m.cast_id
        snap = await settle(m)
        self.assertEqual(snap["phase"], "playing")
        return m, cid

    async def paused_cast(self, tv, **overrides):
        m, cid = await self.api_cast(tv, **overrides)
        first = m.stream_id
        await m.pause(cid, self.OWNER)
        return m, cid, first

    def hold_stop(self):
        """Make relay stops wait for the returned event."""
        release = asyncio.Event()
        real_stop = self.client.stop

        async def slow_stop(stream_id):
            await release.wait()
            return await real_stop(stream_id)

        self.client.stop = slow_stop
        return release

    async def test_ownership_and_cast_id_before_stream(self):
        tv = FakeTv([TvState.IDLE], delay=0.2)
        m = self.manager(tv)
        m.start("living-room", URL, owner=self.OWNER)
        cid = m.cast_id
        self.assertTrue(cid)
        view = m.view(cid, self.OWNER)
        self.assertEqual(view["phase"], "checking_tv")
        self.assertEqual(view["tvId"], "living-room")
        self.assertIsNone(m.stream_id)
        self.assertEqual(set(view), {"castId", "tvId", "phase", "error", "startedAt", "pausedAt", "waitedSeconds"})
        with self.assertRaises(CastNotFound):
            m.view(cid, "other")
        with self.assertRaises(CastNotFound):
            m.view("nope", self.OWNER)
        await settle(m)
        self.assertEqual(m.view(cid, self.OWNER)["phase"], "playing")
        self.assertEqual(set(m.snapshot()), {"phase", "tv", "streamId", "error", "startedAt", "waitedSeconds", "moveError", "finding", "found", "screen", "waitingFor", "leftOpen"})

    async def test_page_cast_is_never_visible(self):
        m = self.manager(FakeTv([TvState.IDLE]))
        await self.cast(m)
        self.assertTrue(m.cast_id)
        with self.assertRaises(CastNotFound):
            m.view(m.cast_id, self.OWNER)
        with self.assertRaises(CastNotFound):
            await m.pause(m.cast_id, self.OWNER)
        with self.assertRaises(CastNotFound):
            await m.stop_cast(m.cast_id, self.OWNER)
        with self.assertRaises(CastNotFound):
            m.resume(m.cast_id, self.OWNER)
        self.assertIsNone(m._state["source"])
        self.assertEqual(self.relay.stop_requests, [])

    async def test_pause_success_is_scoped_delete(self):
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]))
        own = m.stream_id
        view = await m.pause(cid, self.OWNER)
        self.assertEqual(view["phase"], "paused")
        self.assertTrue(view["pausedAt"].endswith("Z"))
        self.assertIsNone(view["error"])
        self.assertEqual(self.relay.stop_requests, [own])
        self.assertIsNone(m.stream_id)
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(m.snapshot()["phase"], "paused")
        self.assertNotIn("paused", ACTIVE)

    async def test_pause_when_not_playing_leaves_relay_alone(self):
        m = self.manager(FakeTv([TvState.IDLE], delay=0.3))
        m.start("living-room", URL, owner=self.OWNER)
        with self.assertRaises(CastConflict) as ctx:
            await m.pause(m.cast_id, self.OWNER)
        self.assertEqual(ctx.exception.code, "not_playing")
        self.assertEqual(self.relay.stop_requests, [])
        self.assertTrue(await m.cancel())

    async def test_pause_after_replacement_ends_cast_and_spares_replacement(self):
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]))
        own = m.stream_id
        self.relay.stream_id = "s-replacement"
        with self.assertRaises(CastConflict) as ctx:
            await m.pause(cid, self.OWNER)
        self.assertEqual(ctx.exception.code, "stream_changed")
        self.assertEqual(m.view(cid, self.OWNER)["phase"], "ended")
        self.assertIsNone(m._state["source"])
        self.assertEqual(self.relay.stop_requests, [own])
        self.assertEqual(self.relay.stream_id, "s-replacement")

    async def test_pause_with_relay_unreachable_stays_playing(self):
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]))
        m._relay = RelayClient(unused_origin(), TOKEN, self.http, timeout=2.0)
        with self.assertRaises(RelayError) as ctx:
            await m.pause(cid, self.OWNER)
        self.assertEqual(ctx.exception.code, "relay_unreachable")
        self.assertEqual(m.view(cid, self.OWNER)["phase"], "playing")
        self.assertIsNotNone(m._state["source"])

    async def test_resume_launches_new_stream_with_same_url_and_cast_id(self):
        tv = FakeTv([TvState.IDLE])
        m, cid, first = await self.paused_cast(tv)
        view = m.resume(cid, self.OWNER)
        self.assertEqual(view["castId"], cid)
        self.assertEqual(view["phase"], "checking_tv")
        self.assertTrue(view["pausedAt"])
        snap = await settle(m)
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(m.cast_id, cid)
        self.assertNotEqual(snap["streamId"], first)
        self.assertEqual(self.relay.received_urls, [URL, URL])
        self.assertEqual(len(tv.launched), 2)
        self.assertEqual(tv.launched[1], ("living-room", self.relay.playlists[1]))
        self.assertNotEqual(tv.launched[0][1], tv.launched[1][1])
        self.assertEqual(tv.wake_calls, 0)
        self.assertEqual(self.relay.stop_requests, [first])
        # a playing cast can pause again
        await m.pause(cid, self.OWNER)
        self.assertEqual(self.relay.stop_requests, [first, snap["streamId"]])

    async def test_resume_skips_to_the_live_edge(self):
        now = [1000.0]
        self.relay.live_clock = lambda: now[0]
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]))
        last_served = self.relay.playlist_window()[-1]
        await m.pause(cid, self.OWNER)
        now[0] += 60.0  # the live source moves on while paused
        m.resume(cid, self.OWNER)
        self.assertEqual((await settle(m))["phase"], "playing")
        self.assertEqual(self.relay.first_sequences, [500, 530])
        self.assertEqual(self.relay.first_sequences[-1], int(now[0] // self.relay.segment_seconds))
        window = self.relay.playlist_window()
        self.assertEqual(window, [530])
        self.assertGreater(min(window), last_served)

    async def test_resume_tv_failures_return_to_paused_and_retry_succeeds(self):
        # cast: check, launch; resume 1: check busy; resume 2: check unknown; resume 3: check idle, launch busy;
        # resume 4: check asleep; resume 5: check idle, launch asleep; resume 6: succeeds.
        S = TvState
        tv = FakeTv([S.IDLE, S.IDLE, S.BUSY, S.UNKNOWN, S.IDLE, S.BUSY, S.ASLEEP, S.IDLE, S.ASLEEP, S.IDLE, S.IDLE])
        m, cid, first = await self.paused_cast(tv)
        expected = ["tv_busy", "tv_unknown", "tv_busy", "tv_asleep", "tv_asleep"]
        for code in expected:
            m.resume(cid, self.OWNER)
            await settle(m)
            view = m.view(cid, self.OWNER)
            self.assertEqual(view["phase"], "paused")
            self.assertEqual(view["error"]["code"], code)
            self.assertIsNone(m.stream_id)
            self.assertIsNone(self.relay.stream_id)
        self.assertEqual(m.view(cid, self.OWNER)["error"]["message"],
                         "Living Room is asleep, so nothing was sent to it. Wake it and try again.")
        self.assertEqual(tv.wake_calls, 0)
        self.assertEqual(len(tv.launched), 1)
        # Every resume started its own stream, and each was stopped, scoped.
        self.assertEqual(len(self.relay.received_urls), 1 + 5)
        self.assertEqual(len(self.relay.stop_requests), 1 + 5)
        self.assertEqual(len(set(self.relay.stop_requests)), 6)
        m.resume(cid, self.OWNER)
        self.assertEqual((await settle(m))["phase"], "playing")
        self.assertEqual(m.view(cid, self.OWNER)["error"], None)
        self.assertEqual(tv.wake_calls, 0)

    async def test_resume_unreachable_tv_returns_to_paused(self):
        tv = FakeTv([TvState.IDLE])
        m, cid, _ = await self.paused_cast(tv)
        tv.unreachable = True
        m.resume(cid, self.OWNER)
        await settle(m)
        view = m.view(cid, self.OWNER)
        self.assertEqual((view["phase"], view["error"]["code"]), ("paused", "tv_unreachable"))

    async def test_resume_while_relay_busy_leaves_other_stream_alone(self):
        tv = FakeTv([TvState.IDLE])
        m, cid, first = await self.paused_cast(tv)
        async with self.http.post(f"{self.api}/streams", json={"url": "https://other.example/x"},
                                  headers=HEADERS) as resp:
            self.assertEqual(resp.status, 202)
        other = self.relay.stream_id
        m.resume(cid, self.OWNER)
        await settle(m)
        view = m.view(cid, self.OWNER)
        self.assertEqual((view["phase"], view["error"]["code"]), ("paused", "relay_busy"))
        self.assertEqual(self.relay.stop_requests, [first])
        self.assertEqual(self.relay.stream_id, other)
        self.assertEqual(tv.check_calls, 1)  # never even checked the TV

    async def test_resume_stream_replaced_spares_replacement(self):
        tv = FakeTv([TvState.IDLE])
        m, cid, first = await self.paused_cast(tv)
        self.relay.ready_after = NEVER
        self.relay.replace_after = 1
        m.resume(cid, self.OWNER)
        await settle(m)
        view = m.view(cid, self.OWNER)
        self.assertEqual((view["phase"], view["error"]["code"]), ("paused", "stream_replaced"))
        replacement = self.relay.stream_id
        self.assertIsNotNone(replacement)
        self.assertNotIn(replacement, self.relay.stop_requests)  # only the scoped, refused DELETE of our own id
        self.assertEqual(len(tv.launched), 1)

    async def test_resume_ready_timeout_returns_to_paused_and_stops_own(self):
        tv = FakeTv([TvState.IDLE])
        m, cid, first = await self.paused_cast(tv)
        self.relay.ready_after = NEVER
        m.resume(cid, self.OWNER)
        await settle(m)
        view = m.view(cid, self.OWNER)
        self.assertEqual((view["phase"], view["error"]["code"]), ("paused", "stream_timeout"))
        self.assertEqual(len(self.relay.stop_requests), 2)
        self.assertIsNone(self.relay.stream_id)

    async def test_resume_guards(self):
        tv = FakeTv([TvState.IDLE], delay=0.1)
        m, cid = await self.api_cast(tv)
        with self.assertRaises(CastConflict) as ctx:
            m.resume(cid, self.OWNER)
        self.assertEqual(ctx.exception.code, "not_paused")
        await m.pause(cid, self.OWNER)
        m.resume(cid, self.OWNER)
        with self.assertRaises(CastConflict) as ctx:
            m.resume(cid, self.OWNER)
        self.assertEqual(ctx.exception.code, "cast_in_progress")
        with self.assertRaises(CastConflict) as ctx:
            await m.pause(cid, self.OWNER)
        self.assertEqual(ctx.exception.code, "not_playing")
        await settle(m)

    async def test_resume_while_failure_cleanup_runs_is_in_progress(self):
        tv = FakeTv([TvState.IDLE, TvState.IDLE, TvState.IDLE, TvState.BUSY])
        m, cid, first = await self.paused_cast(tv)
        release = self.hold_stop()
        m.resume(cid, self.OWNER)
        while m.view(cid, self.OWNER)["phase"] != "paused":
            await asyncio.sleep(0.005)
        with self.assertRaises(CastConflict) as ctx:
            m.resume(cid, self.OWNER)
        self.assertEqual(ctx.exception.code, "cast_in_progress")
        with self.assertRaises(CastBusy):
            m.start("den", URL)
        release.set()
        await settle(m)
        m.resume(cid, self.OWNER)  # now allowed
        await settle(m)

    async def test_stop_during_resume_starting_stream(self):
        tv = FakeTv([TvState.IDLE])
        m, cid, first = await self.paused_cast(tv)
        self.relay.start_delay = 0.2
        m.resume(cid, self.OWNER)
        await self.wait_phase(m, "starting_stream")
        view = await m.stop_cast(cid, self.OWNER)
        self.assertEqual(view["phase"], "cancelled")
        self.assertEqual(len(self.relay.stop_requests), 2)  # first, then the new stream exactly once
        self.assertIsNone(self.relay.stream_id)
        self.assertIsNone(m._state["source"])
        self.assertEqual(len(tv.launched), 1)

    async def test_stop_during_resume_waiting_for_stream(self):
        tv = FakeTv([TvState.IDLE])
        m, cid, first = await self.paused_cast(tv)
        self.relay.ready_after = NEVER
        m.resume(cid, self.OWNER)
        await self.wait_phase(m, "waiting_for_stream")
        own = m.stream_id
        view = await m.stop_cast(cid, self.OWNER)
        self.assertEqual(view["phase"], "cancelled")
        self.assertEqual(self.relay.stop_requests, [first, own])
        self.assertIsNone(self.relay.stream_id)
        self.assertIsNone(m._state["source"])
        with self.assertRaises(CastConflict):
            m.resume(cid, self.OWNER)

    async def test_stop_paused_makes_no_relay_call(self):
        m, cid, first = await self.paused_cast(FakeTv([TvState.IDLE]))
        view = await m.stop_cast(cid, self.OWNER)
        self.assertEqual(view["phase"], "cancelled")
        self.assertEqual(self.relay.stop_requests, [first])
        self.assertIsNone(m._state["source"])
        with self.assertRaises(CastConflict) as ctx:
            m.resume(cid, self.OWNER)
        self.assertEqual(ctx.exception.code, "not_paused")

    async def test_stop_playing_is_scoped_and_idempotent(self):
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]))
        own = m.stream_id
        self.assertEqual((await m.stop_cast(cid, self.OWNER))["phase"], "cancelled")
        self.assertEqual((await m.stop_cast(cid, self.OWNER))["phase"], "cancelled")
        self.assertEqual(self.relay.stop_requests, [own])
        self.assertIsNone(m._state["source"])

    async def test_stop_reports_a_screen_left_open_on_the_tv(self):
        m, cid = await self.api_cast(EndsWith(True, [TvState.IDLE]))
        await m.stop_cast(cid, self.OWNER)
        await asyncio.gather(*list(m._background))
        self.assertEqual(m.snapshot()["leftOpen"], "Living Room")
        self.assertNotIn("leftOpen", CastManager._view(m._state))

    async def test_a_plain_end_answer_reports_nothing_left_open(self):
        m, cid = await self.api_cast(EndsWith(False, [TvState.IDLE]))
        await m.stop_cast(cid, self.OWNER)
        await asyncio.gather(*list(m._background))
        self.assertIsNone(m.snapshot()["leftOpen"])

    async def test_a_second_end_that_reports_nothing_keeps_the_name(self):
        m, cid = await self.api_cast(EndsWith(True, [TvState.IDLE]))
        st = m._state
        await m.stop_cast(cid, self.OWNER)
        await asyncio.gather(*list(m._background))
        self.assertEqual(st["leftOpen"], "Living Room")
        m._tv.answer = None  # the next poll ends the same cast again, with no session left
        await m._end_quietly(m._tvs["living-room"], st)
        self.assertEqual(st["leftOpen"], "Living Room")

    async def test_a_pause_never_writes_the_screen_and_a_later_stop_keeps_it_clear(self):
        m, cid = await self.api_cast(EndsWith(True, [TvState.IDLE]))
        await m.pause(cid, self.OWNER)
        await asyncio.gather(*list(m._background))
        self.assertIsNone(m.snapshot()["leftOpen"])  # the answer would be stale by the time the cast is stopped
        await m.stop_cast(cid, self.OWNER)
        await asyncio.gather(*list(m._background))
        self.assertIsNone(m.snapshot()["leftOpen"])

    async def test_a_new_cast_clears_it_and_a_late_end_of_the_old_cast_does_not_write_into_it(self):
        m, cid = await self.api_cast(EndsWith(True, [TvState.IDLE], delay=0.3))
        await m.stop_cast(cid, self.OWNER)
        self.assertIsNone(m.snapshot()["leftOpen"])  # the end is still running
        m.start("living-room", URL, owner=self.OWNER)
        snap = await settle(m)
        self.assertEqual(snap["phase"], "playing")
        await asyncio.gather(*list(m._background))
        self.assertIsNone(m.snapshot()["leftOpen"])

    async def test_stop_playing_after_replacement_is_ended(self):
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]))
        self.relay.stream_id = "s-replacement"
        self.assertEqual((await m.stop_cast(cid, self.OWNER))["phase"], "ended")
        self.assertEqual(self.relay.stream_id, "s-replacement")
        self.assertIsNone(m._state["source"])

    async def test_stop_playing_with_relay_down_keeps_state(self):
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]))
        m._relay = RelayClient(unused_origin(), TOKEN, self.http, timeout=2.0)
        with self.assertRaises(RelayError):
            await m.stop_cast(cid, self.OWNER)
        self.assertEqual(m.view(cid, self.OWNER)["phase"], "playing")
        self.assertIsNotNone(m._state["source"])

    async def test_stop_active_cast_stops_its_stream(self):
        self.relay.ready_after = NEVER
        m = self.manager(FakeTv([TvState.IDLE]), ready_timeout=5.0)
        m.start("living-room", URL, owner=self.OWNER)
        await self.wait_phase(m, "waiting_for_stream")
        own = m.stream_id
        self.assertEqual((await m.stop_cast(m.cast_id, self.OWNER))["phase"], "cancelled")
        self.assertEqual(self.relay.stop_requests, [own])

    async def test_expiry_ends_paused_cast_and_blocks_resume(self):
        now = [0.0]
        m, cid, first = await self.paused_cast(FakeTv([TvState.IDLE]), clock=lambda: now[0], cast_lifetime=100)
        self.assertEqual(m.view(cid, self.OWNER)["phase"], "paused")
        now[0] = 101.0
        self.assertEqual(m.view(cid, self.OWNER)["phase"], "ended")
        self.assertIsNone(m._state["source"])
        with self.assertRaises(CastConflict) as ctx:
            m.resume(cid, self.OWNER)
        self.assertEqual(ctx.exception.code, "cast_expired")
        self.assertEqual(self.relay.received_urls, [URL])

    async def test_resume_on_expired_paused_cast_is_cast_expired(self):
        now = [0.0]
        m, cid, _ = await self.paused_cast(FakeTv([TvState.IDLE]), clock=lambda: now[0], cast_lifetime=100)
        now[0] = 100.0
        with self.assertRaises(CastConflict) as ctx:
            m.resume(cid, self.OWNER)
        self.assertEqual(ctx.exception.code, "cast_expired")

    async def test_pause_after_lifetime_makes_no_relay_call(self):
        now = [0.0]
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]), clock=lambda: now[0], cast_lifetime=100)
        now[0] = 150.0
        with self.assertRaises(CastConflict) as ctx:
            await m.pause(cid, self.OWNER)
        self.assertEqual(ctx.exception.code, "cast_expired")
        self.assertEqual(self.relay.stop_requests, [])
        self.assertIsNone(m._state["source"])
        self.assertEqual(m.view(cid, self.OWNER)["phase"], "playing")

    async def test_expiry_timer_clears_source_without_a_request(self):
        m, cid, _ = await self.paused_cast(FakeTv([TvState.IDLE]), cast_lifetime=0.3)
        self.assertIsNotNone(m._state["source"])
        await asyncio.sleep(0.5)
        self.assertIsNone(m._state["source"])
        self.assertEqual(m._state["phase"], "ended")

    async def test_resume_past_lifetime_starts_nothing(self):
        now = [0.0]
        tv = FakeTv([TvState.IDLE])
        m, cid, _ = await self.paused_cast(tv, clock=lambda: now[0], cast_lifetime=100)
        m.resume(cid, self.OWNER)
        now[0] = 150.0  # the lifetime ends before the new stream is requested
        await settle(m)
        self.assertEqual(m._state["phase"], "ended")
        self.assertEqual(m._state["error"]["code"], "cast_expired")
        self.assertIsNone(m._state["source"])
        self.assertEqual(self.relay.received_urls, [URL])  # no fresh extraction
        self.assertEqual(len(tv.launched), 1)

    async def test_resume_expiring_while_waiting_stops_own_stream_and_never_launches(self):
        now = [0.0]
        tv = FakeTv([TvState.IDLE])
        m, cid, first = await self.paused_cast(tv, clock=lambda: now[0], cast_lifetime=100, ready_timeout=NEVER)
        self.relay.ready_after = NEVER
        m.resume(cid, self.OWNER)
        await self.wait_phase(m, "waiting_for_stream")
        new = m.stream_id
        now[0] = 150.0
        await settle(m)
        self.assertEqual(m._state["phase"], "ended")
        self.assertEqual(m._state["error"]["code"], "cast_expired")
        self.assertEqual(self.relay.stop_requests, [first, new])  # own new stream, scoped, once
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(len(tv.launched), 1)

    async def test_resume_expiring_before_the_early_launch_never_launches(self):
        now = [0.0]
        tv = FakeTv([TvState.IDLE])
        m, cid, first = await self.paused_cast(tv, clock=lambda: now[0], cast_lifetime=100, ready_timeout=NEVER)
        self.relay.early, self.relay.ready_after = True, NEVER
        check = tv.check

        async def check_then_expire(target):
            now[0] = 150.0
            return await check(target)

        tv.check = check_then_expire
        m.resume(cid, self.OWNER)
        await settle(m)
        self.assertEqual(m._state["error"]["code"], "cast_expired")
        self.assertEqual(len(tv.launched), 1)
        self.assertEqual(len(self.relay.stop_requests), 2)

    async def test_resume_expiring_once_ready_never_launches(self):
        now = [0.0]
        tv = FakeTv([TvState.IDLE])
        m, cid, first = await self.paused_cast(tv, clock=lambda: now[0], cast_lifetime=100)
        real_current = self.client.current

        async def current_then_expire():
            body = await real_current()
            if body.get("state") == "ready":
                now[0] = 150.0  # the lifetime ends between the ready reading and the launch
            return body

        self.client.current = current_then_expire
        m.resume(cid, self.OWNER)
        await settle(m)
        self.assertEqual(m._state["error"]["code"], "cast_expired")
        self.assertEqual(len(tv.launched), 1)
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(len(self.relay.stop_requests), 2)

    async def test_expiry_during_launch_keeps_playback(self):
        now = [0.0]

        class ExpiringTv(FakeTv):
            async def launch_if_idle(self, tv, url):
                result = await super().launch_if_idle(tv, url)
                if len(self.launched) == 2:
                    now[0] = 150.0  # the TV has already opened the stream
                return result

        tv = ExpiringTv([TvState.IDLE])
        m, cid, first = await self.paused_cast(tv, clock=lambda: now[0], cast_lifetime=100)
        m.resume(cid, self.OWNER)
        await settle(m)
        self.assertEqual(m._state["phase"], "playing")
        self.assertIsNotNone(self.relay.stream_id)
        self.assertEqual(self.relay.stop_requests, [first])
        self.assertEqual(len(tv.launched), 2)
        self.assertIsNone(m.view(cid, self.OWNER)["error"])
        self.assertIsNone(m._state["source"])  # dropped at the lifetime, playback untouched
        with self.assertRaises(CastConflict) as ctx:
            await m.pause(cid, self.OWNER)
        self.assertEqual(ctx.exception.code, "cast_expired")

    async def test_timer_ends_a_slow_resume_at_the_lifetime(self):
        tv = FakeTv([TvState.IDLE])
        m, cid, first = await self.paused_cast(tv, cast_lifetime=0.4, ready_timeout=NEVER)
        self.relay.ready_after = NEVER
        m.resume(cid, self.OWNER)
        await self.wait_phase(m, "waiting_for_stream")
        self.assertIsNotNone(m._state["source"])
        await settle(m, timeout=3.0)
        self.assertEqual(m._state["phase"], "ended")
        self.assertEqual(m._state["error"]["code"], "cast_expired")
        self.assertIsNone(m._state["source"])
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(len(tv.launched), 1)

    async def test_new_cast_supersedes_paused_cast(self):
        m, cid, _ = await self.paused_cast(FakeTv([TvState.IDLE]))
        old = m._state
        self.assertIsNotNone(old["source"])
        timer = m._timer
        self.assertIsNotNone(timer)
        m.start("den", URL)
        await settle(m)
        self.assertIsNone(old["source"])
        self.assertTrue(timer.cancelled())
        with self.assertRaises(CastNotFound):
            m.view(cid, self.OWNER)
        with self.assertRaises(CastNotFound):
            m.resume(cid, self.OWNER)

    async def test_start_refused_while_pause_holds_the_lock(self):
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]))
        release = self.hold_stop()
        pausing = asyncio.ensure_future(m.pause(cid, self.OWNER))
        await asyncio.sleep(0.05)
        with self.assertRaises(CastBusy):
            m.start("den", URL)
        with self.assertRaises(CastConflict) as ctx:
            m.resume(cid, self.OWNER)
        self.assertEqual(ctx.exception.code, "cast_in_progress")
        release.set()
        self.assertEqual((await pausing)["phase"], "paused")
        self.assertIsNotNone(m.start("den", URL))

    async def test_concurrent_pauses_send_one_delete(self):
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]))
        own = m.stream_id
        results = await asyncio.gather(m.pause(cid, self.OWNER), m.pause(cid, self.OWNER), return_exceptions=True)
        views = [r for r in results if isinstance(r, dict)]
        errors = [r for r in results if isinstance(r, CastConflict)]
        self.assertEqual(len(views), 1)
        self.assertEqual(len(errors), 1)
        self.assertIn(errors[0].code, ("not_playing", "stream_changed"))
        self.assertEqual(self.relay.stop_requests, [own])

    async def test_pause_and_stop_race_sends_scoped_deletes_only(self):
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]))
        own = m.stream_id
        results = await asyncio.gather(m.pause(cid, self.OWNER), m.stop_cast(cid, self.OWNER))
        self.assertEqual(self.relay.stop_requests, [own])
        self.assertEqual(results[1]["phase"], "cancelled")
        self.assertIsNone(m._state["source"])

    async def test_close_cancels_expiry_timer(self):
        m, cid, _ = await self.paused_cast(FakeTv([TvState.IDLE]))
        self.assertIsNotNone(m._timer)
        await m.close()
        self.assertIsNone(m._timer)

    async def test_api_flow_logs_no_urls_or_ids(self):
        tv = FakeTv([TvState.IDLE])
        with self.assertLogs("beamos_web", level="INFO") as logs:
            m, cid, first = await self.paused_cast(tv)
            m.resume(cid, self.OWNER)
            await settle(m)
            await m.stop_cast(cid, self.OWNER)
        for line in logs.output:
            self.assertNotIn("http", line)
            self.assertNotIn(cid, line)
            self.assertNotIn(first, line)
        self.assert_no_secrets(logs.output, self.relay.playlists[-1])

    # ---- review fixes ----

    async def test_poll_during_pause_delete_keeps_cast_resumable(self):
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]))
        release = self.hold_stop()
        pausing = asyncio.ensure_future(m.pause(cid, self.OWNER))
        await asyncio.sleep(0.05)
        m.mark_ended()  # a status poll that saw the relay go idle mid-DELETE
        release.set()
        view = await pausing
        self.assertEqual(view["phase"], "paused")
        self.assertEqual(m._state["source"], URL)

    async def test_playing_project_cast_is_not_superseded(self):
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]))
        with self.assertRaises(CastBusy):
            m.start("den", URL, owner="other")
        with self.assertRaises(CastBusy):
            m.start("den", URL)  # the page too
        self.assertEqual(m.view(cid, self.OWNER)["phase"], "playing")
        self.assertEqual(m._state["source"], URL)
        m.mark_ended()  # once the stream has ended, a new cast may start
        self.assertIsNotNone(m.start("den", URL))

    async def test_foreign_cast_id_is_not_delayed_by_another_casts_lock(self):
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]))
        release = self.hold_stop()
        pausing = asyncio.ensure_future(m.pause(cid, self.OWNER))
        await asyncio.sleep(0.05)
        for call in (m.stop_cast(cid, "other"), m.pause(cid, "other")):
            with self.assertRaises(CastNotFound):
                await asyncio.wait_for(call, 0.1)
        release.set()
        await pausing

    async def test_api_view_omits_service_error_detail(self):
        tv = FakeTv([TvState.IDLE])
        m, cid, _ = await self.paused_cast(tv)
        self.relay.fail_with = "boom at https://secret.example/source"
        m.resume(cid, self.OWNER)
        await settle(m)
        view = m.view(cid, self.OWNER)
        self.assertEqual(view["phase"], "paused")
        self.assertEqual(view["error"], {"code": "stream_failed", "message": MESSAGES["stream_failed"]})

    async def test_paused_at_cleared_when_resume_plays(self):
        m, cid, _ = await self.paused_cast(FakeTv([TvState.IDLE]))
        self.assertIsNotNone(m.view(cid, self.OWNER)["pausedAt"])
        m.resume(cid, self.OWNER)
        await settle(m)
        view = m.view(cid, self.OWNER)
        self.assertEqual(view["phase"], "playing")
        self.assertIsNone(view["pausedAt"])

    async def test_page_cancel_during_resume_start_that_fails_is_cancelled(self):
        m, cid, _ = await self.paused_cast(FakeTv([TvState.IDLE]))
        self.relay.start_status = 409  # the start reply arrives after the cancel request: relay_busy
        real_start = self.client.start

        async def slow_start(url):
            await asyncio.sleep(0.1)
            return await real_start(url)

        self.client.start = slow_start
        m.resume(cid, self.OWNER)
        await self.wait_phase(m, "starting_stream")
        await m.cancel()
        await settle(m)
        self.assertEqual(m.view(cid, self.OWNER)["phase"], "cancelled")
        self.assertIsNone(m._state["source"])
        with self.assertRaises(CastConflict):
            m.resume(cid, self.OWNER)

    async def test_chromecast_tv_is_in_snapshot_and_gets_plain_playlist(self):
        cc = TvConfig("cc", "Bedroom", "192.0.2.40", "", "", kind="chromecast")
        tv = FakeTv([TvState.IDLE])
        m = self.manager(tv, tvs=(*TVS, cc))
        m.start("cc", URL)
        self.assertEqual(m.snapshot()["tv"], {"id": "cc", "name": "Bedroom", "kind": "chromecast"})
        snap = await settle(m)
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(tv.launched, [("cc", self.relay.playlists[-1])])

    async def test_before_launch_runs_once_before_the_launch(self):
        tv = FakeTv([TvState.IDLE])
        seen = []

        async def before():
            seen.append(len(tv.launched))

        snap = await self.cast(self.manager(tv, before_launch=before))
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(seen, [0])

    async def test_clients_refusal_stops_own_stream_and_launches_nothing(self):
        async def refuse():
            raise RuntimeError("relay refused")

        tv = FakeTv([TvState.IDLE])
        snap = await self.cast(self.manager(tv, before_launch=refuse))
        self.assert_failed(snap, "clients_not_applied",
                           "Couldn't apply the allowed devices list on the Beamos service, "
                           "so nothing was sent to Living Room.")
        self.assertEqual(self.relay.stop_requests, [snap["streamId"]])
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(tv.launched, [])

    async def test_clients_refusal_on_resume_returns_to_paused(self):
        refuse = [False]

        async def before():
            if refuse[0]:
                raise RuntimeError("relay refused")

        tv = FakeTv([TvState.IDLE])
        m, cid, first = await self.paused_cast(tv, before_launch=before)
        refuse[0] = True
        m.resume(cid, self.OWNER)
        snap = await settle(m)
        self.assertEqual(snap["phase"], "paused")
        self.assertEqual(m.view(cid, self.OWNER)["error"], {
            "code": "clients_not_applied",
            "message": "Couldn't apply the allowed devices list on the Beamos service, "
                       "so nothing was sent to Living Room."})
        self.assertEqual(len(tv.launched), 1)
        self.assertEqual(self.relay.stop_requests[0], first)
        self.assertEqual(len(self.relay.stop_requests), 2)  # the resume's own stream is released too
        self.assertIsNone(self.relay.stream_id)

    async def test_pause_ends_playback_on_the_tv(self):
        tv = FakeTv([TvState.IDLE])
        m, cid = await self.api_cast(tv)
        await m.pause(cid, self.OWNER)
        await m.close()
        self.assertEqual(tv.ended, ["living-room"])

    async def test_stop_playing_ends_playback_on_the_tv(self):
        tv = FakeTv([TvState.IDLE])
        m, cid = await self.api_cast(tv)
        await m.stop_cast(cid, self.OWNER)
        await m.close()
        self.assertEqual(tv.ended, ["living-room"])

    async def test_stream_ending_on_its_own_ends_playback_on_the_tv(self):
        tv = FakeTv([TvState.IDLE])
        m = await self.playing(tv)
        m.mark_ended()
        await m.close()
        self.assertEqual(tv.ended, ["living-room"])

    async def test_stop_paused_does_not_end_again(self):
        tv = FakeTv([TvState.IDLE])
        m, cid, _ = await self.paused_cast(tv)
        await m.stop_cast(cid, self.OWNER)
        await m.close()
        self.assertEqual(tv.ended, ["living-room"])  # once, at the pause

    async def test_release_tv_ends_only_the_current_stream(self):
        tv = FakeTv([TvState.IDLE])
        m = await self.playing(tv)
        m.release_tv("s-other")
        await m.close()
        self.assertEqual(tv.ended, [])
        m.release_tv(m.stream_id)
        await m.close()
        self.assertEqual(tv.ended, ["living-room"])
        m.release_tv(m.stream_id)  # a second end of the same stream: nothing more is sent
        await m.close()
        self.assertEqual(tv.ended, ["living-room"])

    async def test_each_pause_of_a_cast_ends_playback_on_the_tv(self):
        tv = FakeTv([TvState.IDLE])
        m, cid = await self.api_cast(tv)
        for ends in (1, 2):
            await m.pause(cid, self.OWNER)
            await self._until(lambda: len(tv.ended) == ends)
            m.resume(cid, self.OWNER)
            self.assertEqual((await settle(m))["phase"], "playing")

    async def test_a_failed_end_can_be_tried_again(self):
        tv = FakeTv([TvState.IDLE])
        m = await self.playing(tv)
        tv.unreachable = True
        m.release_tv(m.stream_id)
        await m.close()
        tv.unreachable = False
        m.release_tv(m.stream_id)
        await m.close()
        self.assertEqual(tv.ended, ["living-room"])

    async def test_end_failure_does_not_break_pause(self):
        tv = FakeTv([TvState.IDLE])
        m, cid = await self.api_cast(tv)
        tv.unreachable = True
        with self.assertLogs("beamos_web", level="WARNING") as logs:
            view = await m.pause(cid, self.OWNER)
            await m.close()
        self.assertEqual(view["phase"], "paused")
        self.assertEqual(tv.ended, [])
        self.assertIn("cast tv=living-room end_failed", "\n".join(logs.output))

    async def test_end_failure_does_not_break_stop(self):
        tv = FakeTv([TvState.IDLE])
        m, cid = await self.api_cast(tv)
        tv.unreachable = True
        with self.assertLogs("beamos_web", level="WARNING"):
            view = await m.stop_cast(cid, self.OWNER)
            await m.close()
        self.assertEqual(view["phase"], "cancelled")
        self.assertEqual(tv.ended, [])

    async def test_move_refused_by_clients_keeps_cast_on_living_room(self):
        refuse = [False]

        async def before():
            if refuse[0]:
                raise RuntimeError("relay refused")

        tv = FakeTv([TvState.IDLE])
        m = await self.playing(tv, before_launch=before)
        refuse[0] = True
        await self.assert_move_failed(m, tv, m.stream_id, "clients_not_applied",
                                      "Couldn't apply the allowed devices list on the Beamos service, "
                                      "so nothing was sent to Office.")

    async def test_move_between_apple_tv_and_chromecast_and_back(self):
        cc = TvConfig("cc", "Bedroom", "192.0.2.40", "", "", kind="chromecast")
        tv = FakeTv([TvState.IDLE])
        m = self.manager(tv, tvs=(*TVS, cc))
        m.start("living-room", URL)
        await settle(m)
        playlist = self.relay.playlists[-1]
        stream = m.stream_id
        self.assertEqual(m.move("cc")["phase"], "moving")
        snap = await settle(m)
        self.assertEqual(snap["tv"], {"id": "cc", "name": "Bedroom", "kind": "chromecast"})
        self.assertEqual(tv.homed, ["living-room"])
        self.assertEqual(m.move("living-room")["phase"], "moving")
        snap = await settle(m)
        self.assertEqual(snap["tv"], {"id": "living-room", "name": "Living Room", "kind": "appletv"})
        self.assertEqual(tv.homed, ["living-room", "cc"])
        self.assertEqual(tv.launched, [("living-room", playlist), ("cc", playlist), ("living-room", playlist)])
        self.assertEqual(snap["streamId"], stream)
        self.assertEqual(self.relay.stop_requests, [])

    # ---- move to another TV ----

    async def playing(self, tv, **overrides):
        m = self.manager(tv, **overrides)
        m.start("living-room", URL)
        snap = await settle(m)
        self.assertEqual(snap["phase"], "playing")
        return m

    async def move_and_settle(self, m, tv_id="office"):
        self.assertEqual(m.move(tv_id)["phase"], "moving")
        return await settle(m)

    async def assert_move_failed(self, m, tv, stream, code, message, target="office"):
        snap = await self.move_and_settle(m, target)
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(snap["tv"], {"id": "living-room", "name": "Living Room", "kind": "appletv"})
        self.assertEqual(snap["moveError"], {"code": code, "message": message})
        self.assertEqual(snap["streamId"], stream)
        self.assertEqual(self.relay.stop_requests, [])
        self.assertEqual(self.relay.stream_id, stream)
        self.assertEqual(tv.homed, [])
        self.assertEqual([tv_id for tv_id, _ in tv.launched], ["living-room"])

    async def test_move_plays_on_target_and_homes_old_tv(self):
        tv = FakeTv([TvState.IDLE])
        m = await self.playing(tv)
        stream = m.stream_id
        first_url = tv.launched[0][1]
        with self.assertLogs("beamos_web", level="INFO") as logs:
            self.assertEqual(m.move("office")["phase"], "moving")
            snap = await settle(m)
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(snap["tv"], {"id": "office", "name": "Office", "kind": "appletv"})
        self.assertIsNone(snap["moveError"])
        self.assertEqual(set(snap), {"phase", "tv", "streamId", "error", "startedAt", "waitedSeconds", "moveError", "finding", "found", "screen", "waitingFor", "leftOpen"})
        self.assertEqual(tv.launched, [("living-room", first_url), ("office", first_url)])
        self.assertEqual(tv.homed, ["living-room"])
        self.assertEqual(self.relay.stop_requests, [])
        self.assertEqual(snap["streamId"], stream)
        self.assertEqual(self.relay.stream_id, stream)
        self.assert_no_secrets(logs.output, self.relay.playlists[-1])

    async def test_move_to_sleeping_tv_wakes_it_once_then_plays(self):
        S = TvState
        tv = FakeTv([S.IDLE, S.IDLE, S.ASLEEP, S.IDLE])  # start: check, launch; move: asleep, then awake
        m = await self.playing(tv)
        snap = await self.move_and_settle(m)
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(snap["tv"]["id"], "office")
        self.assertEqual(tv.wake_calls, 1)
        self.assertEqual(tv.launched[-1][0], "office")
        self.assertEqual(tv.homed, ["living-room"])

    async def test_move_target_busy_keeps_cast_on_living_room(self):
        tv = FakeTv([TvState.IDLE], busy_tvs={"office"})
        m = await self.playing(tv)
        await self.assert_move_failed(m, tv, m.stream_id, "tv_busy",
                                      "Office is playing something, so nothing was sent to it.")

    async def test_move_target_unknown_keeps_cast_on_living_room(self):
        tv = FakeTv([TvState.IDLE, TvState.IDLE, TvState.UNKNOWN])
        m = await self.playing(tv)
        await self.assert_move_failed(m, tv, m.stream_id, "tv_unknown",
                                      "Couldn't tell whether Office is playing, so nothing was sent to it.")

    async def test_move_target_unreachable_keeps_cast_on_living_room(self):
        class OfficeDown(FakeTv):
            async def check(self, tv):
                if tv.id == "office":
                    raise TvUnreachable("unreachable")
                return await super().check(tv)

        tv = OfficeDown([TvState.IDLE])
        m = await self.playing(tv)
        await self.assert_move_failed(m, tv, m.stream_id, "tv_unreachable",
                                      "Can't reach Office. Check that it is on and connected.")

    async def test_move_target_needs_pairing_keeps_cast_on_living_room(self):
        tv = FakeTv([TvState.IDLE], needs_pairing_ids={"office"})
        m = await self.playing(tv)
        await self.assert_move_failed(m, tv, m.stream_id, "tv_needs_pairing",
                                      "Office needs to be paired again before it can play. Open Settings and choose Pair again.")

    async def test_move_launch_wake_refused_keeps_cast_on_living_room(self):
        class DenRefuses(FakeTv):
            async def launch_if_idle(self, tv, url):
                if tv.id == "den":
                    raise TvWakeRefused("Den refused")
                return await super().launch_if_idle(tv, url)

        den = SimpleNamespace(id="den", name="Den", kind="roku", airplay_credentials="ap-den")
        tv = DenRefuses([TvState.IDLE])
        m = await self.playing(tv, tvs=TVS + (den,))
        await self.assert_move_failed(m, tv, m.stream_id, "tv_wake_refused",
                                      "Den didn't wake up. Turn it on with its remote, then try again. To let Beamos "
                                      "turn it on, allow Network access on the Roku in Settings › System › Advanced "
                                      "system settings › Control by mobile apps.", target="den")

    async def test_move_launch_failure_keeps_cast_on_living_room(self):
        class OfficeNoLaunch(FakeTv):
            async def launch_if_idle(self, tv, url):
                if tv.id == "office":
                    raise TvCommandFailed("launch")
                return await super().launch_if_idle(tv, url)

        tv = OfficeNoLaunch([TvState.IDLE])
        m = await self.playing(tv)
        await self.assert_move_failed(m, tv, m.stream_id, "launch_failed", "Couldn't start the video on Office.")

    async def test_move_relay_unreachable_keeps_cast_on_living_room(self):
        tv = FakeTv([TvState.IDLE])
        m = await self.playing(tv)
        m._relay = RelayClient(unused_origin(), TOKEN, self.http, timeout=2.0)
        await self.assert_move_failed(m, tv, m.stream_id, "relay_unreachable", "Can't reach the Beamos service.")

    async def test_move_after_stream_replaced_ends_cast(self):
        tv = FakeTv([TvState.IDLE])
        m = await self.playing(tv)
        self.relay.stream_id = "s-replacement"
        snap = await self.move_and_settle(m)
        self.assertEqual(snap["phase"], "ended")
        self.assertIsNone(snap["moveError"])
        self.assertEqual(snap["tv"], {"id": "living-room", "name": "Living Room", "kind": "appletv"})
        self.assertEqual([tv_id for tv_id, _ in tv.launched], ["living-room"])
        self.assertEqual(tv.homed, [])
        self.assertEqual(self.relay.stop_requests, [])
        self.assertEqual(self.relay.stream_id, "s-replacement")

    async def test_home_failure_still_leaves_cast_on_target(self):
        tv = FakeTv([TvState.IDLE], home_raises=True)
        m = await self.playing(tv)
        with self.assertLogs("beamos_web", level="INFO") as logs:
            snap = await self.move_and_settle(m)
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(snap["tv"]["id"], "office")
        self.assertIsNone(snap["moveError"])
        self.assertEqual(tv.homed, [])
        self.assertIn("cast tv=living-room home_failed", "\n".join(logs.output))

    async def test_move_conflicts_and_unknown_tv(self):
        m = self.manager(FakeTv([TvState.IDLE]))
        with self.assertRaises(CastConflict) as ctx:
            m.move("office")
        self.assertEqual(ctx.exception.code, "not_playing")
        m.start("living-room", URL)
        await settle(m)
        with self.assertRaises(CastConflict) as ctx:
            m.move("living-room")
        self.assertEqual(ctx.exception.code, "same_tv")
        with self.assertRaises(KeyError):
            m.move("nope")
        self.assertEqual(m.snapshot()["phase"], "playing")
        self.assertEqual(self.relay.stop_requests, [])

    async def test_move_refused_after_failed_cast(self):
        self.relay.start_status = 409
        m = self.manager(FakeTv([TvState.IDLE]))
        await self.cast(m)
        self.assertEqual(m.snapshot()["phase"], "failed")
        with self.assertRaises(CastConflict) as ctx:
            m.move("office")
        self.assertEqual(ctx.exception.code, "not_playing")

    async def test_move_refused_for_project_cast(self):
        m, cid = await self.api_cast(FakeTv([TvState.IDLE]))
        with self.assertRaises(CastConflict) as ctx:
            m.move("office")
        self.assertEqual(ctx.exception.code, "not_playing")
        self.assertEqual(m.view(cid, self.OWNER)["phase"], "playing")

    async def test_cancel_during_move_ends_cancelled(self):
        tv = FakeTv([TvState.IDLE])
        m = await self.playing(tv)
        tv.delay = 0.3
        self.assertEqual(m.move("office")["phase"], "moving")
        self.assertTrue(await m.cancel())
        self.assertEqual(m.snapshot()["phase"], "cancelled")
        self.assertEqual(tv.homed, [])
        self.assertFalse(m.tv_in_use("office"))
        self.assertEqual(self.relay.stop_requests, [])

    async def test_tv_in_use_tracks_playing_and_move_target(self):
        tv = FakeTv([TvState.IDLE])
        m = await self.playing(tv)
        self.assertTrue(m.tv_in_use("living-room"))
        self.assertFalse(m.tv_in_use("office"))
        self.assertFalse(m.tv_in_use("den"))
        tv.delay = 0.3
        m.move("office")
        self.assertTrue(m.tv_in_use("living-room"))
        self.assertTrue(m.tv_in_use("office"))
        self.assertFalse(m.tv_in_use("den"))
        await settle(m)
        self.assertFalse(m.tv_in_use("living-room"))
        self.assertTrue(m.tv_in_use("office"))
        self.assertFalse(m.tv_in_use("den"))

    async def test_replace_tvs_swaps_the_startable_tvs(self):
        m = self.manager(FakeTv([TvState.IDLE]))
        self.assertEqual(m.tvs, TVS)
        kitchen = SimpleNamespace(id="kitchen", name="Kitchen", kind="appletv", airplay_credentials="ap-k")
        m.replace_tvs([kitchen])
        self.assertEqual(m.tvs, (kitchen,))
        with self.assertRaises(KeyError):
            m.start("living-room", URL)
        snap = await self.cast(m, "kitchen")
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(snap["tv"], {"id": "kitchen", "name": "Kitchen", "kind": "appletv"})

    # Apple TV needs pairing, session drops, restart restore, persistence.

    def recovering(self, tv, saved=None, tvs=TVS, **overrides):
        options = {"monitor_interval": 0.01, "stall_after": 0.05, "recover_first": 0.01,
                   "recover_max_delay": 0.02, "recover_timeout": 0.4, "settle_after": 0.0}
        options.update(overrides)
        if saved is not None:
            options["persist"] = saved.append
        return self.manager(tv, tvs=tvs, **options)

    async def test_cast_to_apple_tv_without_airplay_credentials_needs_pairing(self):
        tvs = (SimpleNamespace(id="living-room", name="Living Room", kind="appletv", airplay_credentials=None),)
        tv = FakeTv([TvState.IDLE])
        snap = await self.cast(self.manager(tv, tvs=tvs))
        self.assert_failed(snap, "tv_needs_pairing",
                           "Living Room needs to be paired again before it can play. Open Settings and choose Pair again.")
        self.assertEqual(self.relay.received_urls, [])
        self.assertEqual(tv.check_calls, 0)
        self.assertEqual(tv.launched, [])

    async def test_move_to_apple_tv_without_airplay_credentials_keeps_cast(self):
        kitchen = SimpleNamespace(id="kitchen", name="Kitchen", kind="appletv", airplay_credentials=None)
        tv = FakeTv([TvState.IDLE])
        m = await self.playing(tv, tvs=TVS + (kitchen,))
        stream = m.stream_id
        snap = await self.move_and_settle(m, "kitchen")
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(snap["tv"]["id"], "living-room")
        self.assertEqual(snap["moveError"], {"code": "tv_needs_pairing",
                                             "message": "Kitchen needs to be paired again before it can play. "
                                                        "Open Settings and choose Pair again."})
        self.assertEqual(snap["streamId"], stream)
        self.assertEqual(tv.homed, [])
        self.assertEqual(self.relay.stop_requests, [])

    # ---- playback health: one policy for every TV kind ----
    # Each case runs for an Apple TV and a Chromecast (the same policy, different signals). A subtest gets its own relay.

    KIND_TVS = {
        "appletv": (SimpleNamespace(id="tv", name="Living Room", kind="appletv", airplay_credentials="ap"),),
        "chromecast": (SimpleNamespace(id="tv", name="Living Room", kind="chromecast"),),
    }

    async def start_relay(self):
        self.relay = SyntheticRelay()
        self.server = TestServer(self.relay.app())
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.api = str(self.server.make_url("/")).rstrip("/")
        self.client = RelayClient(self.api, TOKEN, self.http, timeout=2.0)

    async def playing_cast(self, kind, owner=None, saved=None, **overrides):
        tv = ScriptedTv([TvState.IDLE])
        m = self.recovering(tv, saved, tvs=self.KIND_TVS[kind], **overrides)
        m.start("tv", URL, owner=owner)
        snap = await settle(m)
        self.assertEqual(snap["phase"], "playing")
        return tv, m

    async def test_buffering_stall_heals_on_its_own_without_replay(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind, recover_first=0.2, recover_timeout=5.0)
                tv.playbacks = [Playback("buffering")]
                with self.assertLogs("beamos_web", "INFO") as logs:
                    await self.wait_phase(m, "reconnecting")
                    tv.playbacks = [Playback("playing", 9.0)]
                    await self.wait_phase(m, "playing")
                tv.playbacks = []
                self.assertTrue(any("reason=buffering" in line for line in logs.output))
                self.assertTrue(any("phase=playing healed" in line for line in logs.output))
                self.assertEqual(tv.replays, [])
                self.assertEqual(tv.launch_calls, 1)

    async def test_no_progress_stall_heals_on_its_own(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind, recover_first=0.2, recover_timeout=5.0)
                tv.playbacks = [Playback("playing", 3.0)]  # the player says playing, the position is stuck
                with self.assertLogs("beamos_web", "INFO") as logs:
                    await self.wait_phase(m, "reconnecting")
                    tv.playbacks = [Playback("playing", 7.0)]
                    await self.wait_phase(m, "playing")
                tv.playbacks = []
                self.assertTrue(any("reason=no_progress" in line for line in logs.output))
                self.assertEqual(tv.replays, [])
                self.assertEqual(tv.launch_calls, 1)

    async def test_stalled_player_is_replayed_on_the_open_session(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind, recover_timeout=5.0)
                tv.replay_heals = True
                tv.playbacks = [Playback("buffering")]
                with self.assertLogs("beamos_web", "INFO") as logs:
                    await self.wait_phase(m, "reconnecting")
                    await self.wait_phase(m, "playing")
                tv.playbacks = []
                self.assertEqual(tv.replays, ["tv"])
                self.assertEqual(tv.launch_calls, 1)  # replayed, never relaunched
                self.assertTrue(any("heal step=replay result=sent" in line for line in logs.output))

    async def test_replay_that_does_not_help_reconnects_and_plays_again(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind, recover_timeout=5.0)
                tv.playbacks = [Playback("buffering")]  # stays buffering until a relaunch (ScriptedTv clears it)
                with self.assertLogs("beamos_web", "INFO") as logs:
                    await self.wait_phase(m, "reconnecting")
                    await self.wait_phase(m, "playing")
                self.assertEqual(tv.replays, ["tv"])
                self.assertEqual(tv.launch_calls, 2)
                self.assertTrue(any("heal step=reconnect result=ok" in line for line in logs.output))

    async def test_error_starts_at_replay(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind, recover_timeout=5.0)
                tv.replay_heals = True
                tv.playbacks = [Playback("error")]
                with self.assertLogs("beamos_web", "INFO") as logs:
                    await self.wait_phase(m, "reconnecting")
                    await self.wait_phase(m, "playing")
                tv.playbacks = []
                self.assertTrue(any("reason=error" in line for line in logs.output))
                self.assertEqual(tv.replays, ["tv"])
                self.assertEqual(tv.launch_calls, 1)

    async def test_apple_tv_gone_goes_straight_to_reconnect(self):
        await self.start_relay()
        tv, m = await self.playing_cast("appletv", recover_timeout=5.0)
        tv.playbacks = [Playback("gone")]
        with self.assertLogs("beamos_web", "INFO") as logs:
            await self.wait_phase(m, "reconnecting")
            await self.wait_phase(m, "playing")
        self.assertEqual(tv.replays, [])
        self.assertEqual(tv.launch_calls, 2)
        self.assertTrue(any("heal step=reconnect result=ok" in line for line in logs.output))

    async def test_viewer_pause_is_never_a_stall(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind)
                tv.playbacks = [Playback("paused", 4.0)]
                await asyncio.sleep(0.3)  # several times stall_after
                self.assertEqual(m.snapshot()["phase"], "playing")
                self.assertEqual(tv.replays, [])
                self.assertEqual(tv.launch_calls, 1)
                self.assertEqual(self.relay.stop_requests, [])

    async def test_viewer_stop_or_another_app_ends_the_cast_without_replay(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind)
                stream = m.stream_id
                tv.playbacks = [Playback("stopped")]
                await self.wait_phase(m, "ended")
                await m.close()  # waits for the cast's own scoped stop
                self.assertEqual(self.relay.stop_requests, [stream])
                self.assertIsNone(self.relay.stream_id)
                self.assertEqual(tv.replays, [])
                self.assertEqual(tv.launch_calls, 1)
                self.assertEqual(tv.ended, [])  # what the TV shows now is not ours to close

    async def test_connection_lost_while_the_device_keeps_playing_is_not_a_replay(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind)
                tv.playback_unreachable = True
                with self.assertLogs("beamos_web", "INFO") as logs:
                    await asyncio.sleep(0.3)  # several times stall_after, all of it unreadable
                self.assertEqual(m.snapshot()["phase"], "playing")
                self.assertTrue(any("monitor=unknown" in line for line in logs.output))
                self.assertEqual(tv.replays, [])
                self.assertEqual(tv.launch_calls, 1)
                self.assertEqual(self.relay.stop_requests, [])

    async def test_heal_that_the_tv_never_takes_gives_up_and_stops_own_stream(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind)
                stream = m.stream_id
                tv.unreachable = True  # every replay and launch is refused
                tv.playbacks = [Playback("error")]
                with self.assertLogs("beamos_web", "INFO") as logs:
                    await asyncio.wait_for(self.wait_phase(m, "failed"), 5)
                    snap = await settle(m)
                    await m.close()  # waits for the attempt to end the session on the TV
                self.assert_failed(snap, "tv_lost",
                                   "Lost the connection to Living Room and couldn't get the video back on it.")
                self.assertTrue(any("heal result=gave_up" in line for line in logs.output))
                # the fake refuses every call here, so the end on the TV shows up as a failed attempt
                self.assertTrue(any("cast tv=tv end_failed" in line for line in logs.output))
                self.assertEqual(self.relay.stop_requests, [stream])
                self.assertIsNone(self.relay.stream_id)
                self.assertEqual(tv.launch_calls, 1)

    async def test_stopping_a_reconnecting_cast_ends_the_tv_session(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind, owner="proj", recover_first=5.0)
                stream = m.stream_id
                tv.playbacks = [Playback("buffering")]
                await asyncio.wait_for(self.wait_phase(m, "reconnecting"), 5)
                self.assertEqual((await m.stop_cast(m.cast_id, "proj"))["phase"], "cancelled")
                await m.close()  # waits for the session end on the TV
                self.assertEqual(tv.ended, ["tv"])
                self.assertEqual(self.relay.stop_requests, [stream])
                self.assertEqual(tv.replays, [])

    async def test_shared_deadline_stops_a_tv_that_heals_itself_and_stalls_again(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind, recover_first=0.05, recover_timeout=0.4)
                stream = m.stream_id
                helper = asyncio.get_running_loop().create_task(self.heal_by_itself_then_stall_again(tv, m))
                self.addCleanup(helper.cancel)
                with self.assertLogs("beamos_web", "INFO") as logs:
                    await asyncio.wait_for(self.wait_phase(m, "failed"), 5)
                await settle(m)
                self.assertEqual(m.snapshot()["error"]["code"], "tv_lost")
                self.assertTrue(any("heal result=gave_up" in line for line in logs.output))
                self.assertEqual(self.relay.stop_requests, [stream])
                self.assertEqual(tv.launch_calls, 1)
                helper.cancel()

    async def confirmations(self, logs, n):
        async def wait():
            while sum("recovery confirmed" in line for line in logs.output) < n:
                await asyncio.sleep(0.005)
        await asyncio.wait_for(wait(), 5)

    async def drop_and_recover(self, tv, m, base):
        """The session drops; once the heal runs, the TV plays with its position advancing one per reading."""
        tv.playbacks = [Playback("gone")]
        await asyncio.wait_for(self.wait_phase(m, "reconnecting"), 5)
        tv.playbacks = [Playback("playing", float(p)) for p in range(base, base + 10000)]

    async def test_heals_a_minute_apart_each_get_a_fresh_clock(self):
        # Production: three blips about a minute apart; the third gave up at once on the shared clock.
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                now = [0.0]
                tv, m = await self.playing_cast(kind, clock=lambda: now[0], recover_timeout=120.0, stall_after=20.0)
                with self.assertLogs("beamos_web", "INFO") as logs:
                    for i in range(3):
                        await self.drop_and_recover(tv, m, 100 * (i + 1))
                        await asyncio.wait_for(self.wait_phase(m, "playing"), 5)
                        await self.confirmations(logs, i + 1)
                        now[0] += 60.0
                self.assertEqual(m.snapshot()["phase"], "playing")
                self.assertFalse(any("gave_up" in line for line in logs.output))
                self.assertEqual(self.relay.stop_requests, [])

    async def test_relay_stream_gone_ends_the_cast_even_after_the_limit(self):
        # Production: a heal that starts after the limit gave up as tv_lost without asking the relay.
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                now = [0.0]
                tv, m = await self.playing_cast(kind, clock=lambda: now[0], recover_timeout=120.0)
                tv.playbacks = [Playback("gone")]
                await asyncio.wait_for(self.wait_phase(m, "reconnecting"), 5)
                await asyncio.wait_for(self.wait_phase(m, "playing"), 5)  # reconnected, not yet confirmed
                # The relay stream is stopped, the TV ends its session, and the limit has passed: the next heal
                # starts past the limit and must still ask the relay first.
                self.relay.stream_id = None
                self.relay._state = "idle"
                tv.playbacks = [Playback("gone")]
                now[0] += 1000.0
                await asyncio.wait_for(self.wait_phase(m, "ended"), 5)
                snap = await settle(m)
                self.assertEqual((snap["phase"], snap["error"]), ("ended", None))

    async def test_heal_that_keeps_failing_gives_up_at_the_limit(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                now = [0.0]
                tv, m = await self.playing_cast(kind, clock=lambda: now[0], recover_timeout=120.0)
                stream = m.stream_id
                tv.unreachable = True
                tv.playbacks = [Playback("error")]
                with self.assertLogs("beamos_web", "INFO") as logs:
                    await asyncio.wait_for(self.wait_phase(m, "reconnecting"), 5)
                    await asyncio.sleep(0.1)
                    self.assertEqual(m.snapshot()["phase"], "reconnecting")  # still trying before the limit
                    now[0] += 121.0
                    await asyncio.wait_for(self.wait_phase(m, "failed"), 5)
                    await settle(m)
                self.assertEqual(m.snapshot()["error"]["code"], "tv_lost")
                self.assertTrue(any("gave_up" in line and "failing=121s" in line for line in logs.output))
                self.assertEqual(self.relay.stop_requests, [stream])

    async def test_flap_bound_gives_up_when_heals_keep_coming(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                now = [0.0]
                tv, m = await self.playing_cast(kind, clock=lambda: now[0], recover_timeout=120.0, flap_heals=2)
                stream = m.stream_id
                with self.assertLogs("beamos_web", "INFO") as logs:
                    for i in range(2):  # each recovers and is confirmed
                        await self.drop_and_recover(tv, m, 100 * (i + 1))
                        await asyncio.wait_for(self.wait_phase(m, "playing"), 5)
                        await self.confirmations(logs, i + 1)
                        now[0] += 10.0
                    tv.playbacks = [Playback("gone")]  # the third heal inside the window
                    await asyncio.wait_for(self.wait_phase(m, "failed"), 5)
                    await settle(m)
                self.assertEqual(m.snapshot()["error"]["code"], "tv_lost")
                self.assertTrue(any("gave_up" in line and "heals=3" in line for line in logs.output))
                self.assertEqual(self.relay.stop_requests, [stream])

    async def frozen_relay_stall(self, now):
        """The real freeze: the TV reads buffering, the stall starts a heal, and the relay stops answering."""
        await self.start_relay()
        tv, m = await self.playing_cast("appletv", clock=lambda: now[0], stall_after=20.0, recover_timeout=120.0,
                                        settle_after=30.0)
        tv.playbacks = [Playback("buffering")]
        self.relay.fail_polls = 10**6
        # The monitor starts its stall clock before its first reading, so only then may a test move the fake clock.
        seen = tv.readings
        async with asyncio.timeout(5):
            while tv.readings == seen:
                await asyncio.sleep(0.005)
        return tv, m

    async def test_receiver_buffering_is_a_stall_at_stall_after(self):
        now = [0.0]
        with self.assertLogs("beamos_web", "INFO") as logs:
            tv, m = await self.frozen_relay_stall(now)
            await asyncio.sleep(0.1)
            now[0] = 19.0
            await asyncio.sleep(0.1)
            self.assertEqual(m.snapshot()["phase"], "playing")  # not yet
            now[0] = 21.0
            await asyncio.wait_for(self.wait_phase(m, "reconnecting"), 5)
        self.assertTrue(any("reading=buffering" in line for line in logs.output))
        self.assertTrue(any("stall reason=buffering" in line for line in logs.output))

    async def test_tv_that_recovers_by_itself_after_the_relay_returns_is_healed_without_replay(self):
        now = [0.0]
        tv, m = await self.frozen_relay_stall(now)
        now[0] = 21.0
        await asyncio.wait_for(self.wait_phase(m, "reconnecting"), 5)
        await asyncio.sleep(0.2)  # rounds while the relay doesn't answer: nothing is sent to the TV
        self.relay.fail_polls = 0  # the relay is back and ready
        await asyncio.sleep(0.2)
        now[0] = 21.0 + 18.0  # inside the 30 s grace: still waiting, no replay
        await asyncio.sleep(0.1)
        self.assertEqual((tv.replays, tv.launch_calls, m.snapshot()["phase"]), ([], 1, "reconnecting"))
        with self.assertLogs("beamos_web", "INFO") as logs:
            tv.playbacks = [Playback("playing", 500.0)]  # the receiver reports playbackState:playing again
            await asyncio.wait_for(self.wait_phase(m, "playing"), 5)
        self.assertTrue(any("phase=playing healed" in line for line in logs.output))
        self.assertEqual((tv.replays, tv.launch_calls, tv.ended), ([], 1, []))

    async def test_tv_that_stays_loading_goes_wait_then_replay_then_reconnect(self):
        now = [0.0]
        tv, m = await self.frozen_relay_stall(now)
        with self.assertLogs("beamos_web", "INFO") as logs:
            now[0] = 21.0
            await asyncio.wait_for(self.wait_phase(m, "reconnecting"), 5)
            self.relay.fail_polls = 0
            await asyncio.sleep(0.2)
            self.assertEqual(tv.replays, [])
            now[0] = 21.0 + 31.0  # the relay has been ready past the grace and the TV still loads
            await asyncio.wait_for(self.wait_phase(m, "playing"), 5)
        steps = [line.split("heal step=")[1].split()[0] for line in logs.output if "heal step=" in line]
        self.assertEqual(steps[0], "wait")
        self.assertEqual([s for s in dict.fromkeys(steps)], ["wait", "replay", "reconnect"])
        self.assertEqual((tv.replays, tv.launch_calls), (["tv"], 2))

    async def heal_by_itself_then_stall_again(self, tv, m):
        """Stalls the TV whenever the cast plays; the TV is playing again when the heal reads it."""
        n = 0
        while True:
            phase = m.snapshot()["phase"]
            if phase == "playing" and tv.playbacks != [Playback("buffering")]:
                tv.playbacks = [Playback("buffering")]
            elif phase == "reconnecting" and tv.playbacks == [Playback("buffering")]:
                n += 1
                tv.playbacks = [Playback("playing", 100.0 + n)]
            await asyncio.sleep(0.005)

    async def test_relay_failure_during_a_heal_fails_with_the_stream_error(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind)
                stream = m.stream_id
                self.relay.fail_with = "startup_timeout"
                tv.playbacks = [Playback("error")]
                await asyncio.wait_for(self.wait_phase(m, "failed"), 5)
                snap = await settle(m)
                self.assert_failed(snap, "stream_failed",
                                   "The stream failed to start. It didn't start in time.")
                await m.close()  # waits for the session end on the TV
                self.assertEqual(tv.ended, ["tv"])
                self.assertEqual(self.relay.stop_requests, [stream])
                self.assertEqual(tv.launch_calls, 1)

    async def test_relay_stream_changed_during_a_heal_ends_without_replay(self):
        def replaced(relay):
            relay.stream_id = "s-other"

        def idle(relay):
            relay.stream_id = None
            relay._state = "idle"

        for kind in self.KIND_TVS:
            for label, change in (("replaced", replaced), ("idle", idle)):
                with self.subTest(kind=kind, change=label):
                    await self.start_relay()
                    tv, m = await self.playing_cast(kind)
                    change(self.relay)
                    tv.playbacks = [Playback("error")]
                    await asyncio.wait_for(self.wait_phase(m, "ended"), 5)
                    snap = await settle(m)
                    self.assertEqual(snap["phase"], "ended")
                    self.assertEqual(tv.replays, [])
                    self.assertEqual(tv.launch_calls, 1)
                    self.assertEqual(self.relay.stop_requests, [])

    async def test_heal_logs_never_show_the_playlist(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind, recover_timeout=5.0)
                playlist = self.relay.playlists[-1]
                tv.replay_heals = True
                tv.playbacks = [Playback("error")]
                with self.assertLogs("beamos_web", "INFO") as logs:
                    await self.wait_phase(m, "reconnecting")
                    await self.wait_phase(m, "playing")
                self.assert_no_secrets(logs.output, playlist)

    # Backoff and the recovering state.

    async def test_reconnect_retries_with_backoff_until_tv_takes_the_launch(self):
        tv = FakeTv([TvState.IDLE], drop_after=0.2, recover_fails=2)
        m = self.recovering(tv, tvs=self.KIND_TVS["appletv"], recover_first=0.01, recover_max_delay=0.02,
                            recover_timeout=5.0)
        m.start("tv", URL)
        await settle(m)
        await self.wait_phase(m, "reconnecting")
        snap = await settle(m)
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(tv.launch_calls, 4)  # the first launch, two refused, then the one that takes it
        self.assertEqual(len(tv.launched), 2)

    async def test_reconnecting_view_says_launching(self):
        tv, m = await self.playing_cast("appletv", owner="alice", recover_timeout=5.0)
        cast_id = m.cast_id
        tv.playbacks = [Playback("gone")]
        await self.wait_phase(m, "reconnecting")
        self.assertEqual(m.view(cast_id, "alice")["phase"], "launching")
        snap = await settle(m)
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(m.view(cast_id, "alice")["phase"], "playing")

    # Stop, cancel and close while healing.

    async def test_stop_during_reconnecting_ends_cancelled_without_more_launches(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind, owner="alice", recover_timeout=5.0)
                cast_id, stream = m.cast_id, m.stream_id
                tv.unreachable = True
                tv.playbacks = [Playback("error")]
                await self.wait_phase(m, "reconnecting")
                view = await m.stop_cast(cast_id, "alice")
                self.assertEqual(view["phase"], "cancelled")
                self.assertTrue(m._task.done())
                self.assertEqual(self.relay.stop_requests, [stream])
                tv.unreachable = False
                calls = tv.launch_calls
                await asyncio.sleep(0.3)
                self.assertEqual(tv.launch_calls, calls)
                self.assertEqual(tv.launch_calls, 1)

    async def test_cancel_during_reconnecting_is_cancelled(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                tv, m = await self.playing_cast(kind, recover_timeout=5.0)
                tv.unreachable = True
                tv.playbacks = [Playback("error")]
                await self.wait_phase(m, "reconnecting")
                self.assertTrue(await m.cancel())
                self.assertEqual(m.snapshot()["phase"], "cancelled")

    async def test_close_during_reconnecting_keeps_state_and_restart_file(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                saved = []
                tv, m = await self.playing_cast(kind, saved=saved, recover_timeout=5.0)
                stream = m.stream_id
                tv.unreachable = True
                tv.playbacks = [Playback("error")]
                await self.wait_phase(m, "reconnecting")
                writes = len(saved)
                await m.close()
                self.assertEqual(m.snapshot()["phase"], "reconnecting")
                self.assertEqual(m.snapshot()["streamId"], stream)
                self.assertEqual(len(saved), writes)
                self.assertEqual(saved[-1], ("tv", stream))
                self.assertEqual(self.relay.stop_requests, [])
                self.assertEqual(self.relay.stream_id, stream)

    # Persistence and restore after a restart.

    async def test_persist_tracks_playing_and_clears_on_end(self):
        for kind in self.KIND_TVS:
            with self.subTest(kind):
                await self.start_relay()
                saved = []
                m = self.recovering(ScriptedTv([TvState.IDLE]), saved, tvs=self.KIND_TVS[kind])
                m.start("tv", URL)
                snap = await settle(m)
                self.assertEqual(saved[-1], ("tv", snap["streamId"]))
                m.mark_ended()
                self.assertIsNone(saved[-1])

    async def test_persist_clears_on_stop_and_on_failure(self):
        saved = []
        m = self.manager(FakeTv([TvState.IDLE]), persist=saved.append)
        m.start("living-room", URL, owner="alice")
        await settle(m)
        self.assertEqual(saved[-1], ("living-room", m.stream_id))
        await m.stop_cast(m.cast_id, "alice")
        self.assertIsNone(saved[-1])
        self.relay.start_status = 409
        failed = self.manager(FakeTv([TvState.IDLE]), persist=saved.append)
        await self.cast(failed)
        self.assertIsNone(saved[-1])

    async def test_persist_records_a_chromecast_cast_too(self):
        saved = []
        cc = SimpleNamespace(id="cc", name="Bedroom", kind="chromecast")
        m = self.manager(FakeTv([TvState.IDLE]), tvs=(cc,), persist=saved.append)
        snap = await self.cast(m, "cc")
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(saved[-1], ("cc", snap["streamId"]))
        m.mark_ended()
        self.assertIsNone(saved[-1])

    async def test_restore_reattaches_a_chromecast_still_playing_without_replay(self):
        await self.start_relay()
        async with self.http.post(f"{self.api}/streams", json={"url": URL}, headers=HEADERS) as resp:
            stream = (await resp.json())["streamId"]
        tv = ScriptedTv([TvState.IDLE])
        saved = []
        m = self.recovering(tv, saved, tvs=self.KIND_TVS["chromecast"])
        m.restore("tv", stream)
        snap = await settle(m)
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(snap["streamId"], stream)
        self.assertEqual(tv.launch_calls, 0)
        self.assertEqual(tv.replays, [])
        self.assertEqual(saved[-1], ("tv", stream))
        self.assertEqual(self.relay.stop_requests, [])

    async def test_restore_after_restart_reconnects_an_apple_tv_that_dropped(self):
        await self.start_relay()
        async with self.http.post(f"{self.api}/streams", json={"url": URL}, headers=HEADERS) as resp:
            stream = (await resp.json())["streamId"]
        tv = ScriptedTv([TvState.IDLE])
        tv.playbacks = [Playback("gone")]
        saved = []
        m = self.recovering(tv, saved, tvs=self.KIND_TVS["appletv"])
        m.restore("tv", stream)
        snap = await settle(m)
        self.assertEqual(snap["phase"], "playing")
        self.assertEqual(tv.launched, [("tv", self.relay.playlists[-1])])
        self.assertEqual(tv.replays, [])
        self.assertEqual(saved[-1], ("tv", stream))

    async def test_restore_when_the_viewer_stopped_ends_and_stops_own_stream(self):
        await self.start_relay()
        async with self.http.post(f"{self.api}/streams", json={"url": URL}, headers=HEADERS) as resp:
            stream = (await resp.json())["streamId"]
        tv = ScriptedTv([TvState.IDLE])
        tv.playbacks = [Playback("stopped")]
        m = self.recovering(tv, tvs=self.KIND_TVS["chromecast"])
        m.restore("tv", stream)
        snap = await settle(m)
        self.assertEqual(snap["phase"], "ended")
        await m.close()
        self.assertEqual(self.relay.stop_requests, [stream])
        self.assertEqual(tv.launch_calls, 0)

    async def test_restore_gives_up_quietly_when_the_relay_has_another_stream_or_none(self):
        async with self.http.post(f"{self.api}/streams", json={"url": URL}, headers=HEADERS) as resp:
            other = (await resp.json())["streamId"]
        for label in ("other stream", "idle"):
            with self.subTest(label):
                if label == "idle":
                    async with self.http.delete(f"{self.api}/streams/current", params={"streamId": other},
                                                headers=HEADERS) as resp:
                        self.assertEqual(resp.status, 200)
                tv = FakeTv([TvState.IDLE])
                saved = []
                m = self.recovering(tv, saved, tvs=TVS)
                m.restore("living-room", "s-saved-before-restart")
                snap = await settle(m)
                self.assertEqual(snap["phase"], "idle")
                self.assertEqual(saved[-1], None)
                self.assertEqual(tv.launched, [])
                self.assertEqual(tv.check_calls, 0)

    async def test_restore_for_unusable_tv_forgets_the_saved_cast(self):
        tvs = TVS + (SimpleNamespace(id="nocred", name="Den", kind="appletv", airplay_credentials=None),)
        for tv_id in ("gone", "nocred"):
            with self.subTest(tv_id):
                tv = FakeTv([TvState.IDLE])
                saved = []
                m = self.manager(tv, tvs=tvs, persist=saved.append)
                m.restore(tv_id, "s-saved")
                self.assertEqual(m.snapshot()["phase"], "idle")
                self.assertEqual(saved, [None])
                await asyncio.sleep(0.05)
                self.assertEqual(tv.launched, [])
                self.assertEqual(self.relay.received_urls, [])

    # A Roku's dropped video: the TV never resumes it by itself, so the heal replays at once.

    async def _until(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                raise AssertionError("condition never held")
            await asyncio.sleep(0.01)

    async def test_dropped_while_relay_ready_replays_before_settle_passes(self):
        await self.start_relay()
        tv, m = await self.playing_cast("appletv", recover_first=0.2, recover_timeout=5.0, settle_after=NEVER)
        tv.playbacks = [Playback("buffering")]  # a stall: the heal waits, the relay has not been ready long enough
        await self._until(lambda: m.snapshot()["phase"] == "reconnecting")
        tv.replay_heals = True
        tv.playbacks = [Playback("dropped")]
        await self._until(lambda: tv.replays == ["tv"])
        await self._until(lambda: m.snapshot()["phase"] == "playing")
        tv.playbacks = []
        self.assertEqual(tv.launch_calls, 1)

    async def test_dropped_while_relay_not_ready_replays_only_once_it_is_ready(self):
        await self.start_relay()
        tv, m = await self.playing_cast("appletv", recover_first=0.2, recover_timeout=5.0, settle_after=NEVER)
        self.relay.fail_polls = 10**6  # the relay answers nothing: not ready
        tv.playbacks = [Playback("dropped")]
        await self._until(lambda: m.snapshot()["phase"] == "reconnecting")
        await asyncio.sleep(0.3)
        self.assertEqual(tv.replays, [])
        self.relay.fail_polls = 0
        tv.replay_heals = True
        await self._until(lambda: tv.replays == ["tv"])
        tv.playbacks = []

    async def test_dropped_seen_by_the_monitor_starts_a_replay_heal(self):
        await self.start_relay()
        tv, m = await self.playing_cast("appletv", recover_timeout=5.0, settle_after=NEVER)
        tv.replay_heals = True
        tv.playbacks = [Playback("dropped")]
        with self.assertLogs("beamos_web", "INFO") as logs:
            await self._until(lambda: m.snapshot()["phase"] == "playing" and tv.replays == ["tv"])
        tv.playbacks = []
        self.assertEqual(tv.launch_calls, 1)  # replayed on the open session, never relaunched
        self.assertTrue(any("heal step=replay result=sent" in line for line in logs.output))

    # The player is opened while the stream still starts, so the TV shows the starting screen.

    async def launched_early(self, tv, saved=None, **overrides):
        self.relay.early, self.relay.ready_after = True, NEVER
        options = {"ready_timeout": 5.0, "monitor_interval": 0.02} | overrides
        if saved is not None:
            options["persist"] = saved.append
        m = self.manager(tv, **options)
        m.start("living-room", URL)
        await self._until(lambda: tv.launched and m.snapshot()["phase"] == "waiting_for_stream")
        self.assertEqual(tv.launched, [("living-room", self.relay.playlists[0])])
        return m

    async def test_the_player_opens_once_before_the_stream_is_ready(self):
        tv, saved = FakeTv([TvState.IDLE]), []
        with self.assertLogs("beamos_web", "INFO") as logs:
            m = await self.launched_early(tv, saved)
            self.assertEqual(saved[-1], ("living-room", self.relay.stream_id))
            self.relay.ready_after = 0
            self.assertEqual((await settle(m))["phase"], "playing")
            await self._until(lambda: tv.readings > 3)
        self.assertEqual(tv.launch_calls, 1)
        self.assertEqual(tv.ended, [])
        self.assertTrue(any(" screen=" in line for line in logs.output), logs.output)
        self.assertFalse(any("picture" in line for line in logs.output), logs.output)  # the TV plays, but maybe the screen

    async def test_a_kind_can_turn_it_off(self):
        self.relay.early, self.relay.ready_after = True, NEVER
        tv = FakeTv([TvState.IDLE])
        with mock.patch.object(AppleTv, "early_launch", False):
            m = self.manager(tv, ready_timeout=5.0)
            m.start("living-room", URL)
            await self._until(lambda: self.relay._polls > 5)
            self.assertEqual(tv.launched, [])
            self.relay.ready_after = 0
            self.assertEqual((await settle(m))["phase"], "playing")
        self.assertEqual(tv.launch_calls, 1)

    async def test_a_busy_tv_is_never_interrupted(self):
        self.relay.early, self.relay.ready_after = True, NEVER
        for states in ([TvState.BUSY], [TvState.IDLE, TvState.BUSY]):  # the second: it became busy after the check
            with self.subTest(states):
                tv = FakeTv(states)
                self.assertEqual((await self.cast(self.manager(tv)))["error"]["code"], "tv_busy")
                self.assertEqual(tv.launched, [])
                self.assertIsNone(self.relay.stream_id)

    async def test_every_failure_clears_the_screen_and_stops_only_this_stream(self):
        async def fails():
            self.relay.fail_with = "source_error"

        async def is_replaced():
            self.relay.replace_after = 0

        async def is_stopped():
            self.relay._state, self.relay.stream_id = "idle", None

        for change, code in ((fails, "stream_failed"), (is_replaced, "stream_replaced"), (is_stopped, "stream_stopped"),
                             (None, "stream_timeout")):
            with self.subTest(code):
                await self.start_relay()
                tv, saved = FakeTv([TvState.IDLE]), []
                m = await self.launched_early(tv, saved, ready_timeout=5.0 if change else 0.2)
                own = m.snapshot()["streamId"]
                if change:
                    await change()
                self.assertEqual((await settle(m))["error"]["code"], code)
                await self._until(lambda: tv.ended == ["living-room"])
                self.assertEqual(set(self.relay.stop_requests) - {own}, set())
                self.assertIsNone(saved[-1])
                if code == "stream_replaced":
                    self.assertIsNotNone(self.relay.stream_id)

    async def test_cancel_clears_the_screen(self):
        tv = FakeTv([TvState.IDLE])
        m = await self.launched_early(tv)
        await m.cancel()  # its caller stops the stream
        self.assertEqual(m.snapshot()["phase"], "cancelled")
        m.release_tv(m.stream_id)  # as the page's Stop does next
        await self._until(lambda: tv.ended)
        await m.close()
        self.assertEqual(tv.ended, ["living-room"])

    # The app downloads a browser that the page needs, and the start waits for it.

    async def waiting(self, tv, **overrides):
        self.relay.early, self.relay.waiting, self.relay.ready_after = True, True, NEVER
        m = self.manager(tv, **{"ready_timeout": 0.2, "monitor_interval": 0.02} | overrides)
        m.start("living-room", URL)
        await self._until(lambda: m.snapshot()["waitingFor"] == "browser" and m.snapshot()["phase"] == "waiting_for_stream")
        return m

    def arrives(self):
        self.relay.waiting, self.relay.ready_after = False, 0

    async def test_a_wait_for_a_browser_does_not_count_and_then_the_video_starts(self):
        tv = FakeTv([TvState.IDLE])
        m = await self.waiting(tv)
        await asyncio.sleep(0.5)  # longer than ready_timeout
        self.assertEqual((m.snapshot()["phase"], m.snapshot()["waitedSeconds"], tv.launched), ("waiting_for_stream", 0, []))
        self.arrives()
        snap = await settle(m)
        self.assertEqual((snap["phase"], snap["waitingFor"], tv.launch_calls), ("playing", None, 1))

    async def test_after_the_wait_the_time_limit_runs_again(self):
        m = await self.waiting(FakeTv([TvState.IDLE]))
        await asyncio.sleep(0.3)
        self.relay.waiting = False
        self.assertEqual((await settle(m))["error"]["code"], "stream_timeout")

    async def test_after_the_wait_a_busy_tv_gets_nothing_and_a_sleeping_one_is_woken(self):
        for later, phase, launched, woken in ((TvState.BUSY, "failed", 0, 0), (TvState.ASLEEP, "playing", 1, 1)):
            with self.subTest(later):
                await self.start_relay()
                tv = FakeTv([TvState.IDLE])
                m = await self.waiting(tv)
                tv._states = [later, TvState.IDLE]
                self.arrives()
                snap = await settle(m)
                self.assertEqual((snap["phase"], len(tv.launched), tv.wake_calls), (phase, launched, woken))
                if phase == "failed":
                    self.assertEqual(snap["error"]["code"], "tv_busy")

    async def test_a_screen_that_is_open_already_is_closed_for_the_wait(self):
        tv, saved = FakeTv([TvState.IDLE]), []
        m = await self.launched_early(tv, saved)
        self.relay.waiting = True
        await self._until(lambda: tv.ended)
        tv.playbacks = [Playback("stopped")]  # as the closed player reads
        await self._until(lambda: saved[-1] is None)
        await asyncio.sleep(0.1)
        self.assertEqual((m.snapshot()["phase"], tv.ended), ("waiting_for_stream", ["living-room"]))
        tv.playbacks = []
        self.arrives()
        self.assertEqual((await settle(m))["phase"], "playing")
        self.assertEqual(tv.launch_calls, 2)
        m.release_tv(m.stream_id)
        await self._until(lambda: len(tv.ended) == 2)  # a stop still ends the second one

    async def test_a_screen_that_cannot_be_closed_goes_on_when_the_stream_is_ready(self):
        tv = FakeTv([TvState.IDLE])
        m = await self.launched_early(tv)
        tries = []

        async def end(_):
            tries.append(1)
            raise TvUnreachable("busy")

        with mock.patch.object(tv, "end", end):
            self.relay.waiting = True
            await self._until(lambda: len(tries) > 1)  # tried again
            self.arrives()
            self.assertEqual((await settle(m))["phase"], "playing")
        self.assertEqual(tv.launch_calls, 1)

    async def test_a_close_whose_answer_was_lost_is_not_a_viewer_who_left(self):
        tv = FakeTv([TvState.IDLE])
        m = await self.launched_early(tv)

        async def end(_):
            tv.playbacks = [Playback("stopped")]
            raise TvUnreachable("no answer")

        with mock.patch.object(tv, "end", end):
            self.relay.waiting = True
            await self._until(lambda: not m._state["launched"])
        tv.playbacks = []
        self.arrives()
        self.assertEqual((await settle(m))["phase"], "playing")
        self.assertEqual(tv.launch_calls, 2)

    async def test_a_relay_that_no_longer_answers_ends_the_wait(self):
        m = await self.waiting(FakeTv([TvState.IDLE]))
        with mock.patch.object(m._relay, "current", side_effect=RelayError("relay_unreachable")):
            self.assertEqual((await settle(m))["error"]["code"], "stream_timeout")

    async def test_a_browser_that_cannot_be_downloaded(self):
        m = await self.waiting(FakeTv([TvState.IDLE]))
        self.relay.waiting, self.relay.fail_with = False, "browser_missing"
        self.assert_failed(await settle(m), "stream_failed",
                           "The stream failed to start. The browser that this page needs could not be downloaded.")

    async def test_a_stop_during_the_wait(self):
        tv = FakeTv([TvState.IDLE])
        m = await self.waiting(tv)
        await m.cancel()
        self.assertEqual((m.snapshot()["phase"], m.snapshot()["waitingFor"], tv.launched), ("cancelled", None, []))

    async def test_a_viewer_who_closes_the_player_ends_the_start(self):
        tv = FakeTv([TvState.IDLE])
        m = await self.launched_early(tv)
        own = m.snapshot()["streamId"]
        tv.playbacks = [Playback("stopped")]
        self.assertEqual((await settle(m))["phase"], "ended")
        self.assertEqual(self.relay.stop_requests, [own])
        self.assertEqual(tv.ended, [])  # another app may be open by now

    async def test_a_shutdown_leaves_the_screen_and_the_saved_cast_for_the_next_start(self):
        tv, saved = FakeTv([TvState.IDLE]), []
        m = await self.launched_early(tv, saved)
        own = self.relay.stream_id
        await m.close()
        self.assertEqual(saved[-1], ("living-room", own))
        self.assertEqual((tv.ended, self.relay.stop_requests), ([], []))

    async def test_the_relay_is_followed_while_playing(self):
        for change, phase in (("failed", "failed"), ("idle", "ended")):
            with self.subTest(change):
                await self.start_relay()
                tv = FakeTv([TvState.IDLE])
                m = self.manager(tv, monitor_interval=0.02)
                await self.cast(m)
                self.relay.screen = "reconnecting"
                await self._until(lambda: m.snapshot()["screen"] == "reconnecting")
                self.assertEqual(m.snapshot()["phase"], "playing")
                self.relay.screen = None
                await self._until(lambda: m.snapshot()["screen"] is None)
                self.relay._state, self.relay._error = change, "stream_stale"
                await self._until(lambda: m.snapshot()["phase"] == phase and tv.ended == ["living-room"])
                self.assertEqual(tv.replays, [])
