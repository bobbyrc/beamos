import asyncio
import json
import tempfile
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, mock

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from beamos_web import auth
from beamos_web.app import CAST, STATIC, create_app
from beamos_web.config import Config, ConfigError, TvConfig, parse_tvs, tvs_to_json
from beamos_web.tv import TvState
from tests import fakes
from tests import test_app as ta
from tests.fakes import FakeTv, SyntheticRelay

ORIGIN = ta.ORIGIN
PASSWORD = ta.PASSWORD
NEW_PASSWORD = "a brand new passphrase"
TVS = ta.TVS
CAST_BODY = ta.CAST_BODY
UNSAFE_ROUTES = [
    ("POST", "/api/password", {"current": PASSWORD, "new": NEW_PASSWORD}),
    ("POST", "/api/pairing", {"name": "Den", "host": "192.0.2.30"}),
    ("POST", "/api/pairing/abc/pin", {"pin": "1234"}),
    ("DELETE", "/api/pairing/abc", None),
    ("DELETE", "/api/tvs/office", None),
    ("POST", "/api/cast/move", {"tv": "office"}),
    ("POST", "/api/tvs", {"kind": "chromecast", "host": "192.0.2.40"}),
    ("PUT", "/api/settings/clients", {"restrict": False, "clients": []}),
    ("POST", "/api/discovery", {}),
    ("PUT", "/api/settings/buffer", {"megabytes": None}),
    ("PUT", "/api/settings/networks", {"networks": ["192.168.1.0/24"]}),
]


def make_config(api_url: str, state_dir: str | None = None, tvs=TVS, **more) -> Config:
    return Config(
        api_url=api_url,
        token=fakes.TOKEN,
        origin=ORIGIN,
        password_hash=auth.hash_password(PASSWORD),
        tvs=tvs,
        host="127.0.0.1",
        port=8080,
        state_dir=state_dir,
        **more,
    )


def write_tvs(directory: str, tvs: tuple[TvConfig, ...]) -> None:
    Path(directory, "tvs.json").write_text(tvs_to_json(tvs), encoding="utf-8")


def read_tvs(directory: str) -> tuple[TvConfig, ...]:
    return parse_tvs(Path(directory, "tvs.json").read_text(encoding="utf-8"))


class BrowserSettingsTests(IsolatedAsyncioTestCase):
    login = ta.AppTests.login
    auth = staticmethod(ta.AppTests.auth)
    status = ta.AppTests.status
    wait_status = ta.AppTests.wait_status

    async def start(self, tv, *, state_dir=None, api_url=None, pairing_ttl=120.0, **config):
        self.relay = SyntheticRelay()
        relay_server = TestServer(self.relay.app())
        await relay_server.start_server()
        self.addAsyncCleanup(relay_server.close)
        self.relay_url = str(relay_server.make_url("")).rstrip("/")
        relay_session = aiohttp.ClientSession()
        self.addAsyncCleanup(relay_session.close)
        app = create_app(
            make_config(api_url or self.relay_url, state_dir, **config), tv, relay_session=relay_session,
            ready_timeout=0.5, poll_interval=0.01, pairing_ttl=pairing_ttl,
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    def state_dir(self) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    async def start_cast(self, client, cookie, csrf, tv_id="living-room"):
        body = {"tv": tv_id, "url": "https://example.com/show"}
        resp = await client.post("/api/cast", json=body, headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 202)
        await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "playing")

    async def test_unsafe_routes_check_session_origin_then_csrf(self):
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        for method, path, body in UNSAFE_ROUTES:
            with self.subTest(path=path):
                resp = await client.request(method, path, json=body, headers={"Origin": ORIGIN})
                self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (401, "unauthorized"))
                resp = await client.request(method, path, json=body,
                                            headers={"Cookie": cookie, "Origin": "http://evil.example"})
                self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (403, "csrf_failed"))
                resp = await client.request(method, path, json=body,
                                            headers={"Cookie": cookie, "Origin": ORIGIN})
                self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (403, "csrf_failed"))

    async def test_session_reports_can_save(self):
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir())
        cookie, _ = await self.login(client)
        data = await (await client.get("/api/session", headers={"Cookie": cookie})).json()
        self.assertIs(data["canSave"], True)
        client = await self.start(FakeTv([TvState.IDLE]))
        cookie, _ = await self.login(client)
        data = await (await client.get("/api/session", headers={"Cookie": cookie})).json()
        self.assertIs(data["canSave"], False)

    async def test_password_change_signs_out_others_and_persists(self):
        directory = self.state_dir()
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=directory)
        cookie, csrf = await self.login(client)
        other_cookie, _ = await self.login(client)
        resp = await client.post("/api/password", json={"current": PASSWORD, "new": NEW_PASSWORD},
                                 headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 204)
        self.assertEqual((await client.get("/api/status", headers={"Cookie": other_cookie})).status, 401)
        self.assertEqual((await client.get("/api/status", headers={"Cookie": cookie})).status, 200)
        new_login = await client.post("/api/login", json={"password": NEW_PASSWORD}, headers={"Origin": ORIGIN})
        self.assertEqual(new_login.status, 204)
        old_login = await client.post("/api/login", json={"password": PASSWORD}, headers={"Origin": ORIGIN})
        self.assertEqual(old_login.status, 401)
        stored = Path(directory, "password-hash").read_text(encoding="utf-8").strip()
        self.assertTrue(auth.verify_password(NEW_PASSWORD, stored))

    async def test_password_change_refusals(self):
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        for bad in ({"current": PASSWORD, "new": "x" * 11}, {"current": PASSWORD, "new": "x" * 1025}):
            resp = await client.post("/api/password", json=bad, headers=headers)
            self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "weak_password"))
        for bad in ({"current": 5, "new": NEW_PASSWORD}, {"current": PASSWORD}, [PASSWORD]):
            resp = await client.post("/api/password", json=bad, headers=headers)
            self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "bad_request"))
        resp = await client.post("/api/password", data="not json", headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "bad_request"))
        for _ in range(5):
            resp = await client.post("/api/password", json={"current": "wrong", "new": NEW_PASSWORD},
                                     headers=headers)
            self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (401, "bad_password"))
        resp = await client.post("/api/password", json={"current": PASSWORD, "new": NEW_PASSWORD}, headers=headers)
        self.assertEqual(resp.status, 429)
        self.assertIn("Retry-After", resp.headers)
        self.assertEqual((await client.post("/api/login", json={"password": PASSWORD},
                                            headers={"Origin": ORIGIN})).status, 429)

    async def test_password_change_without_state_dir_is_unavailable(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cookie, csrf = await self.login(client)
        resp = await client.post("/api/password", json={"current": PASSWORD, "new": NEW_PASSWORD},
                                 headers=self.auth(cookie, csrf))
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (503, "state_unavailable"))

    async def test_tv_list_hides_credentials(self):
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir())
        cookie, _ = await self.login(client)
        text = await (await client.get("/api/tvs", headers={"Cookie": cookie})).text()
        data = json.loads(text)
        self.assertEqual(data["tvs"], [
            {"id": "living-room", "name": "Living Room", "host": "192.0.2.10", "kind": "appletv",
             "needsPairing": False},
            {"id": "office", "name": "Alex’s Office", "host": "192.0.2.11", "kind": "appletv",
             "needsPairing": False},
        ])
        self.assertNotIn("cred-lr", text)
        self.assertNotIn("id-lr", text)

    async def test_pairing_adds_tv_and_rejects_bad_pin_without_closing(self):
        directory = self.state_dir()
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, state_dir=directory)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/pairing", json={"name": "Kitchen TV", "host": "192.0.2.20"}, headers=headers)
        self.assertEqual(resp.status, 201)
        pairing = (await resp.json())["pairing"]
        self.assertEqual(pairing["expiresIn"], 120)
        url = f"/api/pairing/{pairing['id']}/pin"
        resp = await client.post(url, json={"pin": "12a4"}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "bad_pin"))
        resp = await client.post(url, json={"pin": "1234"}, headers=headers)
        self.assertEqual(resp.status, 200)
        tvs = (await resp.json())["tvs"]
        self.assertEqual(tvs[-1], {"id": "kitchen-tv", "name": "Kitchen TV", "host": "192.0.2.20", "kind": "appletv",
                                   "needsPairing": True})
        session = await (await client.get("/api/session", headers={"Cookie": cookie})).json()
        self.assertIn({"id": "kitchen-tv", "name": "Kitchen TV", "kind": "appletv"}, session["tvs"])
        self.assertEqual(tv.pairings[0].identifier, "id-192.0.2.20")
        self.assertTrue(tv.pairings[0].closed)
        resp = await client.post("/api/cast", json={"tv": "kitchen-tv", "url": "https://example.com/s"},
                                 headers=headers)
        self.assertEqual(resp.status, 202)

    async def test_wrong_pin_fails_pairing_and_expired_pairing_is_gone(self):
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        pairing = (await (await client.post("/api/pairing", json={"name": "Den", "host": "192.0.2.21"},
                                            headers=headers)).json())["pairing"]
        url = f"/api/pairing/{pairing['id']}/pin"
        resp = await client.post(url, json={"pin": "0000"}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (409, "pairing_failed"))
        resp = await client.post(url, json={"pin": "1234"}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (404, "pairing_not_found"))

        expiring = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir(), pairing_ttl=0.05)
        cookie, csrf = await self.login(expiring)
        headers = self.auth(cookie, csrf)
        pairing = (await (await expiring.post("/api/pairing", json={"name": "Den", "host": "192.0.2.21"},
                                              headers=headers)).json())["pairing"]
        await asyncio.sleep(0.2)
        resp = await expiring.post(f"/api/pairing/{pairing['id']}/pin", json={"pin": "1234"}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (404, "pairing_not_found"))

    async def test_pairing_refusals(self):
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        first = await client.post("/api/pairing", json={"name": "Den", "host": "192.0.2.21"}, headers=headers)
        self.assertEqual(first.status, 201)
        second = await client.post("/api/pairing", json={"name": "Hall", "host": "192.0.2.22"}, headers=headers)
        self.assertEqual((second.status, (await second.json())["error"]["code"]), (409, "pairing_in_progress"))
        pairing_id = (await first.json())["pairing"]["id"]
        self.assertEqual((await client.delete(f"/api/pairing/{pairing_id}", headers=headers)).status, 204)
        self.assertTrue(tv.pairings[0].closed)
        self.assertEqual((await client.delete(f"/api/pairing/{pairing_id}", headers=headers)).status, 204)

        bad_bodies = [
            {"name": "X", "host": "192.0.2.10"},  # duplicate address
            {"name": "X", "host": "192.0.2.999"},  # not an IPv4 address
            {"name": "   ", "host": "192.0.2.30"},  # blank name
            {"name": "N" * 41, "host": "192.0.2.30"},  # too long
            {"id": "nope"},  # unknown TV
            {"id": "office", "name": "X", "host": "192.0.2.30"},  # both forms
            {},  # neither form
        ]
        for body in bad_bodies:
            with self.subTest(body=body):
                resp = await client.post("/api/pairing", json=body, headers=headers)
                self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "invalid_tv"))

    async def test_pairing_limits_and_unreachable_tv(self):
        directory = self.state_dir()
        eight = tuple(TvConfig(f"tv-{i}", f"TV {i}", f"192.0.2.{100 + i}", f"id-{i}", f"cred-{i}")
                      for i in range(8))
        write_tvs(directory, eight)
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=directory)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/pairing", json={"name": "Den", "host": "192.0.2.21"}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (409, "tv_limit"))
        resp = await client.post("/api/pairing", json={"id": "tv-0"}, headers=headers)
        self.assertEqual(resp.status, 201)

        unreachable = await self.start(FakeTv([TvState.IDLE], pair_unreachable=True), state_dir=self.state_dir())
        cookie, csrf = await self.login(unreachable)
        resp = await unreachable.post("/api/pairing", json={"name": "Den", "host": "192.0.2.21"},
                                      headers=self.auth(cookie, csrf))
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (502, "tv_unreachable"))

    async def test_repairing_existing_tv_keeps_order_and_replaces_credentials(self):
        directory = self.state_dir()
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=directory)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        pairing = (await (await client.post("/api/pairing", json={"id": "living-room"}, headers=headers)).json())[
            "pairing"]
        resp = await client.post(f"/api/pairing/{pairing['id']}/pin", json={"pin": "1234"}, headers=headers)
        self.assertEqual(resp.status, 200)
        saved = read_tvs(directory)
        self.assertEqual([t.id for t in saved], ["living-room", "office"])
        self.assertEqual(saved[0].identifier, "id-192.0.2.10")
        self.assertNotEqual(saved[0].credentials, "cred-lr")

    async def test_roku_pairs_with_one_pin_and_saves_only_airplay_credentials(self):
        directory = self.state_dir()
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, state_dir=directory)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/pairing", json={"kind": "roku", "name": "Den", "host": "192.0.2.50"},
                                 headers=headers)
        self.assertEqual(resp.status, 201)
        pairing = (await resp.json())["pairing"]
        self.assertEqual(pairing["protocol"], "roku")
        with self.assertLogs("beamos_web", level="INFO") as logs:
            resp = await client.post(f"/api/pairing/{pairing['id']}/pin", json={"pin": "5678"}, headers=headers)
        self.assertEqual(resp.status, 200)
        body = await resp.text()
        self.assertNotIn("pairing", json.loads(body))
        self.assertEqual(json.loads(body)["tvs"][-1],
                         {"id": "den", "name": "Den", "host": "192.0.2.50", "kind": "roku", "needsPairing": False})
        secret = tv.pairings[0].credentials
        self.assertNotIn(secret, body)
        self.assertNotIn(secret, "\n".join(logs.output))
        saved = json.loads(Path(directory, "tvs.json").read_text(encoding="utf-8"))
        self.assertEqual(saved[-1], {"id": "den", "name": "Den", "host": "192.0.2.50", "kind": "roku",
                                     "airplay_credentials": secret})
        self.assertTrue(tv.pairings[0].closed)
        self.assertEqual(read_tvs(directory)[-1].airplay_credentials, secret)

    async def test_roku_wrong_pin_saves_nothing(self):
        directory = self.state_dir()
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=directory)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        pairing = (await (await client.post("/api/pairing", json={"kind": "roku", "name": "Den", "host": "192.0.2.50"},
                                            headers=headers)).json())["pairing"]
        before = Path(directory, "tvs.json").read_text(encoding="utf-8")
        resp = await client.post(f"/api/pairing/{pairing['id']}/pin", json={"pin": "1234"}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (409, "pairing_failed"))
        self.assertEqual(Path(directory, "tvs.json").read_text(encoding="utf-8"), before)
        self.assertNotIn('"id": "den"', before)

    async def test_roku_refusals_and_unreachable_answer_the_roku_text(self):
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        for host in ("127.0.0.1", "192.0.2.10"):  # loopback, and the address of a saved TV
            with self.subTest(host=host):
                resp = await client.post("/api/pairing", json={"kind": "roku", "name": "Den", "host": host},
                                         headers=headers)
                self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "invalid_tv"))
        resp = await client.post("/api/pairing", json={"kind": "chromecast", "name": "Den", "host": "192.0.2.50"},
                                 headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "invalid_tv"))

        unreachable = await self.start(FakeTv([TvState.IDLE], pair_unreachable=True), state_dir=self.state_dir())
        cookie, csrf = await self.login(unreachable)
        resp = await unreachable.post("/api/pairing", json={"kind": "roku", "name": "Den", "host": "192.0.2.50"},
                                      headers=self.auth(cookie, csrf))
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (502, "tv_unreachable"))
        self.assertEqual((await resp.json())["error"]["message"],
                         "No Roku answered at that address. Check that it is on.")

    async def test_pairing_a_saved_roku_again_clears_needs_pairing_and_keeps_its_place(self):
        directory = self.state_dir()
        write_tvs(directory, (*TVS, TvConfig("den", "Den", "192.0.2.50", "", "", None, "roku")))
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=directory)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        tvs = (await (await client.get("/api/tvs", headers={"Cookie": cookie})).json())["tvs"]
        self.assertTrue(tvs[-1]["needsPairing"])
        pairing = (await (await client.post("/api/pairing", json={"id": "den"}, headers=headers)).json())["pairing"]
        self.assertEqual(pairing["protocol"], "roku")
        resp = await client.post(f"/api/pairing/{pairing['id']}/pin", json={"pin": "5678"}, headers=headers)
        self.assertEqual(resp.status, 200)
        self.assertFalse((await resp.json())["tvs"][-1]["needsPairing"])
        saved = read_tvs(directory)
        self.assertEqual([t.id for t in saved], ["living-room", "office", "den"])
        self.assertEqual((saved[-1].name, saved[-1].host, saved[-1].kind), ("Den", "192.0.2.50", "roku"))
        self.assertIsNotNone(saved[-1].airplay_credentials)

    async def test_closing_app_closes_open_pairing(self):
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        await client.post("/api/pairing", json={"name": "Den", "host": "192.0.2.21"},
                          headers=self.auth(cookie, csrf))
        await client.close()
        self.assertTrue(tv.pairings[0].closed)

    async def test_delete_tv_removes_it_and_refuses_last_unknown_and_in_use(self):
        directory = self.state_dir()
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=directory)
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.delete("/api/tvs/nope", headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (404, "unknown_tv"))
        await self.start_cast(client, cookie, csrf)
        resp = await client.delete("/api/tvs/living-room", headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (409, "tv_in_use"))
        await client.post("/api/stop", json={"streamId": self.relay.stream_id}, headers=headers)
        await self.status(client, cookie)  # the status poll is what marks the stopped cast as ended
        resp = await client.delete("/api/tvs/office", headers=headers)
        self.assertEqual(resp.status, 200)
        self.assertEqual([t["id"] for t in (await resp.json())["tvs"]], ["living-room"])
        self.assertEqual([t.id for t in read_tvs(directory)], ["living-room"])
        session = await (await client.get("/api/session", headers={"Cookie": cookie})).json()
        self.assertEqual(session["tvs"], [{"id": "living-room", "name": "Living Room", "kind": "appletv"}])
        resp = await client.delete("/api/tvs/living-room", headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (409, "last_tv"))

    async def test_an_empty_list_when_allowed_survives_a_restart_and_takes_a_first_tv(self):
        directory = self.state_dir()
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=directory, tvs=(), allow_no_tvs=True)
        cookie, csrf = await self.login(client)
        session = await (await client.get("/api/session", headers={"Cookie": cookie})).json()
        self.assertEqual((session["tvs"], session["allowNoTvs"]), ([], True))
        write_tvs(directory, TVS[:1])
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=directory, tvs=(), allow_no_tvs=True)
        cookie, csrf = await self.login(client)
        resp = await client.delete(f"/api/tvs/{TVS[0].id}", headers=self.auth(cookie, csrf))
        self.assertEqual((resp.status, await resp.json()), (200, {"tvs": []}))
        self.assertEqual(Path(directory, "tvs.json").read_text(encoding="utf-8").strip(), "[]")
        resp = await client.post("/api/cast", json={"tv": TVS[0].id, "url": "https://example.com/show"}, headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 400)
        with self.assertRaises(ConfigError):  # the same folder without the setting
            await self.start(FakeTv([TvState.IDLE]), state_dir=directory)

    async def test_delete_tv_right_after_stop_is_not_blocked_by_ended_cast(self):
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        await self.start_cast(client, cookie, csrf)
        await client.post("/api/stop", json={"streamId": self.relay.stream_id}, headers=headers)
        resp = await client.delete("/api/tvs/living-room", headers=headers)
        self.assertEqual(resp.status, 200)

    async def test_delete_tv_refused_while_it_is_being_repaired(self):
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/pairing", json={"id": "office"}, headers=headers)
        self.assertEqual(resp.status, 201)
        resp = await client.delete("/api/tvs/office", headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (409, "tv_in_use"))

    async def test_delete_tv_without_state_dir_is_unavailable(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cookie, csrf = await self.login(client)
        resp = await client.delete("/api/tvs/office", headers=self.auth(cookie, csrf))
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (503, "state_unavailable"))

    async def test_move_playing_cast_to_another_tv(self):
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        await self.start_cast(client, cookie, csrf)
        resp = await client.post("/api/cast/move", json={"tv": "living-room"}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (409, "same_tv"))
        resp = await client.post("/api/cast/move", json={"tv": "office"}, headers=headers)
        self.assertEqual(resp.status, 202)
        self.assertEqual((await resp.json())["cast"]["phase"], "moving")
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "playing"
                                      and d["cast"]["tv"]["id"] == "office")
        self.assertIsNone(data["cast"]["moveError"])
        self.assertEqual(tv.homed, ["living-room"])
        self.assertEqual(self.relay.stop_requests, [])

    async def test_tv_deleted_during_start_or_move_answers_unknown_tv(self):
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        manager = client.server.app[CAST]
        with mock.patch.object(manager, "start", side_effect=KeyError("office")):
            resp = await client.post("/api/cast", json=CAST_BODY, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "unknown_tv"))
        await self.start_cast(client, cookie, csrf)
        with mock.patch.object(manager, "move", side_effect=KeyError("office")):
            resp = await client.post("/api/cast/move", json={"tv": "office"}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "unknown_tv"))

    async def test_move_refusals(self):
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/cast/move", json={"tv": "office"}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (409, "not_playing"))
        await self.start_cast(client, cookie, csrf)
        resp = await client.post("/api/cast/move", json={"tv": "nope"}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "unknown_tv"))
        self.relay.stream_id = fakes._new_stream_id()
        resp = await client.post("/api/cast/move", json={"tv": "office"}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (409, "not_playing"))

    async def test_move_to_busy_tv_keeps_playing_on_old_tv(self):
        client = await self.start(FakeTv([TvState.IDLE], busy_tvs={"office"}), state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        await self.start_cast(client, cookie, csrf)
        stream_id = self.relay.stream_id
        resp = await client.post("/api/cast/move", json={"tv": "office"}, headers=self.auth(cookie, csrf))
        self.assertEqual(resp.status, 202)
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["moveError"] is not None)
        self.assertEqual(data["cast"]["phase"], "playing")
        self.assertEqual(data["cast"]["tv"]["id"], "living-room")
        self.assertEqual(data["cast"]["moveError"]["code"], "tv_busy")
        self.assertEqual(self.relay.stream_id, stream_id)
        self.assertEqual(self.relay.stop_requests, [])

    async def test_secrets_stay_out_of_responses_and_logs(self):
        directory = self.state_dir()
        tv = FakeTv([TvState.IDLE])
        client = await self.start(tv, state_dir=directory)
        texts = []
        with self.assertLogs("beamos_web", level="INFO") as logs:
            cookie, csrf = await self.login(client)
            headers = self.auth(cookie, csrf)
            await self.start_cast(client, cookie, csrf)
            resp = await client.post("/api/pairing", json={"name": "Kitchen TV", "host": "192.0.2.20"},
                                     headers=headers)
            texts.append(await resp.text())
            pairing_id = (await resp.json())["pairing"]["id"]
            texts.append(await (await client.post(f"/api/pairing/{pairing_id}/pin", json={"pin": "1234"},
                                                  headers=headers)).text())
            texts.append(await (await client.post("/api/password",
                                                  json={"current": PASSWORD, "new": NEW_PASSWORD},
                                                  headers=headers)).text())
            texts.append(await (await client.post("/api/cast/move", json={"tv": "office"},
                                                  headers=headers)).text())
            await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "playing"
                                   and d["cast"]["tv"]["id"] == "office")
        stored = Path(directory, "password-hash").read_text(encoding="utf-8").strip()
        blob = "\n".join(texts + logs.output)
        needles = [tv.pairings[0].credentials, "1234", PASSWORD, NEW_PASSWORD, stored, fakes.TOKEN,
                   cookie.split("=", 1)[1], csrf, "cred-lr", "cred-of", *self.relay.playlists]
        for needle in needles:
            self.assertNotIn(needle, blob)

    async def test_static_routes_serve_only_static_assets(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        js = await client.get("/static/app.js")
        self.assertEqual((js.status, js.headers["Content-Type"]), (200, "text/javascript; charset=utf-8"))
        css = await client.get("/static/app.css")
        self.assertEqual((css.status, css.headers["Content-Type"]), (200, "text/css; charset=utf-8"))
        for path in ("/static/index.html", "/static/..%2Fapp.py", "/static/nope.js"):
            with self.subTest(path=path):
                self.assertEqual((await client.get(path)).status, 404)
        svg = STATIC / "zz-test.svg"
        svg.write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")
        self.addCleanup(svg.unlink, missing_ok=True)
        resp = await client.get("/static/zz-test.svg")
        self.assertEqual((resp.status, resp.headers["Content-Type"]), (200, "image/svg+xml"))
        self.assertIn("Content-Security-Policy", resp.headers)
