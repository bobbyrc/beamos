"""The dev harness's scenarios and the devices they use."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from beamos_web.tv import TvState
from tests.devserver import FIND_SCENARIOS, FIND_TVS, GUEST_ROOM, SCENARIOS, TVS, RokuStopTv, dev_hooks
from tests.fakes import FakeTv


class ScenarioTest(unittest.TestCase):
    def test_saved_fire_tv_and_fire_scenarios(self) -> None:
        den = next(tv for tv in TVS if tv.id == "den")
        self.assertEqual((den.kind, den.host, den.identifier, den.credentials), ("firetv", "192.0.2.13", "", ""))
        for name in ("fire_timeout", "fire_refused", "fire_once", "fire_waiting", "fire_needs_pairing"):
            self.assertIn(name, SCENARIOS)

    def test_roku_scenarios_and_saved_roku(self) -> None:
        basement = next(tv for tv in TVS if tv.id == "basement")
        self.assertEqual((basement.kind, basement.airplay_credentials), ("roku", "ap-ba"))
        for name in ("roku_asleep", "roku_needs_pairing"):
            self.assertIn(name, SCENARIOS)

    def test_roku_stop_reports_the_left_open_roku_only(self) -> None:
        self.assertIn("roku_stop", SCENARIOS)
        basement = next(tv for tv in TVS if tv.id == "basement")
        self.assertIs(asyncio.run(RokuStopTv([TvState.IDLE]).end(basement)), True)
        self.assertIsNone(asyncio.run(FakeTv([TvState.IDLE]).end(basement)))

    def test_find_scenarios_and_their_devices(self) -> None:
        for name in FIND_SCENARIOS:
            self.assertIn(name, SCENARIOS)
        self.assertTrue(all(tv.host.startswith("192.168.1.") for tv in FIND_TVS))
        self.assertEqual(len(GUEST_ROOM), 40)


if __name__ == "__main__":
    unittest.main()


class DevHooksTest(unittest.TestCase):
    def test_hooks_come_from_plugin_dev_files(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            tests_dir = Path(root, "demo", "web", "tests")
            tests_dir.mkdir(parents=True)
            Path(tests_dir, "dev.py").write_text(
                'RelayMixin = object\nSCENARIOS = ("demo_scenario",)\n\n\ndef prepare(relay, scenario):\n    pass\n',
                encoding="utf-8")
            hooks = dev_hooks(Path(root))
            self.assertEqual([hook.SCENARIOS for hook in hooks], [("demo_scenario",)])
        self.assertEqual(dev_hooks(None), [])
