"""Offline tests for beamos_web.discovery. Every address is a FakeHome device on 127.0.0.1 through `dial`; anything unmapped is refused, so nothing reaches a real network."""

from __future__ import annotations

import asyncio
import json
import logging
import plistlib
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from beamos_web import discovery
from beamos_web.devices import firetv
from beamos_web.discovery import CONNECT_TIMEOUT, LIMIT, MAX_REPLY, RESERVED, SWEEP_BUDGET, Found, Prober
from tests.fake_adb import FakeAdbd
from tests.fake_devices import FakeHome, http, json_reply, reply

PEM = firetv._new_key_pem()  # RSA 2048 is slow to repeat per test
NET = ["192.0.2.0/24"]  # RFC 5737: a name only, the FakeHome answers for it
PORTS = {7000, 8443, 8008, 5555, 18790}
logging.getLogger("asyncio").setLevel(logging.CRITICAL)  # the connect test drops TLS ports mid-handshake: asyncio logs each one


async def wait_until(pred, timeout: float = 2.0) -> None:
    for _ in range(int(timeout / 0.01)):
        if pred():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.home = FakeHome()
        await self.home.start()
        self.addAsyncCleanup(self.home.stop)

    def prober(self, **kw) -> Prober:
        serial = kw.pop("serial", self.home.serial)
        kw.setdefault("connect_timeout", 0.5)
        kw.setdefault("read_timeout", 1.0)
        prober = Prober(dial=self.home.dial, serial=serial, **kw)
        self.addAsyncCleanup(prober.close)
        return prober

    async def scan(self, prober: Prober | None = None, networks=NET, **kw) -> list[Found]:
        found: list[Found] = []
        await (prober or self.prober()).sweep(networks, found.append, **kw)
        return found


class RokuTests(Base):
    async def test_roku_is_found_with_kind_name_and_lower_case_id(self):
        await self.home.roku("192.0.2.10", name="  Den  ", device_id="AA:BB:CC:00:00:50")
        self.assertEqual(await self.scan(), [
            Found("roku", "192.0.2.10", name="Den", device_id="aa:bb:cc:00:00:50")])

    async def test_roku_with_5555_open_is_never_a_possible_fire_tv(self):
        await self.home.roku("192.0.2.10", device_id="AA:BB:CC:00:00:50")
        await self.home.open_port("192.0.2.10", 5555)
        found = await self.scan()
        self.assertEqual([(f.kind, f.possible) for f in found], [("roku", False)])

    async def test_integrator_only_and_operating_system_only_both_count(self):
        await self.home.airplay("192.0.2.10", {"model": "J102X", "integrator": "Roku", "name": "A"})
        await self.home.airplay("192.0.2.11", {"model": "J102X", "operatingSystem": "RokuOS", "name": "B"})
        self.assertEqual(sorted(f.kind for f in await self.scan()), ["roku", "roku"])

    async def test_read_id_is_roku_only(self):
        await self.home.roku("192.0.2.10", device_id="AA:BB:CC:00:00:50")
        await self.home.apple("192.0.2.11", device_id="AA:BB:CC:00:00:01")
        prober = self.prober()
        self.assertEqual(await prober.read_id("roku", "192.0.2.10"), "aa:bb:cc:00:00:50")
        self.assertIsNone(await prober.read_id("roku", "192.0.2.11"))
        self.assertIsNone(await prober.read_id("appletv", "192.0.2.10"))

    async def test_nameless_roku_is_called_roku(self):
        await self.home.roku("192.0.2.10", name="   ")
        self.assertEqual((await self.scan())[0].name, "Roku")


class KindTests(Base):
    async def test_apple_tv_with_name_and_id(self):
        await self.home.apple("192.0.2.10", name="Living  Room", device_id="AA:BB:CC:00:00:01")
        self.assertEqual(await self.scan(), [
            Found("appletv", "192.0.2.10", name="Living Room", device_id="aa:bb:cc:00:00:01")])

    async def test_apple_tv_without_usable_name_is_named_by_kind(self):
        await self.home.apple("192.0.2.10", name="   ")
        self.assertEqual((await self.scan())[0].name, "Apple TV")

    async def test_chromecast_with_screen(self):
        await self.home.cast("192.0.2.11", name="Bedroom", udn="cast-id-1")
        self.assertEqual(await self.scan(), [
            Found("chromecast", "192.0.2.11", name="Bedroom", device_id="cast-id-1")])

    async def test_chromecast_without_screen_is_not_listed(self):
        await self.home.cast("192.0.2.11", display=False)
        found = await self.scan()
        self.assertEqual([(f.kind, f.listed, f.possible) for f in found], [("chromecast", False, False)])

    async def test_chromecast_seen_only_on_8008_is_possible_without_id(self):
        await self.home.cast("192.0.2.11", name="Hall", tls=False)
        self.assertEqual(await self.scan(), [Found("chromecast", "192.0.2.11", name="Hall", possible=True)])

    async def test_chromecast_8443_without_device_info_is_possible(self):
        await self.home.serve("192.0.2.11", 8443, reply(http(json.dumps({"name": "Den"}).encode())), tls=True)
        self.assertEqual(await self.scan(), [Found("chromecast", "192.0.2.11", name="Den", possible=True)])

    async def test_chromecast_with_unknown_display_is_possible(self):
        info = {"name": "Den", "device_info": {"ssdp_udn": "x-100", "capabilities": {"display_supported": "yes"}}}
        await self.home.serve("192.0.2.11", 8443, reply(http(json.dumps(info).encode())), tls=True)
        self.assertEqual(await self.scan(), [
            Found("chromecast", "192.0.2.11", name="Den", possible=True, device_id="x-100")])

    async def test_cast_with_5555_open_is_only_a_cast(self):
        await self.home.cast("192.0.2.11")
        await self.home.open_port("192.0.2.11", 5555)
        self.assertEqual([f.kind for f in await self.scan()], ["chromecast"])

    async def test_mac_with_5555_open_is_not_listed(self):
        for model in ("Mac14,2", "iMac21,1", "AudioAccessory5,1"):
            with self.subTest(model=model):
                self.home = FakeHome()
                await self.home.start()
                self.addAsyncCleanup(self.home.stop)
                await self.home.apple("192.0.2.12", model=model)
                await self.home.open_port("192.0.2.12", 5555)
                self.assertEqual(await self.scan(), [])

    async def test_unknown_airplay_model_with_5555_open_is_a_possible_fire_tv(self):
        await self.home.apple("192.0.2.13", model="Speaker9,9")
        await self.home.open_port("192.0.2.13", 5555)
        self.assertEqual(await self.scan(), [Found("firetv", "192.0.2.13", name="Fire TV", possible=True)])

    async def test_fire_tv_is_a_possible_fire_tv_without_serial_by_default(self):
        await self.home.open_port("192.0.2.14", 5555)
        self.assertEqual(await self.scan(), [Found("firetv", "192.0.2.14", name="Fire TV", possible=True)])

    async def test_fire_ids_reads_the_serial_as_the_id(self):
        self.home.adb_serials["192.0.2.14"] = "FAKE0001"
        await self.home.open_port("192.0.2.14", 5555)
        self.assertEqual(await self.scan(saved={"firetv"}), [
            Found("firetv", "192.0.2.14", name="Fire TV", possible=True, device_id="fake0001")])

    async def test_serial_is_never_read_without_fire_ids_or_for_a_cast_or_identified_device(self):
        calls: list[str] = []

        async def spy(host: str) -> str | None:
            calls.append(host)
            return "FAKE0001"

        await self.home.open_port("192.0.2.14", 5555)
        await self.home.cast("192.0.2.15")
        await self.home.open_port("192.0.2.15", 5555)
        await self.home.apple("192.0.2.16", model="Mac14,2")
        await self.home.open_port("192.0.2.16", 5555)
        await self.scan(self.prober(serial=spy), saved=())
        self.assertEqual(calls, [])
        await self.scan(self.prober(serial=spy), saved={"firetv"})
        self.assertEqual(calls, ["192.0.2.14"])

    async def test_no_networks_finds_nothing(self):
        self.assertEqual(await self.scan(networks=[]), [])

    async def test_only_the_id_ports_are_ever_dialled(self):
        await self.home.apple("192.0.2.10")
        await self.home.cast("192.0.2.11")
        await self.home.open_port("192.0.2.12", 5555)
        await self.scan()
        self.assertLessEqual({port for _, port in self.home.dialled}, PORTS)


class MalformedReplyTests(Base):
    async def test_garbage_airplay_reply_is_not_an_apple_tv(self):
        await self.home.serve("192.0.2.10", 7000, reply(http(b"not a plist")))
        self.assertEqual(await self.scan(), [])

    async def test_airplay_reply_that_is_not_a_dict_or_has_no_model(self):
        for body in (plistlib.dumps([1, 2]), plistlib.dumps({"name": "x"}), plistlib.dumps({"model": 5})):
            with self.subTest(body=body[:20]):
                self.home = FakeHome()
                await self.home.start()
                self.addAsyncCleanup(self.home.stop)
                await self.home.serve("192.0.2.10", 7000, reply(http(body)))
                self.assertEqual(await self.scan(), [])

    async def test_airplay_with_wrong_field_types_falls_back_to_defaults(self):
        body = plistlib.dumps({"model": "AppleTV3,2", "name": ["x"], "deviceID": {"a": 1}})
        await self.home.serve("192.0.2.10", 7000, reply(http(body)))
        self.assertEqual(await self.scan(), [Found("appletv", "192.0.2.10", name="Apple TV")])

    async def test_garbage_or_non_dict_cast_json_is_not_a_cast(self):
        await self.home.serve("192.0.2.11", 8443, reply(http(b"{nope")), tls=True)
        await self.home.serve("192.0.2.11", 8008, reply(http(b"[1, 2]")))
        self.assertEqual(await self.scan(), [])

    async def test_deeply_nested_json_is_not_a_cast(self):
        await self.home.serve("192.0.2.11", 8008, reply(http(b"[" * 5000 + b"]" * 5000)))
        self.assertEqual(await self.scan(), [])

    async def test_cast_with_wrong_field_types_keeps_the_device(self):
        info = {"name": 5, "device_info": "x"}
        await self.home.serve("192.0.2.11", 8443, reply(http(json.dumps(info).encode())), tls=True)
        await self.home.serve("192.0.2.11", 8008, reply(http(json.dumps({"name": 5}).encode())))
        self.assertEqual(await self.scan(), [Found("chromecast", "192.0.2.11", name="Chromecast", possible=True)])

    async def test_cast_capabilities_and_udn_of_the_wrong_type(self):
        info = {"name": "Den", "device_info": {"ssdp_udn": 5, "capabilities": "yes"}}
        await self.home.serve("192.0.2.11", 8443, reply(http(json.dumps(info).encode())), tls=True)
        self.assertEqual(await self.scan(), [Found("chromecast", "192.0.2.11", name="Den", possible=True)])

    async def test_oversized_reply_is_dropped(self):
        body = plistlib.dumps({"model": "AppleTV3,2", "pad": "x" * (MAX_REPLY + 1000)})
        await self.home.serve("192.0.2.10", 7000, reply(http(body)))
        self.assertEqual(await self.scan(), [])

    async def test_oversized_chunked_reply_is_dropped(self):
        body = plistlib.dumps({"model": "AppleTV3,2", "pad": "x" * (MAX_REPLY + 1000)})
        raw = (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
               + f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n")
        await self.home.serve("192.0.2.10", 7000, reply(raw))
        self.assertEqual(await self.scan(), [])

    async def test_reply_within_the_read_timeout_is_read(self):
        await self.home.apple("192.0.2.10", delay=0.2)
        self.assertEqual(len(await self.scan(self.prober(read_timeout=1.0))), 1)

    async def test_reply_slower_than_the_read_timeout_is_dropped(self):
        await self.home.apple("192.0.2.10", delay=1.0)
        self.assertEqual(await self.scan(self.prober(read_timeout=0.3)), [])

    async def test_redirect_is_not_followed(self):
        hits: list[bytes] = []

        async def target(head: bytes, reader) -> bytes:
            hits.append(head)
            return http(plistlib.dumps({"model": "AppleTV3,2"}))

        loopback = await self.home.serve("192.0.2.77", 7000, target)
        self.home.remove("192.0.2.77")  # reachable only through the Location below
        await self.home.serve("192.0.2.10", 7000, reply(http(b"", "302 Found", f"Location: http://127.0.0.1:{loopback}/info\r\n")))
        self.assertEqual(await self.scan(), [])
        self.assertEqual(hits, [])


class NameAndIdTests(Base):
    async def test_control_and_bidi_characters_are_removed_from_names(self):
        info = {"name": "A\x07B\u202eC\tD\nE"}
        await self.home.serve("192.0.2.11", 8008, json_reply(info))
        self.assertEqual((await self.scan())[0].name, "ABC D E")

    async def test_long_names_are_cut(self):
        await self.home.apple("192.0.2.10", name="x" * 200)
        self.assertEqual(len((await self.scan())[0].name), discovery.NAME_MAX)

    async def test_bad_ids_are_dropped(self):
        for raw in ("bad id!", "unknown", "UNKNOWN", "ab", "a" * 81):
            with self.subTest(raw=raw):
                self.home = FakeHome()
                await self.home.start()
                self.addAsyncCleanup(self.home.stop)
                await self.home.apple("192.0.2.10", device_id=raw)
                self.assertIsNone((await self.scan())[0].device_id)


class LimitTests(Base):
    async def test_never_more_sockets_than_the_limit(self):
        # wall-clock limits off: under CPU load a short connect timeout misses devices, and this test checks the socket cap
        for i in range(1, 31):
            await self.home.apple(f"192.0.2.{i}", delay=0.05)
        with unittest.mock.patch.object(discovery, "SWEEP_BUDGET", 1e6):
            found = await self.scan(self.prober(limit=5, connect_timeout=30, read_timeout=30))
        self.assertEqual(len(found), 30)
        self.assertLessEqual(self.home.peak, 5)
        self.assertGreater(self.home.peak, 1)

    async def test_a_sweep_holding_every_sweep_slot_does_not_block_a_single_read(self):
        async def silent(head: bytes, reader) -> bytes:
            await reader.read()  # AirPlay ports that never answer
            return b""

        for i in range(1, 13):
            await self.home.serve(f"192.0.2.{i}", 7000, silent)
        await self.home.cast("192.0.2.50", udn="cast-id-1")
        prober = self.prober(limit=4, read_timeout=3.0)
        sweep = asyncio.create_task(prober.sweep(["192.0.2.0/28"], lambda found: None))
        await wait_until(lambda: self.home.open_now >= 2)
        async with asyncio.timeout(1):
            self.assertEqual(await prober.read_id("chromecast", "192.0.2.50"), "cast-id-1")
        sweep.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await sweep
        self.assertLessEqual(self.home.peak, 4)

    async def test_connect_timeout_shrinks_so_four_networks_fit_the_budget(self):
        prober = self.prober(connect_timeout=CONNECT_TIMEOUT)
        seen: list[float] = []
        original = prober.open

        async def spy(host: str, port: int, timeout: float) -> bool:
            seen.append(timeout)
            return await original(host, port, timeout)

        prober.open = spy
        await prober.sweep(["192.0.2.0/24"], lambda found: None)
        self.assertEqual(max(seen), CONNECT_TIMEOUT)
        seen.clear()
        await prober.sweep(["192.0.2.0/24", "10.0.0.0/24", "172.16.0.0/24", "192.168.0.0/24"], lambda found: None)
        self.assertAlmostEqual(max(seen), SWEEP_BUDGET * (LIMIT - RESERVED) / (254 * 4 * len(PORTS)))

    async def test_one_failing_host_does_not_end_the_sweep(self):
        await self.home.apple("192.0.2.10")
        await self.home.apple("192.0.2.20")

        def dial(host: str, port: int):
            if host == "192.0.2.5":
                raise RuntimeError("boom")
            return self.home.dial(host, port)

        prober = Prober(dial=dial, connect_timeout=0.5, read_timeout=1.0)
        self.addAsyncCleanup(prober.close)
        found = await self.scan(prober)
        self.assertEqual({f.host for f in found}, {"192.0.2.10", "192.0.2.20"})

    async def test_cancelling_a_sweep_leaves_no_task_and_no_socket(self):
        async def hang(head: bytes, reader) -> bytes:
            await reader.read()  # until the prober drops the connection
            return b""

        await self.home.serve("192.0.2.10", 7000, hang)
        task = asyncio.create_task(self.prober().sweep(NET, lambda found: None))
        await wait_until(lambda: self.home.open_now == 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await wait_until(lambda: self.home.open_now == 0)
        await asyncio.sleep(0)
        # On Windows the fake TV's own server accepts in a task.
        left = [t for t in asyncio.all_tasks() if t.get_coro().__name__ != "accept_coro"]
        self.assertEqual(left, [asyncio.current_task()])


class IdReadTests(Base):
    async def test_read_id_for_each_kind(self):
        await self.home.apple("192.0.2.10", device_id="AA:BB:CC:00:00:01")
        await self.home.cast("192.0.2.11", udn="cast-id-1")
        await self.home.cast("192.0.2.12", tls=False)
        await self.home.open_port("192.0.2.13", 5555)
        self.home.adb_serials["192.0.2.13"] = "FAKE0001"
        prober = self.prober()
        self.assertEqual(await prober.read_id("appletv", "192.0.2.10"), "aa:bb:cc:00:00:01")
        self.assertEqual(await prober.read_id("chromecast", "192.0.2.11"), "cast-id-1")
        self.assertIsNone(await prober.read_id("chromecast", "192.0.2.12"))
        self.assertEqual(await prober.read_id("firetv", "192.0.2.13"), "fake0001")
        self.assertIsNone(await prober.read_id("firetv", "192.0.2.14"))
        self.assertIsNone(await prober.read_id("appletv", "192.0.2.11"))
        self.assertIsNone(await prober.read_id("roku", "192.0.2.10"))

    async def test_read_id_of_a_mac_is_none(self):
        await self.home.apple("192.0.2.10", model="Mac14,2")
        self.assertIsNone(await self.prober().read_id("appletv", "192.0.2.10"))

    async def test_sweep_ids_reports_only_devices_with_an_id(self):
        await self.home.apple("192.0.2.10", device_id="AA:BB:CC:00:00:01")
        await self.home.apple("192.0.2.11", device_id="bad id!")
        await self.home.cast("192.0.2.12", udn="cast-id-1")
        found: list[Found] = []
        await self.prober().sweep_ids("appletv", NET, found.append)
        self.assertEqual(found, [Found("appletv", "192.0.2.10", device_id="aa:bb:cc:00:00:01")])


class EndToEndTests(Base):
    """A sweep with fire_ids through the real ADB client and real packets."""

    async def _adb(self, accept) -> FakeAdbd:
        dev = FakeAdbd(accept=accept, prompt="allow", output="FAKE0001\r\n")
        port = await dev.start()
        self.addAsyncCleanup(dev.stop)
        self.home.map_port("192.0.2.30", 5555, port)
        key_dir = tempfile.TemporaryDirectory()
        self.addCleanup(key_dir.cleanup)
        Path(key_dir.name, firetv.KEY_FILE).write_text(PEM)

        def connect(host, signer, on_prompt, timeout, max_read=None):
            return firetv._adb_connect("127.0.0.1", signer, on_prompt, timeout, port=port, max_read=max_read)

        ctl = firetv.FireTvController(key_dir.name, connect=connect)
        self.addAsyncCleanup(ctl.close)
        self.ctl = ctl
        return dev

    async def test_a_tv_that_refuses_our_key_is_listed_without_an_id_and_gets_no_public_key(self):
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
        dev = await self._adb(other)
        found = await self.scan(self.prober(serial=self.ctl.serial), saved={"firetv"})
        self.assertEqual(found, [Found("firetv", "192.0.2.30", name="Fire TV", possible=True)])
        await asyncio.sleep(0.05)
        self.assertEqual(dev.public_keys, 0)

    async def test_a_tv_that_trusts_our_key_gives_its_serial_as_id(self):
        pub = serialization.load_pem_private_key(PEM.encode(), None).public_key()
        dev = await self._adb(pub)
        found = await self.scan(self.prober(serial=self.ctl.serial), saved={"firetv"})
        self.assertEqual(found, [Found("firetv", "192.0.2.30", name="Fire TV", possible=True, device_id="fake0001")])
        self.assertEqual(dev.public_keys, 0)


if __name__ == "__main__":
    unittest.main()
