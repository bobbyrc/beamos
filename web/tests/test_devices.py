"""Offline tests for beamos_web.devices: which controller each TV goes to, and the registry."""

import ast
import dataclasses
import importlib
import inspect
import pkgutil
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from beamos_web import app, cast, devices
from beamos_web.auth import hash_password
from beamos_web.config import parse_tvs, tvs_to_json
from beamos_web.devices import RoutingController, base
from beamos_web.state import TVS_FILE, SavedState
from beamos_web.tv import Playback, TvConfig, TvNeedsPairing, TvUnreachable

HOST = "192.0.2.10"
CREDENTIALS = "CRED-SECRET-VALUE"
AIRPLAY_CREDENTIALS = "AIRPLAY-SECRET-VALUE"
TV = SimpleNamespace(
    id="living-room", name="Living Room", host=HOST, identifier="ID-1", credentials=CREDENTIALS,
    airplay_credentials=AIRPLAY_CREDENTIALS, companion_port=None, kind="appletv",
)
PLAYLIST = "http://192.0.2.1:18763/" + "ab" * 32 + "/live.m3u8"


class RoutingControllerTest(unittest.IsolatedAsyncioTestCase):
    async def test_pairing_and_close_go_to_the_appletv_controller(self):
        sentinel = object()
        appletv = SimpleNamespace(start_pairing=AsyncMock(return_value=sentinel), close=AsyncMock())
        chromecast = SimpleNamespace(start_pairing=AsyncMock(), close=AsyncMock())
        router = RoutingController(appletv=appletv, chromecast=chromecast)
        self.assertIs(await router.start_pairing(HOST, "airplay"), sentinel)
        appletv.start_pairing.assert_awaited_once_with(HOST, "airplay")
        await router.close()
        appletv.close.assert_awaited_once_with()
        chromecast.start_pairing.assert_not_awaited()
        chromecast.close.assert_not_awaited()

    async def test_playback_and_replay_route_by_kind(self):
        appletv = SimpleNamespace(
            playback=AsyncMock(return_value=Playback("paused")), replay=AsyncMock(), close=AsyncMock()
        )
        chromecast = SimpleNamespace(
            playback=AsyncMock(return_value=Playback("stopped")), replay=AsyncMock(), close=AsyncMock()
        )
        router = RoutingController(appletv=appletv, chromecast=chromecast)
        cast_tv = SimpleNamespace(**{**vars(TV), "kind": "chromecast"})

        self.assertEqual(await router.playback(TV, PLAYLIST), Playback("paused"))
        appletv.playback.assert_awaited_once_with(TV, PLAYLIST)
        chromecast.playback.assert_not_awaited()

        self.assertEqual(await router.playback(cast_tv, PLAYLIST), Playback("stopped"))
        chromecast.playback.assert_awaited_once_with(cast_tv, PLAYLIST)
        appletv.playback.assert_awaited_once()

        await router.replay(cast_tv, PLAYLIST)
        chromecast.replay.assert_awaited_once_with(cast_tv, PLAYLIST)
        appletv.replay.assert_not_awaited()

        await router.replay(TV, PLAYLIST)
        appletv.replay.assert_awaited_once_with(TV, PLAYLIST)
        chromecast.replay.assert_awaited_once()


class FireTvRoutingTest(unittest.IsolatedAsyncioTestCase):
    def _controllers(self):
        def fake(**extra):
            return SimpleNamespace(check=AsyncMock(return_value="check"), wake=AsyncMock(),
                                   launch_if_idle=AsyncMock(return_value="launch"), home=AsyncMock(),
                                   end=AsyncMock(), playback=AsyncMock(return_value="playback"),
                                   replay=AsyncMock(), start_pairing=AsyncMock(return_value="pairing"),
                                   close=AsyncMock(), **extra)

        appletv, chromecast, firetv = fake(), fake(), fake(use_relay=MagicMock(), needs_pairing=MagicMock(
            return_value=True))
        fire_tv = SimpleNamespace(**{**vars(TV), "kind": "firetv"})
        return appletv, chromecast, firetv, fire_tv

    async def test_every_method_goes_to_the_firetv_controller(self):
        appletv, chromecast, firetv, fire_tv = self._controllers()
        router = RoutingController(appletv=appletv, chromecast=chromecast, firetv=firetv)
        self.assertEqual(await router.check(fire_tv), "check")
        await router.wake(fire_tv)
        self.assertEqual(await router.launch_if_idle(fire_tv, PLAYLIST), "launch")
        await router.home(fire_tv)
        await router.end(fire_tv)
        self.assertEqual(await router.playback(fire_tv, PLAYLIST), "playback")
        await router.replay(fire_tv, PLAYLIST)
        firetv.check.assert_awaited_once_with(fire_tv)
        firetv.wake.assert_awaited_once_with(fire_tv)
        firetv.launch_if_idle.assert_awaited_once_with(fire_tv, PLAYLIST)
        firetv.home.assert_awaited_once_with(fire_tv)
        firetv.end.assert_awaited_once_with(fire_tv)
        firetv.playback.assert_awaited_once_with(fire_tv, PLAYLIST)
        firetv.replay.assert_awaited_once_with(fire_tv, PLAYLIST)
        for other in (appletv, chromecast):
            for method in ("check", "wake", "launch_if_idle", "home", "end", "playback", "replay"):
                getattr(other, method).assert_not_awaited()

    async def test_adb_pairing_goes_to_firetv_and_other_protocols_stay_on_appletv(self):
        appletv, chromecast, firetv, _ = self._controllers()
        router = RoutingController(appletv=appletv, chromecast=chromecast, firetv=firetv)
        self.assertEqual(await router.start_pairing(HOST, "adb"), "pairing")
        firetv.start_pairing.assert_awaited_once_with(HOST, "adb")
        self.assertEqual(await router.start_pairing(HOST, "companion"), "pairing")
        appletv.start_pairing.assert_awaited_once_with(HOST, "companion")
        firetv.start_pairing.assert_awaited_once()

    async def test_relay_needs_pairing_and_close_forward_to_firetv(self):
        appletv, chromecast, firetv, fire_tv = self._controllers()
        router = RoutingController(appletv=appletv, chromecast=chromecast, firetv=firetv)
        current = object()
        router.use_relay(current)
        firetv.use_relay.assert_called_once_with(current)
        self.assertTrue(router.needs_pairing(fire_tv))
        firetv.needs_pairing.assert_called_once_with(fire_tv)
        self.assertFalse(router.needs_pairing(TV))
        self.assertFalse(router.needs_pairing(SimpleNamespace(**{**vars(TV), "kind": "chromecast"})))
        await router.close()
        firetv.close.assert_awaited_once_with()
        appletv.close.assert_awaited_once_with()

    async def test_without_a_firetv_controller_fire_tvs_are_unreachable(self):
        appletv, chromecast, _, fire_tv = self._controllers()
        router = RoutingController(appletv=appletv, chromecast=chromecast)
        with self.assertRaises(TvUnreachable):
            await router.check(fire_tv)
        with self.assertRaises(TvUnreachable):
            await router.start_pairing(HOST, "adb")
        self.assertFalse(router.needs_pairing(fire_tv))
        router.use_relay(object())
        await router.close()
        appletv.close.assert_awaited_once_with()

    async def test_serial_goes_to_firetv_and_is_none_without_one(self):
        appletv, chromecast, firetv, _ = self._controllers()
        firetv.serial = AsyncMock(return_value="SER1")
        self.assertEqual(await RoutingController(appletv=appletv, chromecast=chromecast, firetv=firetv).serial(HOST), "SER1")
        firetv.serial.assert_awaited_once_with(HOST)
        self.assertIsNone(await RoutingController(appletv=appletv, chromecast=chromecast).serial(HOST))

    def test_needs_pairing_is_a_tv_unreachable(self):
        self.assertTrue(issubclass(TvNeedsPairing, TvUnreachable))


class RokuRoutingTest(unittest.IsolatedAsyncioTestCase):
    def _controllers(self):
        def fake():
            return SimpleNamespace(check=AsyncMock(return_value="check"), wake=AsyncMock(),
                                   launch_if_idle=AsyncMock(return_value="launch"), home=AsyncMock(),
                                   end=AsyncMock(), playback=AsyncMock(return_value="playback"),
                                   replay=AsyncMock(), start_pairing=AsyncMock(return_value="pairing"),
                                   close=AsyncMock())

        appletv, chromecast, roku = fake(), fake(), fake()
        return appletv, chromecast, roku, SimpleNamespace(**{**vars(TV), "kind": "roku"})

    async def test_every_method_goes_to_the_roku_controller(self):
        appletv, chromecast, roku, roku_tv = self._controllers()
        router = RoutingController(appletv=appletv, chromecast=chromecast, roku=roku)
        self.assertEqual(await router.check(roku_tv), "check")
        await router.wake(roku_tv)
        self.assertEqual(await router.launch_if_idle(roku_tv, PLAYLIST), "launch")
        await router.home(roku_tv)
        await router.end(roku_tv)
        self.assertEqual(await router.playback(roku_tv, PLAYLIST), "playback")
        await router.replay(roku_tv, PLAYLIST)
        roku.check.assert_awaited_once_with(roku_tv)
        roku.wake.assert_awaited_once_with(roku_tv)
        roku.launch_if_idle.assert_awaited_once_with(roku_tv, PLAYLIST)
        roku.home.assert_awaited_once_with(roku_tv)
        roku.end.assert_awaited_once_with(roku_tv)
        roku.playback.assert_awaited_once_with(roku_tv, PLAYLIST)
        roku.replay.assert_awaited_once_with(roku_tv, PLAYLIST)
        for other in (appletv, chromecast):
            for method in ("check", "wake", "launch_if_idle", "home", "end", "playback", "replay"):
                getattr(other, method).assert_not_awaited()

    async def test_roku_pairing_goes_to_roku_and_close_reaches_it(self):
        appletv, chromecast, roku, _ = self._controllers()
        router = RoutingController(appletv=appletv, chromecast=chromecast, roku=roku)
        self.assertEqual(await router.start_pairing(HOST, "roku"), "pairing")
        roku.start_pairing.assert_awaited_once_with(HOST, "roku")
        appletv.start_pairing.assert_not_awaited()
        await router.close()
        roku.close.assert_awaited_once_with()
        appletv.close.assert_awaited_once_with()

    async def test_without_a_roku_controller_roku_tvs_are_unreachable(self):
        appletv, chromecast, _, roku_tv = self._controllers()
        router = RoutingController(appletv=appletv, chromecast=chromecast)
        with self.assertRaises(TvUnreachable):
            await router.check(roku_tv)
        with self.assertRaises(TvUnreachable):
            await router.start_pairing(HOST, "roku")
        await router.close()
        appletv.close.assert_awaited_once_with()


class RoutingEndTest(unittest.IsolatedAsyncioTestCase):
    async def test_end_passes_the_roku_report_through(self):
        roku_tv = SimpleNamespace(**{**vars(TV), "kind": "roku"})
        appletv = SimpleNamespace(end=AsyncMock(return_value=None), close=AsyncMock())
        chromecast = SimpleNamespace(end=AsyncMock(return_value=None), close=AsyncMock())
        roku = SimpleNamespace(end=AsyncMock(return_value=True), close=AsyncMock())
        router = RoutingController(appletv=appletv, chromecast=chromecast, roku=roku)
        self.assertIs(await router.end(roku_tv), True)
        roku.end.assert_awaited_once_with(roku_tv)
        appletv.end.assert_not_awaited()


DEVICES_DIR = Path(devices.__file__).parent
WEB_DIR = Path(__file__).resolve().parents[1]
APP_MODULES = ("config", "settings", "state", "cast", "finder", "discovery", "diagnose", "app", "__main__")
FORBIDDEN = sorted(f"beamos_web.{name}" for name in APP_MODULES)
HASH = hash_password("correct horse battery")
KIND_METHODS = ("check", "wake", "launch_if_idle", "home", "end", "playback", "replay")
KNOWN_HOOKS = {"use_relay", "restored", "nobody_asks", "needs_pairing", "serial", "identify", "close"}
ALL_KINDS = """[
  {
    "id": "kitchen",
    "name": "Kitchen Caf\u00e9",
    "host": "192.0.2.10",
    "identifier": "FAKE-IDENTIFIER-1",
    "credentials": "FAKE-CREDENTIALS-1",
    "companion_port": 49153,
    "airplay_credentials": "FAKE-AIRPLAY-1"
  },
  {
    "id": "den",
    "name": "Den",
    "host": "192.0.2.11",
    "kind": "chromecast"
  },
  {
    "id": "hall",
    "name": "Hall",
    "host": "192.0.2.12",
    "kind": "firetv"
  },
  {
    "id": "office",
    "name": "Office",
    "host": "192.0.2.13",
    "kind": "roku",
    "airplay_credentials": "FAKE-AIRPLAY-2"
  },
  {
    "id": "bedroom",
    "name": "Bedroom",
    "host": "192.0.2.14",
    "identifier": "FAKE-IDENTIFIER-3",
    "credentials": "FAKE-CREDENTIALS-3"
  },
  {
    "id": "attic",
    "name": "Attic",
    "host": "192.0.2.15",
    "identifier": "FAKE-IDENTIFIER-4",
    "credentials": "FAKE-CREDENTIALS-4",
    "kind": "firetvapp"
  }
]
"""


def _imported_names(tree: ast.AST, package: str):
    """Every module a file imports, at any depth, with relative imports resolved against its package."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts = package.split(".")
            base_name = ".".join(parts[: len(parts) - (node.level - 1)]) if node.level else ""
            module = ".".join(part for part in (base_name, node.module or "") if part)
            yield module
            yield from (f"{module}.{alias.name}" for alias in node.names)


class RegistryTest(unittest.TestCase):
    def test_every_module_with_a_device_is_registered_once(self):
        with_device = {}
        for info in pkgutil.iter_modules(devices.__path__):
            module = importlib.import_module(f"beamos_web.devices.{info.name}")
            if hasattr(module, "DEVICE"):
                with_device[info.name] = module.DEVICE
        self.assertEqual(set(with_device), {type(d).__module__.rsplit(".", 1)[-1] for d in devices.DEVICES})
        for name, device in with_device.items():
            with self.subTest(module=name):
                self.assertEqual(sum(d is device for d in devices.DEVICES), 1)

    def test_kinds_and_labels_are_unique_and_well_formed(self):
        self.assertEqual(len({d.kind for d in devices.DEVICES}), len(devices.DEVICES))
        new = [d for d in devices.DEVICES if d.replaces is None]  # a kind keeps the label of the one that it replaces
        self.assertEqual(len({d.label for d in new}), len(new))
        for device in devices.DEVICES:
            with self.subTest(kind=device.kind):
                self.assertIsNotNone(re.fullmatch(r"[a-z][a-z0-9]*", device.kind))
                self.assertEqual(type(device).__module__.rsplit(".", 1)[-1], device.kind)
                self.assertTrue(device.label.strip())
                if device.replaces is not None:
                    self.assertEqual(devices.find(device.replaces).label, device.label)
                    self.assertTrue(device.pairing)

    def test_required_and_optional_name_tv_config_fields(self):
        fields = {field.name for field in dataclasses.fields(TvConfig)}
        for device in devices.DEVICES:
            with self.subTest(kind=device.kind):
                names = tuple(device.required) + tuple(device.optional)
                self.assertEqual(tuple(device.required[:3]), ("id", "name", "host"))
                self.assertEqual(len(set(names)), len(names))
                self.assertLessEqual(set(names), fields)
                self.assertIn("kind", names)
                if device is not devices.DEFAULT:
                    self.assertIn("kind", device.required)
                self.assertTrue(device.credential is None or device.credential in names)

    def test_each_kind_is_added_by_pairing_or_identify(self):
        protocols = [step.protocol for d in devices.DEVICES for step in d.pairing]
        self.assertEqual(len(set(protocols)), len(protocols))
        for device in devices.DEVICES:
            with self.subTest(kind=device.kind):
                self.assertNotEqual(bool(device.pairing), device.add_timeout is not None)
                if device.add_timeout is not None:
                    self.assertIn("identify", device.hooks)
                own = {step.protocol for step in device.pairing}
                for step in device.pairing:
                    if step.next is not None:
                        self.assertIn(step.next, own)
                    if step.approval:
                        self.assertIsNotNone(step.ttl)
                    else:  # a PIN gives credentials to save
                        self.assertIsNot(type(device).paired, base.Device.paired)

    def test_hooks_and_controller_methods_exist(self):
        owners: dict[str, list[str]] = {}
        for device in devices.DEVICES:
            with self.subTest(kind=device.kind):
                controller_class = type(device.controller(None))
                for hook in device.hooks:
                    self.assertIn(hook, KNOWN_HOOKS)
                    self.assertTrue(callable(getattr(controller_class, hook, None)), hook)
                    if hook in ("serial", "identify"):
                        owners.setdefault(hook, []).append(device.kind)
                methods = KIND_METHODS + (("start_pairing",) if device.pairing else ())
                for method in methods:
                    self.assertTrue(callable(getattr(controller_class, method, None)), method)
        for hook, kinds in owners.items():
            self.assertLessEqual(len(kinds), 1, f"{hook} belongs to {kinds}")

    def test_discovery_surface(self):
        for device in devices.DEVICES:
            with self.subTest(kind=device.kind):
                self.assertTrue(device.ports)
                for port in device.ports:
                    self.assertIs(type(port), int)
                self.assertTrue(inspect.iscoroutinefunction(device.probe))
                self.assertIsNot(type(device).match, base.Device.match)
                self.assertIsNot(type(device).read_id, base.Device.read_id)

    def test_messages_use_known_codes_and_unique_cast_texts(self):
        settings_codes = set(app._SETTINGS_MESSAGES) | {"pairing_not_remembered"}
        seen: dict[str, str] = {}
        for device in devices.DEVICES:
            with self.subTest(kind=device.kind):
                for code in device.messages:
                    self.assertIn(code, settings_codes)
                    if code == "pairing_not_remembered":
                        self.assertTrue(any(step.approval for step in device.pairing))
                for code, text in device.cast_messages.items():
                    self.assertNotIn(code, seen)
                    seen[code] = device.kind
                    self.assertIn(code, cast.MESSAGES)
                    self.assertEqual(cast.MESSAGES[code], text)

    def test_registry_order_kinds_default_and_lookup(self):
        self.assertEqual(tuple(d.kind for d in devices.DEVICES), ("firetvapp", "appletv", "roku", "chromecast", "firetv"))
        self.assertEqual(devices.KINDS, ("appletv", "chromecast", "firetv", "firetvapp", "roku"))
        self.assertEqual(devices.DEFAULT.kind, "appletv")
        for value in (None, 5, [], {}, "nope"):
            self.assertIsNone(devices.find(value))
        self.assertIs(devices.find("appletv").probe, devices.find("roku").probe)


class FourKindsFileTest(unittest.TestCase):
    def test_tvs_file_round_trips_byte_for_byte(self):
        self.assertEqual(tvs_to_json(parse_tvs(ALL_KINDS)), ALL_KINDS)

    def test_saved_state_writes_the_same_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            (state_dir / TVS_FILE).write_bytes(ALL_KINDS.encode("utf-8"))
            state = SavedState(str(state_dir), HASH, ())
            self.assertEqual(state.tvs, parse_tvs(ALL_KINDS))
            state.save_tvs(state.tvs)
            self.assertEqual((state_dir / TVS_FILE).read_bytes(), ALL_KINDS.encode("utf-8"))


class ImportTest(unittest.TestCase):
    def test_importing_devices_loads_no_app_module(self):
        names = ["beamos_web.devices"] + [f"beamos_web.devices.{m.name}"
                                            for m in pkgutil.iter_modules(devices.__path__)]
        code = (f"import importlib, sys\n"
                f"for name in {names!r}:\n    importlib.import_module(name)\n"
                f"print(sorted(set(sys.modules) & set({FORBIDDEN!r})))\n")
        result = subprocess.run([sys.executable, "-c", code], cwd=WEB_DIR, capture_output=True, text=True,
                                check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "[]")

    def test_no_device_module_imports_an_app_module(self):
        for path in sorted(DEVICES_DIR.glob("*.py")):
            with self.subTest(module=path.name):
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                for name in _imported_names(tree, "beamos_web.devices"):
                    self.assertNotIn(name, FORBIDDEN)


if __name__ == "__main__":
    unittest.main()
