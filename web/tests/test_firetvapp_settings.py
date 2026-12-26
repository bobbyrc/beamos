"""Adding a Fire TV that has the Beamos app, and switching one from ADB to it: the real routes, search and controller
against the stand-in app on loopback."""

import asyncio
import dataclasses
import json
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from beamos_web.config import TvConfig, parse_tvs
from beamos_web.devices import RoutingController, firetvapp
from beamos_web.tv import TvState
from tests import test_discovery_api as api
from tests.fake_firetvapp import FakeFireTvApp
from tests.fakes import FakeTv

HOST = "192.168.1.70"
LIVING = api.LIVING
STICK = TvConfig("stick", "Upstairs", HOST, "", "", kind="firetv")
SCREEN = {"kind": "firetvapp", "name": "Den", "host": HOST}


class FireTvAppSettingsTests(IsolatedAsyncioTestCase):
    login = api.DiscoveryApiTests.login
    auth = staticmethod(api.DiscoveryApiTests.auth)
    status = api.DiscoveryApiTests.status
    wait_status = api.DiscoveryApiTests.wait_status
    start = api.DiscoveryApiTests.start
    fake_home = api.DiscoveryApiTests.fake_home
    state_dir = api.DiscoveryApiTests.state_dir
    wait_done = api.DiscoveryApiTests.wait_done
    search = api.DiscoveryApiTests.search
    cast_to = api.DiscoveryApiTests.cast_to

    async def begin(self, *tvs):
        self.app = FakeFireTvApp()
        port = await self.app.start()
        self.addAsyncCleanup(self.app.stop)
        closed = await asyncio.start_server(lambda _, writer: writer.close(), "127.0.0.1", 0)  # as in test_firetvapp
        self.addCleanup(closed.close)
        nobody = closed.sockets[0].getsockname()[1]
        home = await self.fake_home()
        home.map_port(HOST, 18790, port)
        self.home = home
        ctl = firetvapp.FireTvAppController(dial=lambda host, port: home.dial(host, port) or ("127.0.0.1", nobody), open_wait=0.2)
        fake = FakeTv([TvState.IDLE])
        self.directory = self.state_dir(tvs=tvs)
        self.client = await self.start(tvs=tvs, state_dir=self.directory, home=home,
                                       tv=RoutingController(appletv=fake, firetv=fake, firetvapp=ctl))
        self.cookie, self.csrf = await self.login(self.client)

    async def post(self, path, body, status):
        resp = await self.client.post(path, json=body, headers=self.auth(self.cookie, self.csrf))
        data = await resp.json()
        self.assertEqual(resp.status, status, data)
        return data["error"] if "error" in data else data

    async def pair(self, body):
        pairing = (await self.post("/api/pairing", body, 201))["pairing"]
        self.assertEqual((pairing["protocol"], pairing["expiresIn"]), ("firetvapp", 300))
        return f"/api/pairing/{pairing['id']}/pin"

    def saved(self):
        return parse_tvs(Path(self.directory, "tvs.json").read_text(encoding="utf-8"))

    async def found(self):
        return (await self.search(self.client, self.cookie, self.csrf))["tvs"]

    async def set_network(self):
        await api.DiscoveryApiTests.set_networks(self, self.client, self.cookie, self.csrf, [api.SEARCH_NET])

    # ---- adding ----

    async def test_an_open_app_is_found_and_added_with_its_code(self):
        await self.begin(LIVING)
        await self.set_network()
        self.assertEqual(await self.found(), [{"host": HOST, "kind": "firetvapp", "name": "Living Room TV", "possible": False,
                                               "saved": None}])
        with self.assertLogs("beamos_web", level="INFO") as logs:
            result = await self.post(await self.pair(SCREEN), {"pin": "k7mp 4xqr"}, 200)
        self.assertEqual(result["tvs"][-1], {"id": "den", "name": "Den", "host": HOST, "kind": "firetvapp", "needsPairing": False})
        tv = self.saved()[-1]
        self.assertEqual((tv.kind, tv.identifier), ("firetvapp", self.app.tv.hex()))
        self.assertEqual([firetvapp.credentials(keys) for keys in self.app.keys.values()], [tv.credentials])
        for secret in (tv.credentials, self.app.keys[bytes.fromhex(tv.credentials[:32])].order.hex(), "4xqr", "4XQR"):
            self.assertNotIn(secret, json.dumps(result) + "\n".join(logs.output))
        self.assertEqual((await self.found())[0]["saved"], "Den")

    async def test_a_wrong_code_can_be_typed_again(self):
        await self.begin(LIVING)
        path = await self.pair(SCREEN)
        for pin, status, code in (("", 400, "bad_pin"), ("1234", 400, "bad_pin"), ("x" * 41, 400, "bad_pin"),
                                  (None, 400, "bad_pin"), ("K7MP4XQQ", 409, "wrong_code")):
            error = await self.post(path, {"pin": pin}, status)
            self.assertEqual(error["code"], code)
            if code == "bad_pin":
                self.assertIn("8 letters and digits", error["message"])
        self.assertEqual((self.app.wrong, len(self.saved())), (1, 1))
        await self.post(path, {"pin": "K7MP-4XQR"}, 200)
        self.assertEqual(self.saved()[-1].kind, "firetvapp")

    async def test_a_tv_whose_app_does_not_answer(self):
        await self.begin(LIVING)
        error = await self.post("/api/pairing", {**SCREEN, "host": "192.168.1.71"}, 502)
        self.assertEqual((error["code"], error["message"]),
                         ("tv_unreachable", "The Beamos app on the TV doesn't answer. Open it there, then try again."))

    # ---- switching from ADB ----

    async def test_a_saved_fire_tv_switches_and_keeps_its_name_and_place(self):
        await self.begin(STICK, LIVING)
        await self.set_network()
        self.assertEqual(await self.found(), [{"host": HOST, "kind": "firetvapp", "name": "Upstairs", "possible": False,
                                               "saved": None, "switch": "stick"}])
        await self.post(await self.pair({"id": "stick", "kind": "firetvapp"}), {"pin": "K7MP4XQR"}, 200)
        stick, living = self.saved()
        self.assertEqual((stick.id, stick.name, stick.host, stick.kind), ("stick", "Upstairs", HOST, "firetvapp"))
        self.assertEqual(living, LIVING)
        (row,) = await self.found()
        self.assertEqual(row["saved"], "Upstairs")
        self.assertNotIn("switch", row)

    async def test_a_switched_tv_whose_app_is_closed_is_not_offered_again(self):
        await self.begin(dataclasses.replace(STICK, kind="firetvapp", identifier="ab" * 16, credentials="cd" * 80))
        await self.set_network()
        self.home._ports.pop((HOST, 18790))
        await self.home.open_port(HOST)  # ADB Debugging is still on
        self.assertEqual([row["saved"] for row in await self.found()], ["Upstairs"])

    async def test_no_switch_that_a_kind_does_not_offer(self):
        await self.begin(STICK, LIVING)
        for body in ({"id": "living-room", "kind": "firetvapp"}, {"id": "stick", "kind": "roku"}, {"id": "stick", "kind": "firetv"},
                     {"id": "nobody", "kind": "firetvapp"}, {"id": "stick", "kind": None}, {"id": ["stick"], "kind": "firetvapp"}):
            with self.subTest(body=body):
                self.assertEqual((await self.post("/api/pairing", body, 400))["code"], "invalid_tv")

    async def test_no_switch_during_a_cast(self):
        await self.begin(STICK, LIVING)
        path = await self.pair({"id": "stick", "kind": "firetvapp"})
        await self.cast_to(self.client, self.cookie, self.csrf, "stick")  # started in another window
        self.assertEqual((await self.post(path, {"pin": "K7MP4XQR"}, 409))["code"], "tv_in_use")
        self.assertEqual((await self.post("/api/pairing", {"id": "stick", "kind": "firetvapp"}, 409))["code"], "tv_in_use")
        self.assertEqual(self.saved()[0], STICK)
        self.assertEqual(self.app.keys, {})
