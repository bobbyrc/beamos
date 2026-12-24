"""Offline tests for beamos_web.devices.appletv and the AirPlay player it shares. No device or network is touched."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pyatv
from pyatv.const import DeviceState, PowerState, Protocol as PyatvProtocol
from pyatv.protocols.companion.api import CompanionAPI

from beamos_web.devices import airplay
from beamos_web.devices.appletv import _IMC_EVENTS, _IMC_WAITERS, PyatvController, classify
from beamos_web.tv import Playback, TvCommandFailed, TvState, TvUnreachable
from tests.test_airplay import info_plist

HOST = "192.0.2.10"
CREDENTIALS = "CRED-SECRET-VALUE"
AIRPLAY_CREDENTIALS = "AIRPLAY-SECRET-VALUE"
TV = SimpleNamespace(
    id="living-room", name="Living Room", host=HOST, identifier="ID-1", credentials=CREDENTIALS,
    airplay_credentials=AIRPLAY_CREDENTIALS, companion_port=None, kind="appletv",
)
PLAYLIST = "http://192.0.2.1:18763/" + "ab" * 32 + "/live.m3u8"


def _fake_api(host=HOST, dispatch=None):
    return SimpleNamespace(
        core=SimpleNamespace(config=SimpleNamespace(address=host)),
        dispatch=dispatch or (lambda name, data: None),
    )


def _record_flags(host, flags):
    """Push an _iMC event through the real wrapper, as pyatv would on a live connection."""
    CompanionAPI.event_received(_fake_api(host), "_iMC", {"_mcF": flags})


async def _make_atv(power=PowerState.On):
    done = asyncio.get_running_loop().create_future()
    done.set_result(None)
    return SimpleNamespace(
        power=SimpleNamespace(power_state=power, turn_on=AsyncMock()),
        close=MagicMock(return_value={done}),
    )


def _power_flips_on(atv, after_reads):
    """Power reads Off for the first `after_reads` polls, then On, as a pushed SystemStatus would."""
    reads = []

    def power_state():
        reads.append(1)
        return PowerState.On if len(reads) > after_reads else PowerState.Off

    power = MagicMock()
    type(power).power_state = PropertyMock(side_effect=power_state)
    power.turn_on = AsyncMock()
    atv.power = power
    return atv


def _connect_recording(atv, flags=None, error=None):
    """Connect stand-in: may push a flags event (idle/busy) before returning the atv."""

    async def fake_connect(conf, loop):
        if error is not None:
            raise error
        if flags is not None:
            _record_flags(HOST, flags)
        return atv

    return AsyncMock(side_effect=fake_connect)


def _conf():
    return SimpleNamespace(set_credentials=MagicMock(return_value=True))


class ClassifyTest(unittest.TestCase):
    def test_truth_table(self):
        expected = {
            ("off", None): TvState.ASLEEP,
            ("off", 0): TvState.ASLEEP,
            ("off", 1): TvState.UNKNOWN,
            ("off", 2): TvState.UNKNOWN,
            ("off", 3): TvState.UNKNOWN,
            ("off", 0x100): TvState.ASLEEP,
            ("on", None): TvState.UNKNOWN,
            ("on", 0): TvState.IDLE,
            ("on", 1): TvState.BUSY,
            ("on", 2): TvState.BUSY,
            ("on", 3): TvState.BUSY,
            ("on", 0x100): TvState.IDLE,
            ("unknown", None): TvState.UNKNOWN,
            ("unknown", 0): TvState.UNKNOWN,
            ("unknown", 1): TvState.UNKNOWN,
            ("unknown", 2): TvState.UNKNOWN,
            ("unknown", 3): TvState.UNKNOWN,
            ("unknown", 0x100): TvState.UNKNOWN,
        }
        for (power, flags), state in expected.items():
            with self.subTest(power=power, flags=flags):
                self.assertIs(classify(power, flags), state)

    # Observed on a real Apple TV over a live Companion connection.
    def test_classify_hardware_observed_flags(self):
        self.assertIs(classify("on", 0x100), TvState.IDLE)
        self.assertIs(classify("on", 0x7CF), TvState.BUSY)


class EventWrapperTest(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        _IMC_EVENTS.pop(HOST, None)
        _IMC_WAITERS.pop(HOST, None)

    def test_pin_guard(self):
        # pyatv is pinned to 0.18.0; this fails if the hook point disappears.
        self.assertTrue(hasattr(CompanionAPI, "event_received"))
        self.assertTrue(getattr(CompanionAPI.event_received, "_beamos_wrapped", False))

    async def test_records_flags_and_sets_waiter(self):
        waiter = asyncio.Event()
        _IMC_WAITERS[HOST] = waiter
        dispatched = []
        CompanionAPI.event_received(
            _fake_api(dispatch=lambda n, d: dispatched.append((n, d))), "_iMC", {"_mcF": 3}
        )
        self.assertEqual(_IMC_EVENTS[HOST], 3)
        self.assertTrue(waiter.is_set())
        self.assertEqual(dispatched, [("_iMC", {"_mcF": 3})])  # original still runs first

    async def test_other_events_and_bad_values_are_ignored(self):
        waiter = asyncio.Event()
        _IMC_WAITERS[HOST] = waiter
        CompanionAPI.event_received(_fake_api(), "_other", {"_mcF": 3})
        CompanionAPI.event_received(_fake_api(), "_iMC", {"_mcF": "3"})
        self.assertNotIn(HOST, _IMC_EVENTS)
        self.assertFalse(waiter.is_set())


def _scan():
    """Each scan returns a fresh conf, so set_credentials calls can be told apart per connection."""
    return AsyncMock(side_effect=lambda *args, **kwargs: [_conf()])


def _connect_in_order(companion, airplay_atv=None, flags=0):
    """Launch connects to Companion first, then AirPlay; any other connect gets the Companion atv again."""
    seen = []

    async def fake_connect(conf, loop):
        seen.append(conf)
        if len(seen) == 2 and airplay_atv is not None:
            return airplay_atv
        if flags is not None:
            _record_flags(HOST, flags)
        return companion

    return AsyncMock(side_effect=fake_connect)


def _airplay_atv(play_url):
    return SimpleNamespace(stream=SimpleNamespace(play_url=play_url), close=MagicMock(side_effect=_done_set))


def _done_set():
    done = asyncio.get_running_loop().create_future()
    done.set_result(None)
    return {done}


def _playing(release, urls):
    """A play_url that takes the play commands, then holds the session open until release is set."""

    async def play_url(url):
        urls.append(url)
        airplay.WATCH.get().started.set()
        await release.wait()

    return play_url


async def _until(predicate, timeout=1.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


class PyatvControllerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # No test reaches a real TV: /info answers nothing unless a test says otherwise.
        self.fetch = AsyncMock(return_value=None)
        patcher = patch("beamos_web.devices.airplay.fetch_info", self.fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        _IMC_EVENTS.pop(HOST, None)
        _IMC_WAITERS.pop(HOST, None)

    async def test_idle_starts_airplay_and_end_stops_it(self):
        urls, release = [], asyncio.Event()
        companion, airplay_atv = await _make_atv(), _airplay_atv(_playing(release, urls))
        scan, connect = _scan(), _connect_in_order(companion, airplay_atv, flags=0)
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        with patch("pyatv.scan", scan), patch("pyatv.connect", connect):
            check = await controller.launch_if_idle(TV, PLAYLIST)
            self.assertIs(check.state, TvState.IDLE)
            self.assertEqual(urls, [PLAYLIST])
            self.assertIs(scan.await_args_list[1].kwargs["protocol"], PyatvProtocol.AirPlay)
            connect.await_args_list[1].args[0].set_credentials.assert_called_once_with(
                PyatvProtocol.AirPlay, AIRPLAY_CREDENTIALS
            )
            companion.close.assert_called_once()
            airplay_atv.close.assert_not_called()
            await controller.end(TV)
        airplay_atv.close.assert_called_once()

    async def test_busy_does_not_start_airplay(self):
        airplay_atv = _airplay_atv(MagicMock())
        companion = await _make_atv()
        connect = _connect_in_order(companion, airplay_atv, flags=2)
        with patch("pyatv.scan", _scan()), patch("pyatv.connect", connect):
            check = await PyatvController(flag_wait=0.05).launch_if_idle(TV, PLAYLIST)
        self.assertIs(check.state, TvState.BUSY)
        self.assertEqual(connect.await_count, 1)
        airplay_atv.stream.play_url.assert_not_called()
        companion.close.assert_called_once()

    async def test_no_event_is_unknown_and_does_not_start_airplay(self):
        companion = await _make_atv()
        connect = _connect_in_order(companion, flags=None)
        with patch("pyatv.scan", _scan()), patch("pyatv.connect", connect):
            check = await PyatvController(flag_wait=0.05).launch_if_idle(TV, PLAYLIST)
        self.assertEqual(check.state, TvState.UNKNOWN)
        self.assertIsNone(check.flags)
        self.assertEqual(check.power, "on")
        self.assertEqual(connect.await_count, 1)
        companion.close.assert_called_once()

    async def test_missing_airplay_credentials_fails_before_any_scan(self):
        tv = SimpleNamespace(**{**vars(TV), "airplay_credentials": None})
        scan, connect = _scan(), _connect_in_order(await _make_atv())
        with patch("pyatv.scan", scan), patch("pyatv.connect", connect):
            with self.assertRaises(TvCommandFailed) as ctx:
                await PyatvController(flag_wait=0.05).launch_if_idle(tv, PLAYLIST)
        self.assertEqual(str(ctx.exception), "needs airplay pairing")
        scan.assert_not_awaited()
        connect.assert_not_awaited()

    async def test_play_error_before_start_is_command_failed_and_closes(self):
        async def play_url(url):
            raise RuntimeError("bad " + AIRPLAY_CREDENTIALS)

        airplay_atv = _airplay_atv(play_url)
        with patch("pyatv.scan", _scan()), patch(
            "pyatv.connect", _connect_in_order(await _make_atv(), airplay_atv)
        ):
            with self.assertRaises(TvCommandFailed) as ctx:
                await PyatvController(flag_wait=0.05, play_wait=5).launch_if_idle(TV, PLAYLIST)
        self.assertEqual(str(ctx.exception), "launch failed")
        airplay_atv.close.assert_called_once()

    async def test_play_that_never_starts_times_out_and_closes(self):
        never = asyncio.Event()

        async def play_url(url):
            await never.wait()

        airplay_atv = _airplay_atv(play_url)
        with patch("pyatv.scan", _scan()), patch(
            "pyatv.connect", _connect_in_order(await _make_atv(), airplay_atv)
        ):
            with self.assertRaises(TvCommandFailed) as ctx:
                await PyatvController(flag_wait=0.05, play_wait=0.05).launch_if_idle(TV, PLAYLIST)
        self.assertEqual(str(ctx.exception), "launch failed")
        airplay_atv.close.assert_called_once()

    async def test_airplay_connect_failure_is_unreachable(self):
        companion = await _make_atv()
        error = pyatv.exceptions.ConnectionFailedError(f"failed {HOST} {AIRPLAY_CREDENTIALS}")
        seen = []

        async def fake_connect(conf, loop):
            seen.append(conf)
            if len(seen) == 2:
                raise error
            _record_flags(HOST, 0)
            return companion

        with patch("pyatv.scan", _scan()), patch("pyatv.connect", AsyncMock(side_effect=fake_connect)):
            with self.assertRaises(TvUnreachable) as ctx:
                await PyatvController(flag_wait=0.05).launch_if_idle(TV, PLAYLIST)
        self.assertEqual(str(ctx.exception), "airplay connect failed")
        self.assertNotIn(AIRPLAY_CREDENTIALS, str(ctx.exception))

    async def test_home_ends_airplay_then_sends_home(self):
        urls, release = [], asyncio.Event()
        companion, airplay_atv = await _make_atv(), _airplay_atv(_playing(release, urls))
        companion.remote_control = SimpleNamespace(home=AsyncMock())
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        with patch("pyatv.scan", _scan()), patch("pyatv.connect", _connect_in_order(companion, airplay_atv)):
            await controller.launch_if_idle(TV, PLAYLIST)
            await controller.home(TV)
        airplay_atv.close.assert_called_once()
        companion.remote_control.home.assert_awaited_once_with()

    async def test_close_ends_every_session(self):
        urls, release = [], asyncio.Event()
        airplay_atv = _airplay_atv(_playing(release, urls))
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        with patch("pyatv.scan", _scan()), patch(
            "pyatv.connect", _connect_in_order(await _make_atv(), airplay_atv)
        ):
            await controller.launch_if_idle(TV, PLAYLIST)
            await controller.close()
        airplay_atv.close.assert_called_once()

    async def test_companion_port_connects_directly_and_keeps_idle_rule(self):
        tv = SimpleNamespace(**{**vars(TV), "companion_port": 49153})
        self.fetch.return_value = info_plist()
        for flags, played in ((2, False), (0, True)):
            with self.subTest(flags=flags):
                airplay_atv = _airplay_atv(_playing(asyncio.Event(), []))
                scan, connect = _scan(), _connect_in_order(await _make_atv(), airplay_atv, flags=flags)
                controller = PyatvController(flag_wait=0.05, play_wait=5)
                with patch("pyatv.scan", scan), patch("pyatv.connect", connect):
                    await controller.launch_if_idle(tv, PLAYLIST)
                    await controller.end(tv)
                conf = connect.await_args_list[0].args[0]
                service = conf.get_service(PyatvProtocol.Companion)
                self.assertEqual((str(conf.address), conf.identifier), (HOST, "ID-1"))
                self.assertEqual((service.port, service.credentials), (49153, CREDENTIALS))
                self.assertEqual(scan.await_count, 0)  # another network segment: nothing is discovered
                self.assertEqual(connect.await_count, 1 + int(played))

    async def test_companion_port_tv_plays_over_airplay_built_from_info_without_any_scan(self):
        tv = SimpleNamespace(**{**vars(TV), "companion_port": 49153})
        self.fetch.return_value = info_plist()
        urls = []
        airplay_atv = _airplay_atv(_playing(asyncio.Event(), urls))
        scan, connect = _scan(), _connect_in_order(await _make_atv(), airplay_atv, flags=0)
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        with patch("pyatv.scan", scan), patch("pyatv.connect", connect):
            check = await controller.launch_if_idle(tv, PLAYLIST)
            await controller.end(tv)
        self.assertIs(check.state, TvState.IDLE)
        self.assertEqual(urls, [PLAYLIST])
        scan.assert_not_awaited()
        self.fetch.assert_awaited_once_with(HOST)
        service = connect.await_args_list[1].args[0].get_service(PyatvProtocol.AirPlay)
        self.assertEqual((service.port, service.credentials), (7000, AIRPLAY_CREDENTIALS))
        self.assertEqual(service.properties["osvers"], "27.3")

    async def test_airplay_scan_that_finds_nothing_falls_back_to_info(self):
        self.fetch.return_value = info_plist()
        urls = []
        airplay_atv = _airplay_atv(_playing(asyncio.Event(), urls))
        companion_conf = _conf()
        scan = AsyncMock(side_effect=lambda *a, **kw: [companion_conf] if kw["protocol"] is PyatvProtocol.Companion else [])
        connect = _connect_in_order(await _make_atv(), airplay_atv, flags=0)
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        with patch("pyatv.scan", scan), patch("pyatv.connect", connect):
            await controller.launch_if_idle(TV, PLAYLIST)
            await controller.end(TV)
        self.assertEqual(urls, [PLAYLIST])
        self.assertIs(scan.await_args_list[1].kwargs["protocol"], PyatvProtocol.AirPlay)
        self.fetch.assert_awaited_once_with(HOST)
        self.assertEqual(connect.await_args_list[1].args[0].get_service(PyatvProtocol.AirPlay).port, 7000)

    async def test_info_unreachable_or_unusable_is_tv_unreachable(self):
        tv = SimpleNamespace(**{**vars(TV), "companion_port": 49153})
        for info in (None, {"features": "garbage"}):
            with self.subTest(info=info):
                self.fetch.return_value = info
                connect = _connect_in_order(await _make_atv(), flags=0)
                with patch("pyatv.scan", _scan()), patch("pyatv.connect", connect):
                    with self.assertRaises(TvUnreachable) as ctx:
                        await PyatvController(flag_wait=0.05).launch_if_idle(tv, PLAYLIST)
                self.assertEqual(str(ctx.exception), "airplay service not found")
                self.assertEqual(connect.await_count, 1)  # only the Companion check; no AirPlay connect

    async def test_wake_returns_once_power_flips_on(self):
        atv = _power_flips_on(await _make_atv(), after_reads=2)
        with patch("pyatv.scan", AsyncMock(return_value=[_conf()])), patch(
            "pyatv.connect", _connect_recording(atv)
        ):
            await PyatvController(flag_wait=0.05, wake_wait=5).wake(TV)
        atv.power.turn_on.assert_awaited_once_with()
        atv.close.assert_called_once()

    async def test_wake_stays_off_is_command_failed(self):
        atv = await _make_atv(power=PowerState.Off)
        with patch("pyatv.scan", AsyncMock(return_value=[_conf()])), patch(
            "pyatv.connect", _connect_recording(atv)
        ):
            with self.assertRaises(TvCommandFailed) as ctx:
                await PyatvController(flag_wait=0.05, wake_wait=0.3).wake(TV)
        self.assertEqual(str(ctx.exception), "wake failed")
        atv.power.turn_on.assert_awaited_once_with()
        atv.close.assert_called_once()

    async def test_wake_turn_on_error_is_command_failed(self):
        atv = await _make_atv(power=PowerState.Off)
        atv.power.turn_on = AsyncMock(side_effect=RuntimeError("boom"))
        with patch("pyatv.scan", AsyncMock(return_value=[_conf()])), patch(
            "pyatv.connect", _connect_recording(atv)
        ):
            with self.assertRaises(TvCommandFailed) as ctx:
                await PyatvController(flag_wait=0.05).wake(TV)
        self.assertEqual(str(ctx.exception), "wake failed")
        atv.close.assert_called_once()

    async def test_scan_empty_is_unreachable(self):
        connect = _connect_in_order(await _make_atv())
        with patch("pyatv.scan", AsyncMock(return_value=[])), patch("pyatv.connect", connect):
            with self.assertRaises(TvUnreachable):
                await PyatvController(flag_wait=0.05).check(TV)
        connect.assert_not_awaited()

    async def test_connect_error_is_unreachable_without_host_or_credentials(self):
        atv = await _make_atv()
        error = pyatv.exceptions.ConnectionFailedError(f"failed {HOST} {CREDENTIALS}")
        with patch("pyatv.scan", AsyncMock(return_value=[_conf()])), patch(
            "pyatv.connect", _connect_recording(atv, error=error)
        ):
            with self.assertRaises(TvUnreachable) as ctx:
                await PyatvController(flag_wait=0.05).launch_if_idle(TV, PLAYLIST)
        message = str(ctx.exception)
        self.assertEqual(message, "connect failed")
        self.assertNotIn(HOST, message)
        self.assertNotIn(CREDENTIALS, message)

    async def test_check_reads_power_and_flags(self):
        atv = await _make_atv(power=PowerState.Off)
        with patch("pyatv.scan", AsyncMock(return_value=[_conf()])), patch(
            "pyatv.connect", _connect_recording(atv, flags=0)
        ):
            check = await PyatvController(flag_wait=0.05).check(TV)
        self.assertEqual((check.state, check.power, check.flags), (TvState.ASLEEP, "off", 0))

    async def test_end_without_session_does_not_connect(self):
        connect, scan = AsyncMock(), AsyncMock()
        with patch("pyatv.scan", scan), patch("pyatv.connect", connect):
            self.assertIsNone(await PyatvController(flag_wait=0.05).end(TV))
        scan.assert_not_awaited()
        connect.assert_not_awaited()

    async def test_home_sends_home_and_closes(self):
        atv = await _make_atv()
        atv.remote_control = SimpleNamespace(home=AsyncMock())
        with patch("pyatv.scan", AsyncMock(return_value=[_conf()])), patch(
            "pyatv.connect", _connect_recording(atv)
        ):
            await PyatvController(flag_wait=0.05).home(TV)
        atv.remote_control.home.assert_awaited_once_with()
        atv.close.assert_called_once()

    async def test_home_error_is_command_failed(self):
        atv = await _make_atv()
        atv.remote_control = SimpleNamespace(home=AsyncMock(side_effect=RuntimeError("boom " + CREDENTIALS)))
        with patch("pyatv.scan", AsyncMock(return_value=[_conf()])), patch(
            "pyatv.connect", _connect_recording(atv)
        ):
            with self.assertRaises(TvCommandFailed) as ctx:
                await PyatvController(flag_wait=0.05).home(TV)
        self.assertEqual(str(ctx.exception), "home failed")
        atv.close.assert_called_once()

    async def test_start_pairing_delegates_to_pair_begin(self):
        sentinel = object()
        begin = AsyncMock(return_value=sentinel)
        with patch("beamos_web.devices.pairing.begin", begin):
            result = await PyatvController().start_pairing(HOST, "airplay")
        begin.assert_awaited_once_with(HOST, "airplay")
        self.assertIs(result, sentinel)


def _metadata(device_state=None, position=None, error=None):
    """The atv.metadata stand-in: playing() returns what the TV reports, or raises."""
    if error is not None:
        return SimpleNamespace(playing=AsyncMock(side_effect=error))
    return SimpleNamespace(
        playing=AsyncMock(return_value=SimpleNamespace(device_state=device_state, position=position))
    )


def _hooked_player():
    """beamos_web's hooked pyatv player on a stand-in connection, reporting to the current Watch."""
    connection = SimpleNamespace(transport=None, connection_lost=lambda exc: None)
    return airplay._Player(SimpleNamespace(connection=connection), None, "rid")


class PlaybackTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fetch = AsyncMock(return_value=None)  # the end-of-session probe: the TV doesn't answer unless set
        patcher = patch("beamos_web.devices.airplay.fetch_info", self.fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        _IMC_EVENTS.pop(HOST, None)
        _IMC_WAITERS.pop(HOST, None)

    async def _start(self, controller, airplay_atv):
        """Launch a session on the Apple TV with the given AirPlay stand-in; closed again at cleanup."""
        self.addAsyncCleanup(controller.close)
        with patch("pyatv.scan", _scan()), patch(
            "pyatv.connect", _connect_in_order(await _make_atv(), airplay_atv)
        ):
            await controller.launch_if_idle(TV, PLAYLIST)
        return airplay_atv

    async def test_no_session_and_no_history_is_gone(self):
        self.assertEqual(await PyatvController().playback(TV, PLAYLIST), Playback("gone"))

    async def test_connection_drop_reads_gone(self):
        async def play_url(url):
            airplay.WATCH.get().started.set()  # then the connection goes away and play_url returns

        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, _airplay_atv(play_url))
        await _until(lambda: TV.id not in controller._plays)
        self.assertEqual(await controller.playback(TV, PLAYLIST), Playback("gone"))

    async def _ends(self, close_exc=None, closes=True, probe=True, raises=None):
        """A session whose play_url returns once the TV connection closes, as the pinned pyatv does."""
        async def play_url(url):
            watch = airplay.WATCH.get()
            watch.started.set()
            if raises is not None:
                raise raises
            if closes:  # what pyatv's HttpConnection.connection_lost reports, through the hook
                watch.closed, watch.close_error = True, None if close_exc is None else type(close_exc).__name__

        self.fetch.return_value = info_plist() if probe else None
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        with self.assertLogs("beamos_web", "INFO") as logs:
            await self._start(controller, _airplay_atv(play_url))
            await _until(lambda: TV.id not in controller._plays)
            reading = await controller.playback(TV, PLAYLIST)
        return reading, logs.output

    async def test_clean_close_from_a_tv_that_answers_is_the_viewer_ending(self):
        reading, logs = await self._ends()
        self.assertEqual(reading, Playback("stopped"))
        self.fetch.assert_awaited_once_with(HOST, timeout=3.0)
        self.assertTrue(any("airplay=closed close=clean probe=ok" in line for line in logs))
        self.assertTrue(any("airplay=left" in line for line in logs))

    async def test_clean_close_from_a_tv_that_does_not_answer_is_gone(self):
        reading, logs = await self._ends(probe=False)
        self.assertEqual(reading, Playback("gone"))
        self.assertTrue(any("close=clean probe=none" in line for line in logs))

    async def test_error_close_is_gone_even_if_the_tv_answers(self):
        reading, logs = await self._ends(close_exc=ConnectionResetError("x " + PLAYLIST))
        self.assertEqual(reading, Playback("gone"))
        self.assertTrue(any("close=error:ConnectionResetError probe=ok" in line for line in logs))
        self.assertFalse(any(PLAYLIST in line for line in logs))

    async def test_return_without_a_close_is_gone(self):
        # e.g. itemPlayedToEnd when the relay stream ends: the cast's own relay check then ends it
        reading, logs = await self._ends(closes=False)
        self.assertEqual(reading, Playback("gone"))
        self.assertTrue(any("close=none probe=ok" in line for line in logs))

    async def test_exception_from_play_url_is_gone_without_a_probe(self):
        reading, logs = await self._ends(raises=RuntimeError("receiver said " + PLAYLIST))
        self.assertEqual(reading, Playback("gone"))
        self.fetch.assert_not_awaited()
        self.assertFalse(any(PLAYLIST in line for line in logs))

    async def test_reading_during_the_probe_waits_for_its_result(self):
        gate = asyncio.Event()

        async def slow_probe(host, timeout):
            await gate.wait()
            return info_plist()

        async def play_url(url):
            watch = airplay.WATCH.get()
            watch.started.set()
            watch.closed = True

        self.fetch.side_effect = slow_probe
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, _airplay_atv(play_url))
        await _until(lambda: TV.id not in controller._plays)
        reading = asyncio.get_running_loop().create_task(controller.playback(TV, PLAYLIST))
        await asyncio.sleep(0.05)
        self.assertFalse(reading.done())  # not "gone" while the probe runs
        gate.set()
        self.assertEqual(await reading, Playback("stopped"))

    async def test_viewer_stop_reads_stopped_until_end_clears_it(self):
        async def play_url(url):
            watch = airplay.WATCH.get()
            watch.started.set()
            watch.left = True

        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, _airplay_atv(play_url))
        await _until(lambda: TV.id not in controller._plays)
        self.assertEqual(await controller.playback(TV, PLAYLIST), Playback("stopped"))
        await controller.end(TV)
        self.assertEqual(await controller.playback(TV, PLAYLIST), Playback("gone"))

    async def test_failed_launch_clears_a_remembered_stop(self):
        async def left(url):
            watch = airplay.WATCH.get()
            watch.started.set()
            watch.left = True

        async def fails(url):
            raise RuntimeError("bad")

        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, _airplay_atv(left))
        await _until(lambda: TV.id not in controller._plays)
        self.assertEqual(await controller.playback(TV, PLAYLIST), Playback("stopped"))
        with patch("pyatv.scan", _scan()), patch(
            "pyatv.connect", _connect_in_order(await _make_atv(), _airplay_atv(fails))
        ):
            with self.assertRaises(TvCommandFailed):
                await controller.launch_if_idle(TV, PLAYLIST)
        self.assertEqual(await controller.playback(TV, PLAYLIST), Playback("gone"))

    async def test_playing_reads_position(self):
        release = asyncio.Event()
        airplay_atv = _airplay_atv(_playing(release, []))
        airplay_atv.metadata = _metadata(DeviceState.Playing, 12.5)
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, airplay_atv)
        self.assertEqual(await controller.playback(TV, PLAYLIST), Playback("playing", 12.5))
        airplay_atv.metadata = _metadata(DeviceState.Playing, None)
        self.assertEqual(await controller.playback(TV, PLAYLIST), Playback("playing", None))
        release.set()

    async def test_paused_reads_paused(self):
        release = asyncio.Event()
        airplay_atv = _airplay_atv(_playing(release, []))
        airplay_atv.metadata = _metadata(DeviceState.Paused, 4.0)
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, airplay_atv)
        self.assertEqual(await controller.playback(TV, PLAYLIST), Playback("paused"))
        release.set()

    async def test_loading_and_seeking_read_buffering(self):
        release = asyncio.Event()
        airplay_atv = _airplay_atv(_playing(release, []))
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, airplay_atv)
        for state in (DeviceState.Loading, DeviceState.Seeking):
            with self.subTest(state=state):
                airplay_atv.metadata = _metadata(state, 1.0)
                self.assertEqual(await controller.playback(TV, PLAYLIST), Playback("buffering"))
        release.set()

    async def test_idle_stopped_and_unknown_state_read_playing_without_position(self):
        release = asyncio.Event()
        airplay_atv = _airplay_atv(_playing(release, []))
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, airplay_atv)
        for state in (DeviceState.Idle, DeviceState.Stopped, None):
            with self.subTest(state=state):
                airplay_atv.metadata = _metadata(state, 1.0)
                self.assertEqual(await controller.playback(TV, PLAYLIST), Playback("playing", None))
        release.set()

    async def test_unreadable_metadata_reads_playing_without_position(self):
        release = asyncio.Event()
        airplay_atv = _airplay_atv(_playing(release, []))
        airplay_atv.metadata = _metadata(error=RuntimeError("no metadata"))
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, airplay_atv)
        with self.assertNoLogs("beamos_web", "INFO"):
            self.assertEqual(await controller.playback(TV, PLAYLIST), Playback("playing", None))
        release.set()

    async def test_event_names_are_reported_once(self):
        release = asyncio.Event()

        async def play_url(url):
            watch = airplay.WATCH.get()
            watch.started.set()
            watch.events.extend(["playbackState:paused", "notification:itemPlayedToEnd", "playbackState:paused"])
            await release.wait()

        airplay_atv = _airplay_atv(play_url)
        airplay_atv.metadata = _metadata(DeviceState.Playing, 3.0)
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, airplay_atv)
        self.assertEqual(
            await controller.playback(TV, PLAYLIST),
            Playback("playing", 3.0, ("playbackState:paused", "notification:itemPlayedToEnd")),
        )
        self.assertEqual(await controller.playback(TV, PLAYLIST), Playback("playing", 3.0))
        release.set()

    async def test_buffer_empty_event_forces_buffering(self):
        release = asyncio.Event()

        async def play_url(url):
            watch = airplay.WATCH.get()
            watch.started.set()
            watch.events.append("notification:playbackBufferEmpty")
            watch.receiver = "buffering"  # what the _Player hook records for that command
            await release.wait()

        airplay_atv = _airplay_atv(play_url)
        airplay_atv.metadata = _metadata(DeviceState.Playing, 5.0)
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, airplay_atv)
        self.assertEqual(
            await controller.playback(TV, PLAYLIST),
            Playback("buffering", None, ("notification:playbackBufferEmpty",)),
        )
        release.set()

    async def test_receiver_buffering_lasts_across_readings_until_it_plays_again(self):
        # Real TV during a relay freeze: metadata kept reporting Playing with a moving position.
        release, holder = asyncio.Event(), {}

        async def play_url(url):
            holder["watch"] = watch = airplay.WATCH.get()
            watch.started.set()
            await release.wait()

        airplay_atv = _airplay_atv(play_url)
        positions = iter(range(10, 100))
        airplay_atv.metadata = SimpleNamespace(playing=AsyncMock(side_effect=lambda: SimpleNamespace(
            device_state=DeviceState.Playing, position=next(positions))))
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, airplay_atv)
        watch = holder["watch"]
        watch.receiver = "buffering"
        for _ in range(3):  # later readings carry no event, and still read buffering
            self.assertEqual((await controller.playback(TV, PLAYLIST)).state, "buffering")
        watch.receiver = "playing"
        reading = await controller.playback(TV, PLAYLIST)
        self.assertEqual(reading.state, "playing")
        self.assertIsNotNone(reading.position)
        release.set()

    async def test_real_freeze_batches_read_through_the_player_hook(self):
        from tests.test_airplay import FREEZE_BATCHES
        release, holder = asyncio.Event(), {}

        async def play_url(url):
            watch = airplay.WATCH.get()
            holder["player"] = _hooked_player()  # created inside play_url, like pyatv's player
            watch.started.set()
            await release.wait()

        airplay_atv = _airplay_atv(play_url)
        positions = iter(range(10, 100))  # the remote-control channel kept a moving position during the freeze
        airplay_atv.metadata = SimpleNamespace(playing=AsyncMock(side_effect=lambda: SimpleNamespace(
            device_state=DeviceState.Playing, position=next(positions))))
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, airplay_atv)
        states = [(await controller.playback(TV, PLAYLIST)).state]
        for batch in FREEZE_BATCHES[:2] + [[]] + FREEZE_BATCHES[2:]:  # an empty 5 s reading mid-freeze
            for kind, name in batch:
                holder["player"]._handle_command({"type": kind, "name": name})
            states.append((await controller.playback(TV, PLAYLIST)).state)
        self.assertEqual(states, ["playing", "buffering", "buffering", "buffering", "playing"])
        release.set()

    async def test_viewer_pause_wins_over_receiver_buffering(self):
        release = asyncio.Event()

        async def play_url(url):
            watch = airplay.WATCH.get()
            watch.started.set()
            watch.receiver = "buffering"
            await release.wait()

        airplay_atv = _airplay_atv(play_url)
        airplay_atv.metadata = _metadata(DeviceState.Paused, 5.0)
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, airplay_atv)
        self.assertEqual((await controller.playback(TV, PLAYLIST)).state, "paused")
        release.set()

    async def test_buffer_empty_event_forces_buffering_when_metadata_fails(self):
        release = asyncio.Event()

        async def play_url(url):
            watch = airplay.WATCH.get()
            watch.started.set()
            watch.events.append("notification:playbackBufferEmpty")
            watch.receiver = "buffering"  # what the _Player hook records for that command
            await release.wait()

        airplay_atv = _airplay_atv(play_url)
        airplay_atv.metadata = _metadata(error=RuntimeError("no metadata"))
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, airplay_atv)
        self.assertEqual(
            await controller.playback(TV, PLAYLIST),
            Playback("buffering", None, ("notification:playbackBufferEmpty",)),
        )
        release.set()

    async def test_replay_without_session_fails(self):
        with self.assertRaises(TvCommandFailed) as ctx:
            await PyatvController().replay(TV, PLAYLIST)
        self.assertEqual(str(ctx.exception), "no session")

    async def test_replay_goes_to_the_open_session(self):
        release = asyncio.Event()
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, _airplay_atv(_playing(release, [])))
        replay = AsyncMock()
        with patch("beamos_web.devices.airplay.replay", replay), self.assertLogs("beamos_web", "INFO") as logs:
            await controller.replay(TV, PLAYLIST)
        watch, url = replay.await_args.args
        self.assertIsInstance(watch, airplay.Watch)
        self.assertEqual(url, PLAYLIST)
        self.assertIn("airplay=replayed", logs.output[-1])
        release.set()

    async def test_replay_failure_is_command_failed_without_the_playlist(self):
        release = asyncio.Event()
        controller = PyatvController(flag_wait=0.05, play_wait=5)
        await self._start(controller, _airplay_atv(_playing(release, [])))
        with patch("beamos_web.devices.airplay.replay", AsyncMock(side_effect=RuntimeError("boom " + PLAYLIST))):
            with self.assertRaises(TvCommandFailed) as ctx:
                await controller.replay(TV, PLAYLIST)
        self.assertEqual(str(ctx.exception), "replay failed")
        self.assertNotIn(PLAYLIST, str(ctx.exception))
        release.set()


class PairingDependencyTest(unittest.TestCase):
    def test_srp_init_and_step1_offline(self):
        # Fails with srptools 2.0.0 (keyword-only private argument); pyatv 0.18.0 needs srptools 1.0.1.
        from pyatv.auth.hap_srp import SRPAuthHandler

        handler = SRPAuthHandler()
        handler.initialize()
        handler.step1(1234)


class AirPlayRefusedTest(unittest.IsolatedAsyncioTestCase):
    async def test_rejected_key_raises_airplay_refused_which_is_still_a_command_failure(self):
        from pyatv.exceptions import AuthenticationError

        from beamos_web.tv import AirPlayRefused

        atv = SimpleNamespace(
            stream=SimpleNamespace(play_url=AsyncMock(side_effect=AuthenticationError("not authenticated"))),
            close=MagicMock(return_value=[]),
        )
        conf = SimpleNamespace(set_credentials=MagicMock(return_value=True))
        with patch("beamos_web.devices.airplay.config", AsyncMock(return_value=conf)), \
                patch("pyatv.connect", AsyncMock(return_value=atv)):
            with self.assertRaises(AirPlayRefused) as ctx:
                await PyatvController(play_wait=5)._start_play(TV, PLAYLIST, scan=True)
        self.assertIsInstance(ctx.exception, TvCommandFailed)
        self.assertEqual(str(ctx.exception), "launch failed")
        atv.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
