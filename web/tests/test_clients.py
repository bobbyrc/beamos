"""Chromecast add and cast lifecycle, and the allowed-clients setting that the relay enforces on video requests."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import secrets
import stat
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, mock

from beamos_web.apikeys import digest
from beamos_web.config import TvConfig
from beamos_web.relay import RelayClient
from beamos_web.tv import TvState
from tests import fakes
from tests import test_app as ta
from tests import test_browser_settings as tbs
from tests.fakes import FakeTv

CHROMECAST = {"kind": "chromecast", "host": "192.0.2.40"}
CAST_NAMES = {"192.0.2.40": "Kitchen Chromecast", "192.0.2.41": "Den Chromecast"}
LIST = ["10.20.30.0/24"]
API_KEY = secrets.token_urlsafe(32)  # a project key for /api/v1, so the API routes can be called
API = {"Authorization": f"Bearer {API_KEY}"}
_make_config = tbs.make_config


def _keyed_config(api_url: str, state_dir: str | None = None):
    return dataclasses.replace(_make_config(api_url, state_dir), api_keys={"alpha": digest(API_KEY)})


class _Base(IsolatedAsyncioTestCase):
    state_dir = tbs.BrowserSettingsTests.state_dir
    start_cast = tbs.BrowserSettingsTests.start_cast
    login = ta.AppTests.login
    auth = staticmethod(ta.AppTests.auth)
    status = ta.AppTests.status
    wait_status = ta.AppTests.wait_status

    async def start(self, tv, *, state_dir=None):
        with mock.patch.object(tbs, "make_config", side_effect=_keyed_config):
            return await tbs.BrowserSettingsTests.start(self, tv, state_dir=state_dir)

    async def session(self, *, tv=None, state_dir="saved"):
        """Starts the app and logs in. state_dir "saved" gives a temp state dir; None gives no state dir."""
        tv = tv or FakeTv([TvState.IDLE], cast_names=CAST_NAMES)
        client = await self.start(tv, state_dir=self.state_dir() if state_dir == "saved" else state_dir)
        cookie, csrf = await self.login(client)
        self.tv = tv
        return client, cookie, csrf, self.auth(cookie, csrf)

    async def wait_playing(self, client, cookie, phase="playing"):
        return await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == phase)


class ChromecastTests(_Base):
    async def add(self, client, headers, body=CHROMECAST):
        return await client.post("/api/tvs", json=body, headers=headers)

    async def test_add_uses_the_device_name_and_saves_it(self):
        directory = self.state_dir()
        client, cookie, csrf, headers = await self.session(state_dir=directory)
        resp = await self.add(client, headers)
        self.assertEqual(resp.status, 201)
        added = {"id": "kitchen-chromecast", "name": "Kitchen Chromecast", "host": "192.0.2.40", "kind": "chromecast"}
        self.assertEqual((await resp.json())["tvs"][-1], dict(added, needsPairing=False))
        self.assertEqual(self.tv.identified, ["192.0.2.40"])
        saved = json.loads(Path(directory, "tvs.json").read_text(encoding="utf-8"))
        self.assertEqual(saved[-1], added)
        session = await (await client.get("/api/session", headers={"Cookie": cookie})).json()
        self.assertEqual(session["tvs"][-1], {"id": "kitchen-chromecast", "name": "Kitchen Chromecast",
                                              "kind": "chromecast"})

    async def test_given_name_is_used_and_blank_name_falls_back_to_device_name(self):
        client, _, _, headers = await self.session()
        resp = await self.add(client, headers, {"kind": "chromecast", "host": "192.0.2.40", "name": "  Den  "})
        self.assertEqual((await resp.json())["tvs"][-1]["name"], "Den")
        resp = await self.add(client, headers, {"kind": "chromecast", "host": "192.0.2.41", "name": "   "})
        self.assertEqual(resp.status, 201)
        self.assertEqual((await resp.json())["tvs"][-1], {"id": "den-chromecast", "name": "Den Chromecast",
                                                          "host": "192.0.2.41", "kind": "chromecast",
                                                          "needsPairing": False})

    async def test_refusals_are_invalid_tv(self):
        client, _, _, headers = await self.session(state_dir=self.state_dir())
        bodies = [
            {"kind": "chromecast", "host": "not-an-ip"},
            {"kind": "chromecast", "host": "192.0.2.10"},  # already saved
            {"kind": "chromecast", "host": "192.0.2.40", "name": "x" * 41},
            {"kind": "chromecast", "host": "192.0.2.40", "name": "living ROOM"},  # duplicates Living Room
            {"kind": "chromecast", "host": "192.0.2.40", "name": 5},
            {"host": "192.0.2.40"},
            {"kind": "appletv", "host": "192.0.2.40"},
            {"kind": "chromecast", "host": "192.0.2.40", "extra": 1},
        ]
        for body in bodies:
            with self.subTest(body=body):
                resp = await self.add(client, headers, body)
                self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "invalid_tv"))

    async def test_device_name_duplicating_a_saved_tv_is_refused(self):
        tv = FakeTv([TvState.IDLE], cast_names={"192.0.2.40": "living room"})
        client, _, _, headers = await self.session(tv=tv)
        resp = await self.add(client, headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "invalid_tv"))

    async def test_limit_is_checked_before_connecting(self):
        directory = self.state_dir()
        tvs = tuple(TvConfig(f"tv-{i}", f"TV {i}", f"192.0.2.{50 + i}", "id", "cred") for i in range(8))
        tbs.write_tvs(directory, tvs)
        client, _, _, headers = await self.session(state_dir=directory)
        resp = await self.add(client, headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (409, "tv_limit"))
        self.assertEqual(self.tv.identified, [])

    async def test_unreachable_address_is_502(self):
        client, _, _, headers = await self.session(state_dir=self.state_dir())
        resp = await self.add(client, headers, {"kind": "chromecast", "host": "192.0.2.99"})
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (502, "tv_unreachable"))

    async def test_without_state_dir_is_503(self):
        client, _, _, headers = await self.session(state_dir=None)
        resp = await self.add(client, headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (503, "state_unavailable"))

    async def test_special_addresses_are_refused_before_connecting(self):
        client, _, _, headers = await self.session(state_dir=self.state_dir())
        for host in ("127.0.0.1", "169.254.1.1", "224.0.0.1", "0.0.0.0", "255.255.255.255"):
            with self.subTest(host=host):
                resp = await self.add(client, headers, {"kind": "chromecast", "host": host})
                self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "invalid_tv"))
        self.assertEqual(self.tv.identified, [])

    async def test_pairing_a_chromecast_id_is_refused(self):
        client, _, _, headers = await self.session(state_dir=self.state_dir())
        await self.add(client, headers)
        resp = await client.post("/api/pairing", json={"id": "kitchen-chromecast"}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "invalid_tv"))

    async def test_kind_in_api_tv_list_and_cast_reply(self):
        client, cookie, _, headers = await self.session(state_dir=self.state_dir())
        await self.add(client, headers)
        tvs = (await (await client.get("/api/v1/tvs", headers=API)).json())["tvs"]
        self.assertEqual(tvs[-1], {"id": "kitchen-chromecast", "name": "Kitchen Chromecast", "kind": "chromecast"})
        resp = await client.post("/api/cast", json={"tv": "kitchen-chromecast", "url": "https://example.com/s"},
                                 headers=headers)
        self.assertEqual((await resp.json())["cast"]["tv"]["kind"], "chromecast")

    async def test_cast_to_chromecast_plays_the_plain_playlist(self):
        client, cookie, csrf, headers = await self.session(state_dir=self.state_dir())
        await self.add(client, headers)
        await client.post("/api/cast", json={"tv": "kitchen-chromecast", "url": "https://example.com/s"},
                          headers=headers)
        await self.wait_playing(client, cookie)
        self.assertEqual(self.tv.launched[-1], ("kitchen-chromecast", self.relay.playlists[-1]))

    async def test_stop_ends_playback_on_the_chromecast(self):
        client, cookie, csrf, headers = await self.session(state_dir=self.state_dir())
        await self.add(client, headers)
        await client.post("/api/cast", json={"tv": "kitchen-chromecast", "url": "https://example.com/s"},
                          headers=headers)
        await self.wait_playing(client, cookie)
        resp = await client.post("/api/stop", json={"streamId": self.relay.stream_id}, headers=headers)
        self.assertEqual(resp.status, 200)
        await ta.wait_for(lambda: "kitchen-chromecast" in self.tv.ended)

    async def test_move_chromecast_to_apple_tv_and_back(self):
        client, cookie, csrf, headers = await self.session(state_dir=self.state_dir())
        await self.add(client, headers)
        await client.post("/api/cast", json={"tv": "kitchen-chromecast", "url": "https://example.com/s"},
                          headers=headers)
        await self.wait_playing(client, cookie)
        resp = await client.post("/api/cast/move", json={"tv": "office"}, headers=headers)
        self.assertEqual(resp.status, 202)
        await self.wait_status(client, cookie, lambda d: d["cast"]["tv"]["id"] == "office"
                               and d["cast"]["phase"] == "playing")
        self.assertIn("kitchen-chromecast", self.tv.homed)
        resp = await client.post("/api/cast/move", json={"tv": "kitchen-chromecast"}, headers=headers)
        self.assertEqual(resp.status, 202)
        await self.wait_status(client, cookie, lambda d: d["cast"]["tv"]["id"] == "kitchen-chromecast"
                               and d["cast"]["phase"] == "playing")
        self.assertEqual(self.tv.launched[-1][0], "kitchen-chromecast")

    async def test_busy_chromecast_fails_the_cast(self):
        tv = FakeTv([TvState.IDLE], cast_names=CAST_NAMES, busy_tvs={"kitchen-chromecast"})
        client, cookie, _, headers = await self.session(tv=tv, state_dir=self.state_dir())
        await self.add(client, headers)
        await client.post("/api/cast", json={"tv": "kitchen-chromecast", "url": "https://example.com/s"},
                          headers=headers)
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "failed")
        self.assertEqual(data["cast"]["error"]["code"], "tv_busy")

    async def test_unreachable_chromecast_fails_the_cast(self):
        client, cookie, _, headers = await self.session(state_dir=self.state_dir())
        await self.add(client, headers)
        self.tv.unreachable = True
        await client.post("/api/cast", json={"tv": "kitchen-chromecast", "url": "https://example.com/s"},
                          headers=headers)
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "failed")
        self.assertEqual(data["cast"]["error"]["code"], "tv_unreachable")

    async def test_delete_reply_lists_kind(self):
        client, _, _, headers = await self.session(state_dir=self.state_dir())
        await self.add(client, headers)
        resp = await client.delete("/api/tvs/kitchen-chromecast", headers=headers)
        self.assertEqual(resp.status, 200)
        self.assertEqual([t["kind"] for t in (await resp.json())["tvs"]], ["appletv", "appletv"])


class ClientsTests(_Base):
    async def put(self, client, headers, restrict, clients):
        return await client.put("/api/settings/clients", json={"restrict": restrict, "clients": clients},
                                headers=headers)

    async def test_default_is_unrestricted_and_applied(self):
        client, cookie, _, _ = await self.session(state_dir=self.state_dir())
        data = await (await client.get("/api/settings/clients", headers={"Cookie": cookie})).json()
        self.assertEqual(data, {"restrict": False, "clients": [], "applied": True})

    async def test_restrict_sends_list_plus_every_saved_tv_host(self):
        client, _, _, headers = await self.session(state_dir=self.state_dir())
        resp = await self.put(client, headers, True, LIST)
        self.assertEqual(resp.status, 200)
        self.assertEqual(await resp.json(), {"restrict": True, "clients": LIST, "applied": True})
        self.assertEqual(self.relay.clients, ["10.20.30.0/24", "192.0.2.10", "192.0.2.11"])

    async def test_restrict_off_sends_null(self):
        client, cookie, _, headers = await self.session(state_dir=self.state_dir())
        await self.put(client, headers, True, LIST)
        resp = await self.put(client, headers, False, [])
        self.assertEqual(await resp.json(), {"restrict": False, "clients": [], "applied": True})
        self.assertIsNone(self.relay.clients)

    async def test_bad_setting_is_refused_and_nothing_is_sent(self):
        client, _, _, headers = await self.session(state_dir=self.state_dir())
        clients_bodies = [
            ["10.20.30.256"], ["127.0.0.1"], ["169.254.1.1"], ["224.0.0.1"], ["10.20.30.1", "10.20.30.1"],
            [f"10.1.{i}.1" for i in range(33)], ["10.20.30.5/24"], ["not-an-ip"],
        ]
        for clients in clients_bodies:
            with self.subTest(clients=clients[:2]):
                resp = await self.put(client, headers, True, clients)
                self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "invalid_clients"))
        for body in ({"restrict": True}, {"clients": []}, {"restrict": "yes", "clients": []},
                     {"restrict": 1, "clients": []}, {"restrict": True, "clients": "10.20.30.1"},
                     {"restrict": True, "clients": [], "extra": 1}):
            with self.subTest(body=body):
                resp = await client.put("/api/settings/clients", json=body, headers=headers)
                self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (400, "invalid_clients"))
        self.assertEqual(self.relay.clients_puts, [])

    async def test_without_state_dir_is_503(self):
        client, _, _, headers = await self.session(state_dir=None)
        resp = await self.put(client, headers, True, LIST)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (503, "state_unavailable"))

    async def test_saved_privately_and_read_back_by_a_new_app(self):
        directory = self.state_dir()
        client, _, _, headers = await self.session(state_dir=directory)
        await self.put(client, headers, True, ["10.20.30.0/24", "192.168.1.20"])
        path = Path(directory, "clients.json")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        restarted, cookie, _, _ = await self.session(state_dir=directory)
        data = await (await restarted.get("/api/settings/clients", headers={"Cookie": cookie})).json()
        self.assertEqual(data, {"restrict": True, "clients": ["10.20.30.0/24", "192.168.1.20"], "applied": False})

    async def test_relay_offline_still_saves_and_reports_not_applied(self):
        client, cookie, _, headers = await self.session(state_dir=self.state_dir())
        self.relay.clients_status = 503
        resp = await self.put(client, headers, True, LIST)
        self.assertEqual(resp.status, 200)
        self.assertEqual(await resp.json(), {"restrict": True, "clients": LIST, "applied": False})
        data = await (await client.get("/api/settings/clients", headers={"Cookie": cookie})).json()
        self.assertEqual(data, {"restrict": True, "clients": LIST, "applied": False})

    async def test_adding_and_deleting_tvs_updates_the_relay_at_once(self):
        client, _, _, headers = await self.session(state_dir=self.state_dir())
        await self.put(client, headers, True, LIST)
        await client.post("/api/tvs", json=CHROMECAST, headers=headers)
        self.assertEqual(self.relay.clients, ["10.20.30.0/24", "192.0.2.10", "192.0.2.11", "192.0.2.40"])
        resp = await client.delete("/api/tvs/office", headers=headers)
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.relay.clients, ["10.20.30.0/24", "192.0.2.10", "192.0.2.40"])

    async def test_pairing_a_tv_while_restricted_updates_the_relay(self):
        client, _, _, headers = await self.session(state_dir=self.state_dir())
        await self.put(client, headers, True, LIST)
        pairing = (await (await client.post("/api/pairing", json={"name": "Den", "host": "192.0.2.21"},
                                            headers=headers)).json())["pairing"]
        resp = await client.post(f"/api/pairing/{pairing['id']}/pin", json={"pin": "1234"}, headers=headers)
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.relay.clients, ["10.20.30.0/24", "192.0.2.10", "192.0.2.11", "192.0.2.21"])

    async def test_concurrent_saves_leave_the_relay_on_the_last_saved_setting(self):
        client, cookie, _, headers = await self.session(state_dir=self.state_dir())
        original = RelayClient.put_clients
        pushes = []

        async def slow_first(relay, clients):
            pushes.append(clients)
            if len(pushes) == 1:
                await asyncio.sleep(0.2)  # the older push is the slow one
            await original(relay, clients)

        with mock.patch.object(RelayClient, "put_clients", slow_first):
            await asyncio.gather(self.put(client, headers, True, ["10.20.30.0/24"]),
                                 self.put(client, headers, True, ["10.0.4.0/24"]))
        saved = await (await client.get("/api/settings/clients", headers={"Cookie": cookie})).json()
        self.assertEqual(self.relay.clients, saved["clients"] + ["192.0.2.10", "192.0.2.11"])

    async def test_restart_puts_the_list_back_before_a_cast(self):
        client, cookie, _, headers = await self.session(state_dir=self.state_dir())
        await self.put(client, headers, True, LIST)
        self.relay.clients = None  # the relay restarted and forgot its list
        before = len(self.relay.clients_puts)
        await self.start_cast(client, cookie, headers["X-CSRF-Token"])
        self.assertEqual(self.relay.clients, ["10.20.30.0/24", "192.0.2.10", "192.0.2.11"])
        self.assertGreater(len(self.relay.clients_puts), before)

    async def test_cast_refused_when_list_cannot_be_applied_while_restricted(self):
        client, cookie, _, headers = await self.session(state_dir=self.state_dir())
        await self.put(client, headers, True, LIST)
        self.relay.clients_status = 503
        resp = await client.post("/api/cast", json={"tv": "living-room", "url": "https://example.com/s"},
                                 headers=headers)
        self.assertEqual(resp.status, 202)
        data = await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "failed")
        self.assertEqual(data["cast"]["error"]["code"], "clients_not_applied")
        self.assertEqual(self.tv.launched, [])

    async def test_cast_plays_when_unrestricted_even_if_relay_refuses_the_list(self):
        client, cookie, _, headers = await self.session(state_dir=self.state_dir())
        self.relay.clients_status = 503
        await client.post("/api/cast", json={"tv": "living-room", "url": "https://example.com/s"}, headers=headers)
        await self.wait_playing(client, cookie)
        self.assertEqual(self.tv.launched[-1][0], "living-room")

    async def test_api_routes_are_not_restricted_by_the_list(self):
        client, _, _, headers = await self.session(state_dir=self.state_dir())
        await self.put(client, headers, True, ["10.9.9.0/24"])
        self.assertEqual((await client.get("/api/v1/tvs", headers=API)).status, 200)
        resp = await client.post("/api/v1/casts", json={"tvId": "living-room", "url": "https://example.com/s"},
                                 headers=API)
        self.assertEqual(resp.status, 202)

    async def test_no_secret_in_responses_or_logs(self):
        client, cookie, csrf, headers = await self.session(state_dir=self.state_dir())
        responses = []
        with self.assertLogs("beamos_web", level="INFO") as logs:
            responses.append(await self.put(client, headers, True, LIST))
            responses.append(await client.post("/api/tvs", json=CHROMECAST, headers=headers))
            responses.append(await client.get("/api/settings/clients", headers={"Cookie": cookie}))
            responses.append(await client.get("/api/session", headers={"Cookie": cookie}))
            responses.append(await client.get("/api/tvs", headers={"Cookie": cookie}))
            responses.append(await client.get("/api/v1/tvs", headers=API))
        texts = [await r.text() for r in responses]
        for text in texts + logs.output:
            self.assertNotIn(fakes.TOKEN, text)
            self.assertNotIn(API_KEY, text)
            self.assertNotIn("cred-", text)
        for line in logs.output:
            self.assertNotIn("10.20.30.0", line)  # addresses are never logged
