"""Offline tests for beamos_web.diagnose."""

import contextlib
import io
import unittest
from types import SimpleNamespace

from beamos_web import diagnose
from beamos_web.tv import TvNeedsPairing, TvState, TvUnreachable

HOST = "192.0.2.10"
CREDENTIALS = "CRED-SECRET-VALUE"
AIRPLAY_CREDENTIALS = "AIRPLAY-SECRET-VALUE"
TV = SimpleNamespace(
    id="living-room", name="Living Room", host=HOST, identifier="ID-1", credentials=CREDENTIALS,
    airplay_credentials=AIRPLAY_CREDENTIALS, companion_port=None, kind="appletv",
)
PLAYLIST = "http://192.0.2.1:18763/" + "ab" * 32 + "/live.m3u8"


class DiagnoseTest(unittest.IsolatedAsyncioTestCase):
    def _factory(self, check=None, error=None):
        calls = []

        class FakeController:
            def __init__(self, flag_wait):
                self.flag_wait = flag_wait

            async def check(self, tv):
                calls.append("check")
                if error is not None:
                    raise error
                return check

            async def wake(self, tv):
                calls.append("wake")

            async def launch_if_idle(self, tv, url):
                calls.append("launch_if_idle")

        return FakeController, calls

    async def _run(self, factory, wait=0.5):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = await diagnose.run(TV, wait, controller_factory=factory)
        return code, out.getvalue()

    async def test_idle_flags_zero(self):
        from beamos_web.tv import TvCheck

        factory, calls = self._factory(check=TvCheck(TvState.IDLE, "on", 0))
        code, text = await self._run(factory)
        self.assertEqual(code, 0)
        self.assertIn("classified: idle", text)
        self.assertIn("flags: 0x0 (none)", text)
        self.assertEqual(calls, ["check"])

    async def test_no_event_prints_explanation(self):
        from beamos_web.tv import TvCheck

        factory, calls = self._factory(check=TvCheck(TvState.UNKNOWN, "on", None))
        code, text = await self._run(factory)
        self.assertEqual(code, 0)
        self.assertIn("not received within 0.5 s", text)
        self.assertIn("No flags event arrived: an awake TV will be refused", text)
        self.assertNotIn("flags: 0x", text)
        self.assertNotIn("wake", calls)
        self.assertNotIn("launch_if_idle", calls)

    async def test_unreachable_returns_2(self):
        factory, calls = self._factory(error=TvUnreachable("connect failed"))
        code, text = await self._run(factory)
        self.assertEqual(code, 2)
        self.assertIn("connected: no (connect failed)", text)
        self.assertEqual(calls, ["check"])

    async def test_chromecast_idle_prints_kind_and_classified(self):
        from beamos_web.tv import TvCheck

        class FakeChromecast:
            def __init__(self):
                self.checked = []

            async def check(self, tv):
                self.checked.append(tv.kind)
                return TvCheck(TvState.IDLE, "on", None)

        fake = FakeChromecast()
        chromecast_tv = SimpleNamespace(**{**vars(TV), "kind": "chromecast"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = await diagnose.run(chromecast_tv, 0.5, controller_factory=lambda: fake)
        text = out.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("kind: chromecast", text)
        self.assertIn("classified: idle", text)
        self.assertNotIn("flags", text)
        self.assertEqual(fake.checked, ["chromecast"])

    async def test_firetv_prints_kind_and_classified(self):
        from beamos_web.tv import TvCheck

        class FakeFireTv:
            async def check(self, tv):
                return TvCheck(TvState.IDLE, "on", None)

        fire_tv = SimpleNamespace(**{**vars(TV), "kind": "firetv"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = await diagnose.run(fire_tv, 0.5, controller_factory=FakeFireTv)
        self.assertEqual(code, 0)
        self.assertIn("kind: firetv", out.getvalue())
        self.assertIn("classified: idle", out.getvalue())

    async def test_firetv_that_needs_pairing_says_so_and_returns_2(self):
        class FakeFireTv:
            async def check(self, tv):
                raise TvNeedsPairing("The TV no longer accepts our key.")

        fire_tv = SimpleNamespace(**{**vars(TV), "kind": "firetv"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = await diagnose.run(fire_tv, 0.5, controller_factory=FakeFireTv)
        self.assertEqual(code, 2)
        self.assertIn("needs pairing", out.getvalue())
        self.assertNotIn("connected: no", out.getvalue())


class RokuDiagnoseTest(unittest.IsolatedAsyncioTestCase):
    async def test_roku_prints_kind_and_classified(self):
        from beamos_web.tv import TvCheck

        class FakeRoku:
            async def check(self, tv):
                return TvCheck(TvState.IDLE, "on", None)

        roku_tv = SimpleNamespace(**{**vars(TV), "kind": "roku"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = await diagnose.run(roku_tv, 0.5, controller_factory=FakeRoku)
        text = out.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("kind: roku", text)
        self.assertIn("classified: idle", text)
        self.assertNotIn("flags", text)


if __name__ == "__main__":
    unittest.main()
