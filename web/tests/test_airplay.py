"""The AirPlay hook on pyatv's video-v2 player. No device or network is touched."""

import asyncio
import unittest
import unittest.mock
from types import SimpleNamespace

import pyatv.protocols.airplay as pyatv_airplay
from pyatv.protocols.airplay.utils import AirPlayFlags, parse_features

from beamos_web.devices import airplay

PLAYLIST = "http://192.0.2.1:18763/" + "ab" * 32 + "/live.m3u8"


def _features(flags):
    """The feature string the TV advertises, in the form parse_features reads."""
    return f"0x{flags & 0xFFFFFFFF:08x},0x{flags >> 32:x}"


def _service(flags):
    return SimpleNamespace(properties={"features": _features(flags)})


def _player():
    connection = SimpleNamespace(transport=None, lost=[])
    connection.connection_lost = connection.lost.append  # stands in for pyatv's HttpConnection.connection_lost
    return airplay._Player(SimpleNamespace(connection=connection), None, "rid")


class HookTest(unittest.TestCase):
    def test_feature_string_round_trips(self):
        both = AirPlayFlags.SupportsAirPlayVideoV1 | AirPlayFlags.SupportsAirPlayVideoV2
        self.assertEqual(parse_features(_features(both)), both)

    def test_video_v2_is_used_when_v1_is_also_advertised(self):
        both = AirPlayFlags.SupportsAirPlayVideoV1 | AirPlayFlags.SupportsAirPlayVideoV2
        self.assertIs(pyatv_airplay._video_v2_only(_service(both)), True)

    def test_video_v2_is_used_when_only_v2_is_advertised(self):
        self.assertIs(pyatv_airplay._video_v2_only(_service(AirPlayFlags.SupportsAirPlayVideoV2)), True)

    def test_v1_only_is_not_v2(self):
        self.assertIs(pyatv_airplay._video_v2_only(_service(AirPlayFlags.SupportsAirPlayVideoV1)), False)

    def test_player_is_the_hooked_subclass(self):
        self.assertIs(pyatv_airplay.AirPlayVideoV2Player, airplay._Player)
        self.assertTrue(issubclass(airplay._Player, airplay._Base))

    def test_missing_hook_fails_loudly(self):
        with self.assertRaisesRegex(RuntimeError, "pinned pyatv lacks x"):
            airplay._require(False, "x")
        airplay._require(True, "x")


class WatchTest(unittest.IsolatedAsyncioTestCase):
    def _command(self, command, watch):
        token = airplay.WATCH.set(watch)
        try:
            _player()._handle_command(command)
        finally:
            airplay.WATCH.reset(token)

    def test_stopped_means_the_viewer_left(self):
        watch = airplay.Watch()
        self._command({"type": "playbackState", "name": "stopped"}, watch)
        self.assertTrue(watch.left)

    def test_played_to_end_is_not_the_viewer_leaving(self):
        watch = airplay.Watch()
        self._command({"type": "notification", "name": "itemPlayedToEnd"}, watch)
        self.assertFalse(watch.left)

    def test_failure_is_not_a_departure(self):
        watch = airplay.Watch()
        self._command({"type": "notification", "name": "itemFailedToPlayToEnd", "params": "x"}, watch)
        self.assertFalse(watch.left)

    def test_no_watch_in_context_is_harmless(self):
        _player()._handle_command({"type": "playbackState", "name": "stopped"})

    def test_names_are_recorded_once_in_first_seen_order(self):
        watch = airplay.Watch()
        for name in ("itemPlayedToEnd", "BufferEmpty", "itemPlayedToEnd"):
            self._command({"type": "notification", "name": name}, watch)
        self.assertEqual(watch.take_events(), ("notification:itemPlayedToEnd", "notification:BufferEmpty"))
        self.assertEqual(watch.take_events(), ())

    def test_url_or_odd_names_are_not_recorded(self):
        watch = airplay.Watch()
        self._command({"type": "notification", "name": "http://x"}, watch)
        self._command({"type": "playbackState", "name": "bad name"}, watch)
        self._command({"type": 3, "name": "stopped"}, watch)
        self.assertEqual(watch.take_events(), ())

    def test_only_the_last_fifty_names_are_kept(self):
        watch = airplay.Watch()
        names = [f"ev{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(60)]
        for name in names:
            self._command({"type": "playbackState", "name": name}, watch)
        self.assertEqual(watch.take_events(), tuple(f"playbackState:{n}" for n in names[10:]))

    def test_player_is_attached_to_the_watch(self):
        watch = airplay.Watch()
        token = airplay.WATCH.set(watch)
        try:
            player = _player()
        finally:
            airplay.WATCH.reset(token)
        self.assertIs(watch.player, player)

    def test_send_and_queue_item_hooks_are_present(self):
        self.assertTrue(callable(airplay._Base._send))
        self.assertTrue(callable(airplay._player_module._queue_item))

    async def test_replay_sends_the_play_commands_in_order(self):
        sent = []

        async def send(command):
            sent.append(command)

        watch = airplay.Watch()
        watch.player = SimpleNamespace(_send=send)
        await airplay.replay(watch, PLAYLIST)
        self.assertEqual([c["type"] for c in sent], ["insertPlayQueueItem", "setProperty", "setRate"])
        self.assertIn(PLAYLIST, str(sent[0]["item"]))  # the item carries a fresh id on every call, so check the URL
        self.assertEqual(sent[1:], [
            {"type": "setProperty", "property": "actionAtItemEnd", "value": 1},
            {"type": "setRate", "rate": 1.0},
        ])

    async def test_replay_without_player_raises(self):
        with self.assertRaisesRegex(RuntimeError, "no player"):
            await airplay.replay(airplay.Watch(), PLAYLIST)

    async def test_started_is_set_once_media_is_waited_on(self):
        watch = airplay.Watch()
        token = airplay.WATCH.set(watch)
        try:
            await _player()._wait_for_media_to_end()
        finally:
            airplay.WATCH.reset(token)
        self.assertTrue(watch.started.is_set())


if __name__ == "__main__":
    unittest.main()


# A made-up Apple TV /info reply, shaped like the real one (values are not from any device).
FEATURES = (0x3C177FDE << 32) | 0x4A7FDFD5


def _txt(**entries):
    """An mDNS TXT record: each entry is one length-prefixed key=value string."""
    out = b""
    for key, value in entries.items():
        item = f"{key}={value}".encode()
        out += bytes([len(item)]) + item
    return out


def info_plist(**overrides):
    info = {
        "deviceID": "AA:BB:CC:DD:EE:01", "features": FEATURES, "model": "AppleTV14,1", "name": "Den",
        "sourceVersion": "1015.8.1", "statusFlags": 0x18644, "pk": b"\x01" * 32, "pi": "made-up-pi",
        "txtAirPlay": _txt(acl="0", deviceid="AA:BB:CC:DD:EE:01", features="0x4A7FDFD5,0x3C177FDE",
                           flags="0x18644", model="AppleTV14,1", osvers="27.3", srcvers="1015.8.1"),
    }
    info.update(overrides)
    return {k: v for k, v in info.items() if v is not None}


# The receiver commands a real Apple TV sent in each 5 s reading during two 50 s relay freezes, in arrival order.
FREEZE_BATCHES = [
    [("notification", "playbackLikelyToKeepUp"), ("notification", "playbackBufferEmpty"), ("playbackState", "loading")],
    [("notification", "playbackBufferEmpty")],
    [("notification", "timeJumped"), ("notification", "playbackLikelyToKeepUp"), ("playbackState", "playing")],
]


class ReceiverStateTest(unittest.TestCase):
    def _feed(self, watch, batch):
        token = airplay.WATCH.set(watch)
        try:
            player = _player()
        finally:
            airplay.WATCH.reset(token)
        for kind, name in batch:
            player._handle_command({"type": kind, "name": name})

    def test_freeze_sequence_reads_buffering_until_playing(self):
        watch = airplay.Watch()
        self._feed(watch, [("playbackState", "playing")])
        seen = []
        for batch in FREEZE_BATCHES:
            self._feed(watch, batch)
            watch.take_events()
            seen.append(watch.receiver)
        self.assertEqual(seen, ["buffering", "buffering", "playing"])

    def test_keep_up_then_buffer_empty_then_loading_ends_as_buffering(self):
        watch = airplay.Watch()
        self._feed(watch, FREEZE_BATCHES[0])
        self.assertEqual(watch.receiver, "buffering")
        self.assertEqual(watch.take_events(), ("notification:playbackLikelyToKeepUp",
                                               "notification:playbackBufferEmpty", "playbackState:loading"))

    def test_likely_to_keep_up_alone_does_not_clear_buffering(self):
        watch = airplay.Watch()
        self._feed(watch, [("playbackState", "loading"), ("notification", "playbackLikelyToKeepUp")])
        self.assertEqual(watch.receiver, "buffering")


class CloseHookTest(unittest.TestCase):
    def _player_in(self, watch):
        token = airplay.WATCH.set(watch)
        try:
            return _player()
        finally:
            airplay.WATCH.reset(token)

    def test_clean_close_is_recorded_and_pyatv_still_sees_it(self):
        watch = airplay.Watch()
        player = self._player_in(watch)
        player.rtsp.connection.connection_lost(None)
        self.assertEqual((watch.closed, watch.close_error), (True, None))
        self.assertEqual(player.rtsp.connection.lost, [None])

    def test_error_close_keeps_only_the_class_name(self):
        watch = airplay.Watch()
        player = self._player_in(watch)
        error = ConnectionResetError("peer said " + PLAYLIST)
        player.rtsp.connection.connection_lost(error)
        self.assertEqual((watch.closed, watch.close_error), (True, "ConnectionResetError"))
        self.assertEqual(player.rtsp.connection.lost, [error])

    def test_real_connection_class_has_the_hooked_method(self):
        from pyatv.support.http import HttpConnection
        self.assertTrue(callable(HttpConnection.connection_lost))


class InfoTest(unittest.IsolatedAsyncioTestCase):
    def test_txt_record_gives_the_scan_properties(self):
        props = airplay.properties_from_info(info_plist())
        self.assertEqual(props["features"], "0x4A7FDFD5,0x3C177FDE")
        self.assertEqual((props["model"], props["osvers"], props["deviceid"]),
                         ("AppleTV14,1", "27.3", "AA:BB:CC:DD:EE:01"))

    def test_top_level_keys_fill_in_without_a_txt_record(self):
        props = airplay.properties_from_info(info_plist(txtAirPlay=None))
        self.assertEqual(props, {"features": "0x4A7FDFD5,0x3C177FDE", "flags": "0x18644", "model": "AppleTV14,1",
                                 "deviceid": "AA:BB:CC:DD:EE:01", "srcvers": "1015.8.1"})
        self.assertEqual(int(parse_features(props["features"])), FEATURES)

    def test_unusable_info_is_none(self):
        for info in (None, b"junk", {}, info_plist(txtAirPlay=b"\xff", features="0x1"),
                     info_plist(txtAirPlay=None, features=-1)):
            with self.subTest(info=info):
                self.assertIsNone(airplay.properties_from_info(info))

    async def test_built_config_gets_the_same_pyatv_decisions_as_a_scan(self):
        from pyatv.auth.hap_pairing import HapCredentials
        from pyatv.const import PairingRequirement, Protocol
        from pyatv.protocols.airplay import utils
        from pyatv.settings import AirPlayVersion

        async def no_scan(*args, **kwargs):
            raise AssertionError("scan must be skipped")

        with unittest.mock.patch("pyatv.scan", no_scan), \
             unittest.mock.patch.object(airplay, "fetch_info", unittest.mock.AsyncMock(return_value=info_plist())):
            conf = await airplay.config("192.0.2.30", scan=False)
        service = conf.get_service(Protocol.AirPlay)
        self.assertEqual((service.port, conf.identifier), (7000, "AA:BB:CC:DD:EE:01"))
        self.assertEqual(utils.get_protocol_version(service, AirPlayVersion.Auto), utils.AirPlayMajorVersion.AirPlayV2)
        self.assertTrue(pyatv_airplay._video_v2_only(service))
        hap = HapCredentials(b"a" * 32, b"b" * 32, b"c", b"d")
        self.assertTrue(utils.is_remote_control_supported(service, hap))  # MRP tunnel: model and osvers
        self.assertIs(utils.get_pairing_requirement(service), PairingRequirement.Mandatory)

    async def test_scan_that_finds_nothing_falls_back_to_info(self):
        scan = unittest.mock.AsyncMock(return_value=[])
        with unittest.mock.patch("pyatv.scan", scan), \
             unittest.mock.patch.object(airplay, "fetch_info", unittest.mock.AsyncMock(return_value=info_plist())):
            conf = await airplay.config("192.0.2.30")
        scan.assert_awaited_once()
        self.assertEqual(conf.identifier, "AA:BB:CC:DD:EE:01")

    async def test_scan_result_is_used_without_info(self):
        found = SimpleNamespace(identifier="scanned")
        fetch = unittest.mock.AsyncMock()
        with unittest.mock.patch("pyatv.scan", unittest.mock.AsyncMock(return_value=[found])), \
             unittest.mock.patch.object(airplay, "fetch_info", fetch):
            self.assertIs(await airplay.config("192.0.2.30"), found)
        fetch.assert_not_awaited()

    async def test_no_scan_and_no_info_is_none(self):
        with unittest.mock.patch("pyatv.scan", unittest.mock.AsyncMock(return_value=[])), \
             unittest.mock.patch.object(airplay, "fetch_info", unittest.mock.AsyncMock(return_value=None)):
            self.assertIsNone(await airplay.config("192.0.2.30"))

    async def test_fetch_info_reads_the_plist_with_an_airplay_user_agent(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        import plistlib
        seen, current = [], ["ok"]

        async def info(request):
            seen.append(request.headers.get("User-Agent", ""))
            mode = current[0]
            if mode == "ok":
                return web.Response(body=plistlib.dumps(info_plist(), fmt=plistlib.FMT_BINARY))
            if mode == "forbidden":
                return web.Response(status=403)
            return web.Response(body=b"not a plist")

        app = web.Application()
        app.router.add_get("/info", info)
        async with TestServer(app, host="127.0.0.1") as server:
            for mode, expect_dict in (("ok", True), ("forbidden", False), ("garbage", False)):
                with self.subTest(mode=mode):
                    current[0] = mode
                    got = await airplay.fetch_info("127.0.0.1", server.port)
                    self.assertEqual(isinstance(got, dict), expect_dict)
            port = server.port
        self.assertTrue(all(ua.startswith("AirPlay/") for ua in seen))
        self.assertIsNone(await airplay.fetch_info("127.0.0.1", port))  # nothing listens any more
