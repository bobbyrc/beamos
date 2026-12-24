"""Pairing command, with pyatv's scan and pair replaced by synthetic stand-ins."""

import asyncio
import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pyatv.const import Protocol

from beamos_web import pair
from beamos_web.devices import pairing
from beamos_web.tv import PairError
from tests.test_airplay import info_plist

SECRET = "CREDS-SHOULD-NEVER-APPEAR"
AIRPLAY_SECRET = "AIRPLAY-CREDS-SHOULD-NEVER-APPEAR"
PIN = "4821"
OTHER = {"id": "office", "name": "Alex’s Office", "host": "192.0.2.11",
         "identifier": "id-office", "credentials": "OFFICE-CREDS"}
COMPANION_PROMPT = "Companion PIN shown on the TV: "
AIRPLAY_PROMPT = "AirPlay PIN shown on the TV: "


class FakeHandler:
    def __init__(self, secret=SECRET, paired=True, finish_raises=False):
        self.secret, self.paired, self.finish_raises = secret, paired, finish_raises
        self.got_pin, self.closed = None, False
        self.service = SimpleNamespace(credentials=None)

    async def begin(self):
        pass

    def pin(self, value):
        self.got_pin = value

    async def finish(self):
        if self.finish_raises:
            raise RuntimeError(f"device said {self.secret}")
        if self.paired:
            self.service.credentials = self.secret

    @property
    def has_paired(self):
        return self.paired

    async def close(self):
        self.closed = True


class PairTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.file = Path(self.dir.name) / "tvs.json"
        self.handlers = {Protocol.Companion: FakeHandler(), Protocol.AirPlay: FakeHandler(AIRPLAY_SECRET)}
        self.handler = self.handlers[Protocol.Companion]
        self.airplay_handler = self.handlers[Protocol.AirPlay]
        self.scan = mock.AsyncMock(return_value=[SimpleNamespace(identifier="id-living")])
        self.pair = mock.AsyncMock(side_effect=lambda conf, proto, loop: self.handlers[proto])
        self.prompts = []
        for target, value in (("pyatv.scan", self.scan), ("pyatv.pair", self.pair)):
            patcher = mock.patch(f"beamos_web.devices.pairing.{target}", value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.fetch = mock.AsyncMock(return_value=None)  # no test reaches a real TV's /info
        patcher = mock.patch("beamos_web.devices.airplay.fetch_info", self.fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_pair(self, *, tv_id="living-room", host="192.0.2.10", pin=PIN):
        out, err = io.StringIO(), io.StringIO()

        def read_pin(prompt):
            self.prompts.append(prompt)
            return pin

        argv = ["--id", tv_id, "--name", "Living Room", "--host", host, "--file", str(self.file)]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pair.main(argv, read_pin=read_pin)
        printed = out.getvalue() + err.getvalue()
        for secret in (SECRET, AIRPLAY_SECRET, PIN):
            self.assertNotIn(secret, printed)
        return code, printed

    def write_existing(self, tvs):
        self.file.write_text(json.dumps(tvs), encoding="utf-8")
        os.chmod(self.file, 0o600)
        return self.file.read_bytes()

    def test_first_pairing_pairs_both_protocols_and_creates_private_file(self):
        code, printed = self.run_pair()
        self.assertEqual(code, 0)
        self.assertIn("credentials were not shown", printed)
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        tvs = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual(tvs, [{"id": "living-room", "name": "Living Room", "host": "192.0.2.10",
                                "identifier": "id-living", "credentials": SECRET,
                                "airplay_credentials": AIRPLAY_SECRET}])
        self.assertEqual(self.prompts, [COMPANION_PROMPT, AIRPLAY_PROMPT])
        self.assertEqual(self.handler.got_pin, int(PIN))
        self.assertEqual(self.airplay_handler.got_pin, int(PIN))
        self.assertTrue(self.handler.closed)
        self.assertTrue(self.airplay_handler.closed)
        self.assertEqual([p.name for p in Path(self.dir.name).iterdir()], ["tvs.json"])

    def test_adds_to_existing_file_and_keeps_other_tvs(self):
        self.write_existing([OTHER])
        self.assertEqual(self.run_pair()[0], 0)
        tvs = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual(tvs[0], OTHER)
        self.assertEqual(tvs[1]["id"], "living-room")

    def test_second_pairing_replaces_only_that_tv(self):
        old = dict(OTHER, id="living-room", name="Living Room", host="192.0.2.10", credentials="OLD",
                   airplay_credentials="OLD-AIR")
        self.write_existing([OTHER, old])
        self.assertEqual(self.run_pair()[0], 0)
        tvs = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual(len(tvs), 2)
        self.assertEqual(tvs[0], OTHER)
        self.assertEqual((tvs[1]["credentials"], tvs[1]["airplay_credentials"]), (SECRET, AIRPLAY_SECRET))

    def test_repairing_keeps_companion_port_only_at_the_same_host(self):
        office = dict(OTHER, companion_port=49153)
        old = dict(OTHER, id="living-room", name="Living Room", host="192.0.2.10", companion_port=49154,
                   airplay_credentials="OLD-AIR")
        for host, expected in (("192.0.2.10", 49154), ("192.0.2.12", None)):
            with self.subTest(host=host):
                self.write_existing([office, old])
                self.assertEqual(self.run_pair(host=host)[0], 0)
                tvs = json.loads(self.file.read_text(encoding="utf-8"))
                self.assertEqual(tvs[0], office)
                self.assertEqual(tvs[1]["credentials"], SECRET)
                self.assertEqual(tvs[1].get("companion_port"), expected)

    def test_tv_paired_for_control_only_asks_just_the_airplay_pin(self):
        old = dict(OTHER, id="living-room", name="Old name", host="192.0.2.10", credentials="OLD",
                   companion_port=49154)
        self.write_existing([OTHER, old])
        code, printed = self.run_pair()
        self.assertEqual(code, 0)
        self.assertEqual(self.prompts, [AIRPLAY_PROMPT])
        self.pair.assert_awaited_once()
        self.assertIs(self.pair.await_args.args[1], Protocol.AirPlay)
        tvs = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual(tvs[1], dict(old, name="Living Room", airplay_credentials=AIRPLAY_SECRET))
        self.assertEqual(tvs[1]["credentials"], "OLD")
        self.assertIn("credentials were not shown", printed)

    def test_companion_port_tv_gets_airplay_without_discovery(self):
        old = dict(OTHER, id="living-room", name="Living Room", host="192.0.2.10", credentials="OLD",
                   companion_port=49154)
        self.write_existing([OTHER, old])
        self.scan.return_value = []  # another network segment: a scan finds nothing
        self.fetch.return_value = info_plist()
        code, _ = self.run_pair()
        self.assertEqual(code, 0)
        self.assertEqual(self.prompts, [AIRPLAY_PROMPT])
        conf = self.pair.await_args.args[0]
        self.assertEqual(conf.get_service(Protocol.AirPlay).port, 7000)
        self.fetch.assert_awaited_once_with("192.0.2.10")
        tvs = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual(tvs[1], dict(old, airplay_credentials=AIRPLAY_SECRET))

    def test_airplay_failure_after_companion_keeps_the_companion_entry(self):
        self.airplay_handler.paired = False
        code, printed = self.run_pair()
        self.assertEqual(code, 1)
        self.assertIn("The TV was saved for control only; run pair again to finish AirPlay.", printed)
        tvs = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual(tvs, [{"id": "living-room", "name": "Living Room", "host": "192.0.2.10",
                                "identifier": "id-living", "credentials": SECRET}])
        self.assertEqual([p.name for p in Path(self.dir.name).iterdir()], ["tvs.json"])

    def test_airplay_failure_when_only_airplay_is_missing_leaves_file_unchanged(self):
        old = dict(OTHER, id="living-room", name="Living Room", host="192.0.2.10", credentials="OLD")
        before = self.write_existing([OTHER, old])
        self.airplay_handler.paired = False
        code, printed = self.run_pair()
        self.assertEqual(code, 1)
        self.assertNotIn("saved for control only", printed)
        self.assertEqual(self.file.read_bytes(), before)

    def assert_unchanged_after_failure(self, before, **kwargs):
        code, printed = self.run_pair(**kwargs)
        self.assertEqual(code, 1)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual([p.name for p in Path(self.dir.name).iterdir()], ["tvs.json"])
        return printed

    def test_rejected_pairing_leaves_file_unchanged(self):
        before = self.write_existing([OTHER])
        self.handler.paired = False
        self.assertIn("not accepted", self.assert_unchanged_after_failure(before))
        self.assertTrue(self.handler.closed)

    def test_pairing_error_does_not_leak_its_text(self):
        before = self.write_existing([OTHER])
        self.handler.finish_raises = True
        self.assert_unchanged_after_failure(before)  # run_pair already asserts the secrets are absent

    def test_no_device_leaves_file_unchanged(self):
        before = self.write_existing([OTHER])
        self.scan.return_value = []
        self.assert_unchanged_after_failure(before)
        self.pair.assert_not_awaited()

    def test_bad_pin_leaves_file_unchanged(self):
        before = self.write_existing([OTHER])
        self.assertIn("4 digits", self.assert_unchanged_after_failure(before, pin="12ab"))

    def test_duplicate_host_is_refused_before_contacting_the_tv(self):
        before = self.write_existing([OTHER])
        self.assert_unchanged_after_failure(before, host=OTHER["host"])
        self.scan.assert_not_awaited()

    def test_invalid_existing_file_is_left_alone(self):
        self.file.write_text("not json", encoding="utf-8")
        before = self.file.read_bytes()
        self.assertIn("left unchanged", self.assert_unchanged_after_failure(before))
        self.scan.assert_not_awaited()

    def test_failed_write_keeps_old_file(self):
        before = self.write_existing([OTHER])
        with mock.patch("beamos_web.pair.os.replace", side_effect=OSError("disk full")):
            self.assertIn("left unchanged", self.assert_unchanged_after_failure(before))


class PairingSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.handler = FakeHandler()
        self.scan = mock.AsyncMock(return_value=[SimpleNamespace(identifier="id-living")])
        self.pair = mock.AsyncMock(return_value=self.handler)
        for target, value in (("pyatv.scan", self.scan), ("pyatv.pair", self.pair)):
            patcher = mock.patch(f"beamos_web.devices.pairing.{target}", value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.fetch = mock.AsyncMock(return_value=None)  # no test reaches a real TV's /info
        patcher = mock.patch("beamos_web.devices.airplay.fetch_info", self.fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_finish_returns_credentials_and_close_closes_handler(self):
        session = await pairing.begin("192.0.2.10")
        self.assertEqual(session.identifier, "id-living")
        self.assertEqual(await session.finish("4821"), SECRET)
        self.assertEqual(self.handler.got_pin, 4821)
        await session.close()
        await session.close()
        self.assertTrue(self.handler.closed)

    async def test_begin_airplay_scans_and_pairs_over_airplay(self):
        await pairing.begin("192.0.2.10", "airplay")
        self.assertIs(self.scan.await_args.kwargs["protocol"], Protocol.AirPlay)
        self.assertIs(self.pair.await_args.args[1], Protocol.AirPlay)

    async def test_begin_airplay_falls_back_to_info_when_the_scan_finds_nothing(self):
        self.scan.return_value = []
        self.fetch.return_value = info_plist()
        session = await pairing.begin("192.0.2.10", "airplay")
        conf = self.pair.await_args.args[0]
        self.assertEqual((conf.get_service(Protocol.AirPlay).port, session.identifier), (7000, "AA:BB:CC:DD:EE:01"))

    async def test_begin_airplay_with_no_scan_and_no_info_is_a_clear_error(self):
        self.scan.return_value = []
        with self.assertRaises(PairError) as ctx:
            await pairing.begin("192.0.2.10", "airplay")
        self.assertEqual(str(ctx.exception), "No Apple TV answered at that address.")
        self.pair.assert_not_awaited()

    async def test_begin_defaults_to_companion(self):
        await pairing.begin("192.0.2.10")
        self.assertIs(self.scan.await_args.kwargs["protocol"], Protocol.Companion)
        self.assertIs(self.pair.await_args.args[1], Protocol.Companion)

    async def test_bad_pin_is_refused_without_sending_it(self):
        session = await pairing.begin("192.0.2.10")
        with self.assertRaises(PairError) as ctx:
            await session.finish("12a4")
        self.assertEqual(str(ctx.exception), "The PIN is the 4 digits shown on the TV.")
        self.assertIsNone(self.handler.got_pin)

    async def test_finish_failure_hides_device_text(self):
        self.handler.finish_raises = True
        session = await pairing.begin("192.0.2.10")
        with self.assertRaises(PairError) as ctx:
            await session.finish("4821")
        self.assertEqual(str(ctx.exception), "Pairing failed.")
        self.assertNotIn(SECRET, str(ctx.exception))

    async def test_begin_failure_closes_handler_and_raises_pair_error(self):
        class BeginFails(FakeHandler):
            async def begin(self):
                raise RuntimeError(f"device said {SECRET}")

        handler = BeginFails()
        self.pair.return_value = handler
        with self.assertRaises(PairError) as ctx:
            await pairing.begin("192.0.2.10")
        self.assertEqual(str(ctx.exception), "Pairing failed.")
        self.assertTrue(handler.closed)

    async def test_cancelled_begin_closes_handler_and_propagates(self):
        class BeginCancelled(FakeHandler):
            async def begin(self):
                raise asyncio.CancelledError()

        handler = BeginCancelled()
        self.pair.return_value = handler
        with self.assertRaises(asyncio.CancelledError):
            await pairing.begin("192.0.2.10")
        self.assertTrue(handler.closed)


if __name__ == "__main__":
    unittest.main()
