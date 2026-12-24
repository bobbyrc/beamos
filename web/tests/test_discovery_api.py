"""Browser and API tests for the address search: /api/discovery, /api/settings/networks and what a search changes.

Devices are FakeHome listeners on 127.0.0.1 reached through the Prober's dial; anything unmapped is refused."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase, mock

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from beamos_web import __main__ as entry
from beamos_web import auth
from beamos_web.apikeys import digest
from beamos_web.app import FINDER, STATE, create_app
from beamos_web.cast import ACTIVE
from beamos_web.config import Config, TvConfig, tvs_to_json
from beamos_web.devices import appletv, chromecast, firetv
from beamos_web.discovery import Prober
from beamos_web.tv import TvState, TvUnreachable
from tests import fakes
from tests import test_app as ta
from tests.fake_devices import FakeHome
from tests.fakes import FakeTv, SyntheticRelay
from tests.test_cast_find import ScriptedTv

ORIGIN = ta.ORIGIN
PASSWORD = ta.PASSWORD
KEY = "discovery-test-key-" + "x" * 24
URL = "https://example.com/show"
SEARCH_NET = "192.168.1.0/24"
BEDROOM = TvConfig("bedroom", "Bedroom", "10.0.1.5", "", "", kind="chromecast")
KITCHEN = TvConfig("kitchen", "Kitchen", "10.0.1.6", "", "", kind="chromecast")
LIVING = TvConfig("living-room", "Living Room", "10.0.2.10", "id-lr", "cred-lr", airplay_credentials="ap-lr")
DEN = TvConfig("den", "Den", "10.20.30.5", "", "", kind="chromecast")
HALL = TvConfig("hall", "Hall", "10.0.4.5", "", "", kind="chromecast")
MOVED_BEDROOM = "10.0.1.9"


class DiscoveryApiTests(IsolatedAsyncioTestCase):
    login = ta.AppTests.login
    auth = staticmethod(ta.AppTests.auth)
    status = ta.AppTests.status
    wait_status = ta.AppTests.wait_status

    async def start(self, tvs=ta.TVS, *, state_dir=None, tv=None, home=None, keys=None):
        self.relay = SyntheticRelay()
        relay_server = TestServer(self.relay.app())
        await relay_server.start_server()
        self.addAsyncCleanup(relay_server.close)
        relay_session = aiohttp.ClientSession()
        self.addAsyncCleanup(relay_session.close)
        config = dataclasses.replace(
            Config(api_url=str(relay_server.make_url("")).rstrip("/"), token=fakes.TOKEN, origin=ORIGIN,
                   password_hash=auth.hash_password(PASSWORD), tvs=tvs, host="127.0.0.1", port=8080,
                   state_dir=state_dir),
            api_keys=None if keys is None else {"alpha": digest(keys)})
        prober = None if home is None else Prober(dial=home.dial, serial=home.serial)
        app = create_app(config, tv or FakeTv([TvState.IDLE]), relay_session=relay_session,
                         ready_timeout=0.5, poll_interval=0.01, prober=prober)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def fake_home(self) -> FakeHome:
        home = FakeHome()
        await home.start()
        self.addAsyncCleanup(home.stop)
        return home

    def state_dir(self, tvs=None, tv_ids=None) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        if tvs is not None:
            Path(tmp.name, "tvs.json").write_text(tvs_to_json(tvs), encoding="utf-8")
        if tv_ids is not None:
            Path(tmp.name, "tv-ids.json").write_text(json.dumps(tv_ids), encoding="utf-8")
        return tmp.name

    def read_ids(self, directory: str) -> dict:
        return json.loads(Path(directory, "tv-ids.json").read_text(encoding="utf-8"))

    async def wait_done(self, client, cookie, timeout=5.0) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            data = await (await client.get("/api/discovery", headers={"Cookie": cookie})).json()
            if data["state"] == "done":
                return data
            if time.monotonic() > deadline:
                self.fail(f"search never finished: {data}")
            await asyncio.sleep(0.02)

    async def search(self, client, cookie, csrf) -> dict:
        resp = await client.post("/api/discovery", json={}, headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 202, await resp.text())
        return await self.wait_done(client, cookie)

    async def set_networks(self, client, cookie, csrf, networks):
        resp = await client.put("/api/settings/networks", json={"networks": networks},
                                headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 200, await resp.text())
        return await resp.json()

    async def wait_file(self, directory: str, want: dict, timeout=3.0):
        deadline = time.monotonic() + timeout
        while True:
            if Path(directory, "tv-ids.json").exists() and self.read_ids(directory) == want:
                return
            if time.monotonic() > deadline:
                self.fail(f"tv-ids.json is {self.read_ids(directory) if Path(directory, 'tv-ids.json').exists() else None}")
            await asyncio.sleep(0.02)

    async def cast_to(self, client, cookie, csrf, tv_id):
        resp = await client.post("/api/cast", json={"tv": tv_id, "url": URL}, headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 202, await resp.text())
        await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "playing", timeout=10.0)

    async def test_get_needs_a_session(self):
        client = await self.start(state_dir=self.state_dir())
        resp = await client.get("/api/discovery")
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (401, "unauthorized"))

    async def test_api_key_opens_none_of_the_discovery_routes(self):
        client = await self.start(state_dir=self.state_dir(), keys=KEY)
        headers = {"Authorization": f"Bearer {KEY}", "Origin": ORIGIN}
        self.assertEqual((await client.get("/api/discovery", headers=headers)).status, 401)
        self.assertEqual((await client.post("/api/discovery", json={}, headers=headers)).status, 401)
        self.assertEqual((await client.put("/api/settings/networks", json={"networks": []},
                                           headers=headers)).status, 401)
        self.assertEqual((await client.get("/api/v1/discovery", headers=headers)).status, 404)

    async def test_without_a_state_dir_view_works_and_saving_is_unavailable(self):
        client = await self.start()
        cookie, csrf = await self.login(client)
        resp = await client.get("/api/discovery", headers={"Cookie": cookie})
        self.assertEqual((resp.status, (await resp.json())["state"]), (200, "idle"))
        resp = await client.post("/api/discovery", json={}, headers=self.auth(cookie, csrf))
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (503, "state_unavailable"))
        resp = await client.put("/api/settings/networks", json={"networks": []}, headers=self.auth(cookie, csrf))
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (503, "state_unavailable"))

    async def test_search_without_any_network_is_refused_with_the_message(self):
        client = await self.start(state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        resp = await client.post("/api/discovery", json={}, headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 400)
        self.assertEqual((await resp.json())["error"]["code"], "no_networks")
        self.assertIn("Enter the address of any device on your home network first",
                      (await (await client.post("/api/discovery", json={}, headers=self.auth(cookie, csrf))).json())["error"]["message"])

    async def test_networks_rules(self):
        client = await self.start(state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        bodies = [{"networks": n} for n in (["8.8.8.8"], ["127.0.0.1"], ["192.168.0.0/23"], ["192.168.1.5/24"],
                                            ["192.168.1.20", "not-an-address"], "192.168.1.20", [1], None)]
        bodies += [{"networks": ["192.168.1.20"], "extra": 1}, {}]
        for body in bodies:
            with self.subTest(body=body):
                resp = await client.put("/api/settings/networks", json=body, headers=headers)
                self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "invalid_networks"))
        data = await self.set_networks(client, cookie, csrf, ["192.168.1.20", "192.168.1.99"])
        self.assertEqual(data["networks"], [{"network": SEARCH_NET, "saved": True}])

    async def test_five_networks_counting_the_tvs_own_are_refused(self):
        client = await self.start(tvs=(BEDROOM, LIVING, DEN, HALL), state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        resp = await client.put("/api/settings/networks", json={"networks": [SEARCH_NET]},
                                headers=self.auth(cookie, csrf))
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "invalid_networks"))
        data = await self.set_networks(client, cookie, csrf, ["10.0.1.9"])
        self.assertEqual([n["network"] for n in data["networks"]], ["10.0.1.0/24", "10.0.2.0/24", "10.20.30.0/24",
                                                                    "10.0.4.0/24"])
        self.assertEqual([n["saved"] for n in data["networks"]], [False, False, False, False])

    async def test_networks_persist_across_a_restart(self):
        state = self.state_dir(tvs=ta.TVS)
        client = await self.start(state_dir=state)
        cookie, csrf = await self.login(client)
        await self.set_networks(client, cookie, csrf, ["192.168.1.20"])
        await client.close()
        client = await self.start(state_dir=state)
        cookie, _ = await self.login(client)
        data = await (await client.get("/api/discovery", headers={"Cookie": cookie})).json()
        self.assertEqual(data["networks"], [{"network": SEARCH_NET, "saved": True}])

    async def test_results_show_while_searching_then_done(self):
        home = await self.fake_home()
        await home.apple("192.168.1.20", name="Kitchen", delay=0.5)
        client = await self.start(state_dir=self.state_dir(tvs=ta.TVS), home=home)
        cookie, csrf = await self.login(client)
        await self.set_networks(client, cookie, csrf, ["192.168.1.20"])
        resp = await client.post("/api/discovery", json={}, headers=self.auth(cookie, csrf))
        self.assertEqual((resp.status, (await resp.json())["state"]), (202, "searching"))
        data = await self.wait_done(client, cookie)
        self.assertEqual(data["tvs"], [{"host": "192.168.1.20", "kind": "appletv", "name": "Kitchen",
                                        "possible": False, "saved": None}])

    async def test_a_second_post_joins_the_running_search(self):
        home = await self.fake_home()
        await home.apple("192.168.1.20", name="Kitchen", delay=0.5)
        client = await self.start(state_dir=self.state_dir(tvs=ta.TVS), home=home)
        cookie, csrf = await self.login(client)
        await self.set_networks(client, cookie, csrf, ["192.168.1.20"])
        first = await client.post("/api/discovery", json={}, headers=self.auth(cookie, csrf))
        second = await client.post("/api/discovery", json={}, headers=self.auth(cookie, csrf))
        self.assertEqual((first.status, second.status), (202, 202))
        self.assertEqual((await second.json())["state"], "searching")
        await self.wait_done(client, cookie)

    async def test_device_ids_stay_out_of_every_response(self):
        home = await self.fake_home()
        await home.apple("192.168.1.20", name="Kitchen", device_id="AA:BB:CC:00:00:99")  # read back lower-cased
        await home.cast("10.0.1.9", name="Bedroom", udn="cast-bedroom")
        state = self.state_dir(tvs=(BEDROOM,), tv_ids={"bedroom": {"host": "10.0.1.5", "id": "cast-bedroom"}})
        client = await self.start(tvs=(BEDROOM,), state_dir=state, home=home, keys=KEY)
        cookie, csrf = await self.login(client)
        await self.set_networks(client, cookie, csrf, ["192.168.1.20"])
        await self.search(client, cookie, csrf)
        bearer = {"Authorization": f"Bearer {KEY}"}
        texts = [
            await (await client.get("/api/discovery", headers={"Cookie": cookie})).text(),
            await (await client.get("/api/tvs", headers={"Cookie": cookie})).text(),
            await (await client.get("/api/session", headers={"Cookie": cookie})).text(),
            await (await client.get("/api/status", headers={"Cookie": cookie})).text(),
            await (await client.get("/api/v1/tvs", headers=bearer)).text(),
        ]
        for text in texts:
            self.assertNotIn("aa:bb:cc:00:00:99", text)
            self.assertNotIn("cast-bedroom", text)

    async def test_adding_a_found_chromecast_learns_its_id(self):
        home = await self.fake_home()
        await home.cast("192.168.1.21", name="Guest Room TV", udn="cast-guest")
        state = self.state_dir(tvs=ta.TVS)
        tv = FakeTv([TvState.IDLE], cast_names={"192.168.1.21": "Guest Room TV"})
        client = await self.start(state_dir=state, home=home, tv=tv)
        cookie, csrf = await self.login(client)
        await self.set_networks(client, cookie, csrf, ["192.168.1.21"])
        data = await self.search(client, cookie, csrf)
        self.assertEqual(data["tvs"][0]["host"], "192.168.1.21")
        resp = await client.post("/api/tvs", json={"kind": "chromecast", "host": "192.168.1.21"},
                                 headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 201, await resp.text())
        await self.wait_file(state, {"guest-room-tv": {"host": "192.168.1.21", "id": "cast-guest"}})

    async def test_pairing_a_found_apple_tv_learns_its_id(self):
        home = await self.fake_home()
        await home.apple("192.168.1.30", name="Den", device_id="AA:BB:CC:00:00:30")
        state = self.state_dir(tvs=ta.TVS)
        client = await self.start(state_dir=state, home=home)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/pairing", json={"name": "Den", "host": "192.168.1.30"}, headers=headers)
        self.assertEqual(resp.status, 201, await resp.text())
        pairing_id = (await resp.json())["pairing"]["id"]
        resp = await client.post(f"/api/pairing/{pairing_id}/pin", json={"pin": "1234"}, headers=headers)
        self.assertEqual(resp.status, 200, await resp.text())
        await self.wait_file(state, {"den": {"host": "192.168.1.30", "id": "aa:bb:cc:00:00:30"}})

    async def test_pairing_a_found_fire_tv_learns_its_serial(self):
        home = await self.fake_home()
        await home.open_port("192.168.1.31")
        home.adb_serials["192.168.1.31"] = "FIRESERIAL01"
        state = self.state_dir(tvs=ta.TVS)
        client = await self.start(state_dir=state, home=home, tv=FakeTv([TvState.IDLE], approve_after=1))
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/pairing", json={"kind": "firetv", "name": "Stick", "host": "192.168.1.31"},
                                 headers=headers)
        self.assertEqual(resp.status, 201, await resp.text())
        pairing_id = (await resp.json())["pairing"]["id"]
        resp = await client.post(f"/api/pairing/{pairing_id}/approval", json={}, headers=headers)
        self.assertEqual(resp.status, 200, await resp.text())
        await self.wait_file(state, {"stick": {"host": "192.168.1.31", "id": "fireserial01"}})

    async def test_removing_a_tv_removes_its_id(self):
        state = self.state_dir(tvs=ta.TVS, tv_ids={"living-room": {"host": "192.0.2.10", "id": "LR-1"},
                                                   "office": {"host": "192.0.2.11", "id": "OF-1"}})
        client = await self.start(state_dir=state)
        cookie, csrf = await self.login(client)
        resp = await client.delete("/api/tvs/office", headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.read_ids(state), {"living-room": {"host": "192.0.2.10", "id": "LR-1"}})

    async def test_a_page_search_that_moves_an_address_pushes_the_clients_list(self):
        home = await self.fake_home()
        await home.cast(MOVED_BEDROOM, name="Bedroom", udn="cast-bedroom")
        state = self.state_dir(tvs=(BEDROOM, LIVING), tv_ids={"bedroom": {"host": "10.0.1.5", "id": "cast-bedroom"}})
        client = await self.start(tvs=(BEDROOM, LIVING), state_dir=state, home=home)
        cookie, csrf = await self.login(client)
        resp = await client.put("/api/settings/clients", json={"restrict": True, "clients": []},
                                headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 200)
        await self.search(client, cookie, csrf)
        tvs = (await (await client.get("/api/tvs", headers={"Cookie": cookie})).json())["tvs"]
        self.assertEqual(next(t["host"] for t in tvs if t["id"] == "bedroom"), MOVED_BEDROOM)
        for _ in range(150):  # the push follows the done state
            if self.relay.clients_puts and MOVED_BEDROOM in self.relay.clients_puts[-1]:
                break
            await asyncio.sleep(0.02)
        self.assertIn(MOVED_BEDROOM, self.relay.clients_puts[-1])
        self.assertNotIn("10.0.1.5", self.relay.clients_puts[-1])

    async def test_browser_cast_to_a_moved_chromecast_shows_finding_then_found_then_plays(self):
        client, cookie, csrf, state = await self.moved_bedroom_app(delay=0.5)
        with self.assertLogs("beamos_web", "INFO") as logs:
            await client.post("/api/cast", json={"tv": "bedroom", "url": URL}, headers=self.auth(cookie, csrf))
            await self.wait_status(client, cookie, lambda d: d["cast"]["finding"] == "Bedroom")
            await self.wait_status(client, cookie, lambda d: d["cast"]["found"] == "Bedroom")
            await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "playing", timeout=10.0)
        self.assertEqual(self.tv_host(state, "bedroom"), MOVED_BEDROOM)
        self.assert_address_logs(logs.output, "bedroom")

    async def test_api_cast_to_a_moved_chromecast_plays_and_logs_no_address(self):
        client, cookie, csrf, state = await self.moved_bedroom_app(delay=0.0)
        bearer = {"Authorization": f"Bearer {KEY}"}
        with self.assertLogs("beamos_web", "INFO") as logs:
            resp = await client.post("/api/v1/casts", json={"tvId": "bedroom", "url": URL}, headers=bearer)
            self.assertEqual(resp.status, 202, await resp.text())
            cast_id = (await resp.json())["cast"]["castId"]
            await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "playing", timeout=10.0)
            resp = await client.get(f"/api/v1/casts/{cast_id}", headers=bearer)
            self.assertEqual((await resp.json())["cast"]["phase"], "playing")
        self.assertEqual(self.tv_host(state, "bedroom"), MOVED_BEDROOM)
        self.assert_address_logs(logs.output, "bedroom")

    async def test_move_to_a_moved_tv_plays_on_its_new_address(self):
        home = await self.fake_home()
        await home.cast(MOVED_BEDROOM, name="Bedroom", udn="cast-bedroom")
        state = self.state_dir(tvs=(BEDROOM, LIVING), tv_ids={"bedroom": {"host": "10.0.1.5", "id": "cast-bedroom"}})
        tv = ScriptedTv([TvState.IDLE])
        client = await self.start(tvs=(BEDROOM, LIVING), state_dir=state, home=home, tv=tv)
        cookie, csrf = await self.login(client)
        await self.cast_to(client, cookie, csrf, "living-room")
        tv.errors["bedroom"] = [TvUnreachable("gone")]
        resp = await client.post("/api/cast/move", json={"tv": "bedroom"}, headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 202, await resp.text())
        await self.wait_status(client, cookie, lambda d: d["cast"]["tv"]["id"] == "bedroom"
                               and d["cast"]["phase"] == "playing", timeout=10.0)
        self.assertEqual(self.tv_host(state, "bedroom"), MOVED_BEDROOM)

    async def test_stop_during_the_search_ends_the_cast_and_keeps_the_address(self):
        home = await self.fake_home()
        await home.cast(MOVED_BEDROOM, name="Bedroom", udn="cast-bedroom", delay=2.0)
        state = self.state_dir(tvs=(BEDROOM,), tv_ids={"bedroom": {"host": "10.0.1.5", "id": "cast-bedroom"}})
        tv = ScriptedTv([TvState.IDLE], errors={"bedroom": [TvUnreachable("gone")]})
        client = await self.start(tvs=(BEDROOM,), state_dir=state, home=home, tv=tv)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/cast", json={"tv": "bedroom", "url": URL}, headers=headers)
        self.assertEqual(resp.status, 202)
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["finding"] == "Bedroom")
        resp = await client.post("/api/stop", json={"streamId": data["cast"]["streamId"]}, headers=headers)
        self.assertEqual(resp.status, 200, await resp.text())
        data = await self.status(client, cookie)
        self.assertIsNone(data["cast"]["finding"])
        self.assertNotIn(data["cast"]["phase"], ACTIVE)
        self.assertEqual(self.tv_host(state, "bedroom"), "10.0.1.5")

    async def test_swapped_chromecasts_are_both_found_and_the_other_plays_next(self):
        home = await self.fake_home()
        await home.cast("10.0.1.5", name="Bedroom", udn="cast-bedroom")
        await home.cast("10.0.1.6", name="Kitchen", udn="cast-kitchen")
        home.swap("10.0.1.5", "10.0.1.6")
        state = self.state_dir(tvs=(BEDROOM, KITCHEN), tv_ids={
            "bedroom": {"host": "10.0.1.5", "id": "cast-bedroom"},
            "kitchen": {"host": "10.0.1.6", "id": "cast-kitchen"},
        })
        client = await self.start(tvs=(BEDROOM, KITCHEN), state_dir=state, home=home)
        cookie, csrf = await self.login(client)
        await self.cast_to(client, cookie, csrf, "bedroom")
        self.assertEqual((self.tv_host(state, "bedroom"), self.tv_host(state, "kitchen")), ("10.0.1.6", "10.0.1.5"))
        resp = await client.post("/api/stop", json={"streamId": self.relay.stream_id}, headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 200, await resp.text())
        await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] not in ACTIVE)
        await self.cast_to(client, cookie, csrf, "kitchen")
        self.assertEqual(self.tv_host(state, "kitchen"), "10.0.1.5")

    async def test_shutdown_during_a_search_ends_it(self):
        home = await self.fake_home()
        await home.apple("192.168.1.20", name="Kitchen", delay=2.0)
        client = await self.start(state_dir=self.state_dir(tvs=ta.TVS), home=home)
        cookie, csrf = await self.login(client)
        await self.set_networks(client, cookie, csrf, ["192.168.1.20"])
        resp = await client.post("/api/discovery", json={}, headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 202)
        finder = client.app[FINDER]
        await asyncio.wait_for(client.close(), 5)
        self.assertTrue(finder._task is None or finder._task.done())

    async def moved_bedroom_app(self, delay: float):
        home = await self.fake_home()
        await home.cast(MOVED_BEDROOM, name="Bedroom", udn="cast-bedroom", delay=delay)
        state = self.state_dir(tvs=(BEDROOM,), tv_ids={"bedroom": {"host": "10.0.1.5", "id": "cast-bedroom"}})
        tv = ScriptedTv([TvState.IDLE], errors={"bedroom": [TvUnreachable("gone")]})
        client = await self.start(tvs=(BEDROOM,), state_dir=state, home=home, tv=tv, keys=KEY)
        cookie, csrf = await self.login(client)
        return client, cookie, csrf, state

    def tv_host(self, state: str, tv_id: str) -> str:
        return next(t["host"] for t in json.loads(Path(state, "tvs.json").read_text(encoding="utf-8"))
                    if t["id"] == tv_id)

    def assert_address_logs(self, lines: list[str], tv_id: str) -> None:
        updated = [line for line in lines if f"tv={tv_id} address=updated" in line]
        self.assertEqual(len(updated), 1, lines)
        for line in lines:
            self.assertNotIn(MOVED_BEDROOM, line)
            self.assertNotIn("10.0.1.", line)
            self.assertNotIn("cast-bedroom", line)


class ServeTests(TestCase):
    def test_serve_passes_a_prober_with_a_serial(self):
        config = mock.Mock(state_dir=None, port=18764, host="127.0.0.1")
        with mock.patch.object(entry, "load_config", return_value=config), \
                mock.patch.object(entry, "create_app") as create, \
                mock.patch.object(entry.web, "run_app"), \
                mock.patch.object(entry, "RoutingController") as routing, \
                mock.patch.object(appletv, "PyatvController"), mock.patch.object(chromecast, "ChromecastController"), \
                mock.patch.object(firetv, "FireTvController"):
            self.assertEqual(entry.serve(), 0)
        prober = create.call_args.kwargs["prober"]
        self.assertIsInstance(prober, Prober)
        self.assertIs(prober._serial, routing.return_value.serial)


class KeptNetworksAndFireTvTests(IsolatedAsyncioTestCase):
    login = ta.AppTests.login
    auth = staticmethod(ta.AppTests.auth)
    start = DiscoveryApiTests.start
    state_dir = DiscoveryApiTests.state_dir

    async def test_a_saved_network_with_a_tv_survives_a_save_that_omits_it(self):
        state = self.state_dir(tvs=(BEDROOM, ta.TVS[0]))
        client = await self.start(tvs=(BEDROOM, ta.TVS[0]), state_dir=state)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.put("/api/settings/networks", json={"networks": ["10.0.1.0/24"]}, headers=headers)
        self.assertEqual(resp.status, 200)
        resp = await client.put("/api/settings/networks", json={"networks": ["192.168.1.0/24"]}, headers=headers)
        self.assertEqual(resp.status, 200)
        saved = json.loads(Path(state, "networks.json").read_text(encoding="utf-8"))["networks"]
        self.assertEqual(set(saved), {"192.168.1.0/24", "10.0.1.0/24"})
        resp = await client.delete("/api/tvs/bedroom", headers=headers)
        self.assertEqual(resp.status, 200)
        data = await (await client.get("/api/discovery", headers={"Cookie": cookie})).json()
        self.assertIn({"network": "10.0.1.0/24", "saved": True}, data["networks"])

    async def test_a_repaired_fire_tv_whose_address_changed_keeps_the_new_address(self):
        fire = TvConfig("den", "Den", "192.0.2.13", "", "", kind="firetv")
        state = self.state_dir(tvs=(*ta.TVS, fire))
        tv = FakeTv([TvState.IDLE], approve_after=1)
        client = await self.start(tvs=(*ta.TVS, fire), state_dir=state, tv=tv)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/pairing", json={"id": "den"}, headers=headers)
        self.assertEqual(resp.status, 201, await resp.text())
        pairing_id = (await resp.json())["pairing"]["id"]
        client.app[STATE].move_tvs({"den": "192.0.2.99"})  # the address is corrected while the TV is approving
        resp = await client.post(f"/api/pairing/{pairing_id}/approval", json={}, headers=headers)
        self.assertEqual(resp.status, 200, await resp.text())
        saved = json.loads(Path(state, "tvs.json").read_text(encoding="utf-8"))
        self.assertEqual([(t["id"], t["host"]) for t in saved],
                         [("living-room", "192.0.2.10"), ("office", "192.0.2.11"), ("den", "192.0.2.99")])


if __name__ == "__main__":
    unittest.main()
