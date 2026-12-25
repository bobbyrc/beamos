"""The saved and recent stream links: SavedState's rules and the /api/links routes."""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, mock

from beamos_web import state as state_module
from beamos_web.auth import hash_password
from beamos_web.state import LINKS_FILE, LinkRefused, SavedState, StateUnavailable
from beamos_web.tv import TvState
from tests import test_app as ta
from tests import test_browser_settings as tb
from tests.fakes import FakeTv

HASH = hash_password("correct horse battery")
SECRET = "tok-51c7e7"
URL = f"https://example.com/live.m3u8?token={SECRET}"
EMPTY = {"saved": [], "recent": []}


def url(n: int) -> str:
    return f"https://example.com/{n}"


class LinkStateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.file = Path(tmp.name, LINKS_FILE)
        self.state = self.open()

    def open(self) -> SavedState:
        return SavedState(self.dir, HASH, ta.TVS)

    def urls(self, key):
        return [link["url"] for link in self.state.links[key]]

    def refused(self, code, call, *args):
        before = json.dumps(self.state.links)
        with self.assertRaises(LinkRefused) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(json.dumps(self.state.links), before)

    def test_recent_is_newest_first_without_repeats_and_at_most_ten(self):
        for n in range(12):
            self.state.remember_link(url(n))
        self.assertEqual(self.urls("recent"), [url(n) for n in range(11, 1, -1)])
        kept = {link["url"]: link["id"] for link in self.state.links["recent"]}
        self.state.remember_link(url(5))
        self.assertEqual(self.urls("recent"), [url(n) for n in (5, 11, 10, 9, 8, 7, 6, 4, 3, 2)])
        self.assertEqual({link["url"]: link["id"] for link in self.state.links["recent"]}, kept)
        self.assertEqual(self.open().links, self.state.links)

    def test_file_is_private(self):
        self.state.remember_link(URL)
        self.assertEqual(stat.S_IMODE(os.stat(self.file).st_mode), 0o600)

    def test_a_saved_address_is_never_in_recent(self):
        self.state.remember_link(url(1))
        self.state.save_link("  Film \n night ", url(1))
        self.state.remember_link(url(1))
        self.assertEqual(self.urls("recent"), [])
        self.assertEqual([(link["name"], link["url"]) for link in self.state.links["saved"]], [("Film night", url(1))])
        self.refused("link_exists", self.state.save_link, "Again", url(1))

    def test_at_most_a_hundred_saved(self):
        for n in range(100):
            self.state.save_link(f"Link {n}", url(n))
        self.refused("link_limit", self.state.save_link, "One more", url(100))
        self.state.remove_link(self.state.links["saved"][0]["id"])
        self.state.save_link("One more", url(100))
        self.assertEqual(len(self.open().links["saved"]), 100)

    def test_name_and_address_limits(self):
        for name in ("", " \t", "x" * 81, None, 5, ["x"]):
            self.refused("invalid_name", self.state.save_link, name, url(1))
        for bad in ("ftp://example.com/", "example.com", "https://user:pw@example.com/", "https://example.com/" + "x" * 2048, None, 5):
            self.refused("invalid_url", self.state.save_link, "Name", bad)
        self.state.save_link("x" * 80, "https://example.com/".ljust(2048, "x"))
        self.refused("invalid_name", self.state.rename_link, self.state.links["saved"][0]["id"], "x" * 81)

    def test_rename_remove_and_clear(self):
        self.state.save_link("One", url(1))
        for n in (2, 3, 4):
            self.state.remember_link(url(n))
        saved = self.state.links["saved"][0]["id"]
        self.state.rename_link(saved, "First")
        self.assertEqual(self.state.links["saved"], [{"id": saved, "name": "First", "url": url(1)}])
        recent = self.state.links["recent"][1]["id"]
        self.refused("link_not_found", self.state.rename_link, recent, "Not a saved one")
        self.state.remove_link(recent)
        self.assertEqual(self.urls("recent"), [url(4), url(2)])
        self.refused("link_not_found", self.state.remove_link, recent)
        self.state.clear_recent_links()
        self.assertEqual((self.urls("saved"), self.urls("recent")), ([url(1)], []))
        self.state.remove_link(saved)
        self.assertEqual(self.open().links, EMPTY)

    def test_damaged_file_is_empty_and_logged_without_its_content(self):
        link = {"id": "0" * 16, "url": URL}
        damaged = [
            URL, "[]", "null", "[" * 100_000, json.dumps({"saved": []}), json.dumps({"saved": {}, "recent": []}),
            json.dumps({"saved": [link], "recent": []}), json.dumps({"saved": [], "recent": [URL]}),
            json.dumps({"saved": [], "recent": [link, link]}), json.dumps({"saved": [], "recent": [{**link, "id": []}]}),
            json.dumps({"saved": [], "recent": [{**link, "url": "javascript:alert(1)"}]}),
            json.dumps({"saved": [{**link, "name": "x" * 81}], "recent": []}),
            json.dumps({"saved": [], "recent": [{"id": f"{n:016x}", "url": url(n)} for n in range(11)]}),
        ]
        for text in damaged:
            with self.subTest(text=text[:60]):
                self.file.write_text(text, encoding="utf-8")
                with self.assertLogs("beamos_web", "WARNING") as logs:
                    self.assertEqual(self.open().links, EMPTY)
                self.assertNotIn(SECRET, "".join(logs.output))
        self.file.write_bytes(b"\xff\xfe")
        self.assertEqual(self.open().links, EMPTY)

    def test_failed_write_changes_nothing(self):
        self.state.save_link("One", url(1))
        self.state.remember_link(url(2))
        before, text = json.dumps(self.state.links), self.file.read_text(encoding="utf-8")
        saved = self.state.links["saved"][0]["id"]
        with mock.patch.object(os, "replace", side_effect=OSError("disk full")):
            for call in (lambda: self.state.save_link("Two", url(3)), lambda: self.state.rename_link(saved, "Uno"),
                         lambda: self.state.remove_link(saved), self.state.clear_recent_links):
                with self.assertRaises(OSError):
                    call()
            with self.assertLogs("beamos_web", "WARNING") as logs:
                self.state.remember_link(URL)
        self.assertNotIn(SECRET, "".join(logs.output))
        self.assertEqual(json.dumps(self.state.links), before)
        self.assertEqual(self.file.read_text(encoding="utf-8"), text)

    def test_without_a_directory(self):
        state = SavedState(None, HASH, ta.TVS)
        state.remember_link(url(1))
        self.assertEqual(state.links, EMPTY)
        with self.assertRaises(StateUnavailable):
            state.save_link("One", url(1))


class LinkRouteTests(IsolatedAsyncioTestCase):
    login = ta.AppTests.login
    auth = staticmethod(ta.AppTests.auth)
    status = ta.AppTests.status
    wait_status = ta.AppTests.wait_status
    start = tb.BrowserSettingsTests.start
    state_dir = tb.BrowserSettingsTests.state_dir

    async def links(self, client, cookie):
        resp = await client.get("/api/links", headers={"Cookie": cookie})
        self.assertEqual(resp.status, 200)
        return await resp.json()

    async def cast(self, client, headers, **body):
        return await client.post("/api/cast", json={"tv": "living-room", "url": URL, **body}, headers=headers)

    async def test_checks_session_origin_then_csrf(self):
        directory = self.state_dir()
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=directory)
        cookie, csrf = await self.login(client)
        self.assertEqual((await client.get("/api/links")).status, 401)
        for method, path, body in (("POST", "/api/links", {"name": "One", "url": URL}), ("PUT", "/api/links/" + "0" * 16, {"name": "One"}),
                                   ("DELETE", "/api/links/" + "0" * 16, None), ("DELETE", "/api/links/recent", None)):
            with self.subTest(method=method, path=path):
                for headers, status, code in (
                    ({"Origin": ta.ORIGIN, "X-CSRF-Token": csrf}, 401, "unauthorized"),
                    (self.auth(cookie, csrf, "http://evil.example"), 403, "csrf_failed"),
                    ({"Cookie": cookie, "Origin": ta.ORIGIN}, 403, "csrf_failed"),
                ):
                    resp = await client.request(method, path, json=body, headers=headers)
                    self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (status, code))
        self.assertFalse(Path(directory, LINKS_FILE).exists())

    async def test_every_session_sees_each_change(self):
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        other, _ = await self.login(client)
        headers = self.auth(cookie, csrf)
        resp = await client.post("/api/links", json={"name": "<b>One</b>", "url": URL}, headers=headers)
        self.assertEqual((resp.status, resp.headers["Cache-Control"]), (200, "no-store"))
        view = await resp.json()
        link = view["saved"][0]
        self.assertEqual((link["name"], link["url"], view["recent"]), ("<b>One</b>", URL, []))
        self.assertEqual(await self.links(client, other), view)
        resp = await client.put(f"/api/links/{link['id']}", json={"name": "Two"}, headers=headers)
        self.assertEqual((await resp.json())["saved"], [{**link, "name": "Two"}])
        resp = await client.delete(f"/api/links/{link['id']}", headers=headers)
        self.assertEqual(await resp.json(), EMPTY)

    async def test_refusals(self):
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        await client.post("/api/links", json={"name": "One", "url": URL}, headers=headers)
        for method, path, body, status, code in (
            ("POST", "/api/links", {"name": "Two", "url": URL}, 409, "link_exists"),
            ("POST", "/api/links", {"name": "", "url": url(1)}, 400, "invalid_name"),
            ("POST", "/api/links", {"name": "Two", "url": "nope"}, 400, "invalid_url"),
            ("POST", "/api/links", [], 400, "bad_request"),
            ("PUT", "/api/links/nope", {"name": "Two"}, 404, "link_not_found"),
            ("DELETE", "/api/links/nope", None, 404, "link_not_found"),
        ):
            resp = await client.request(method, path, json=body, headers=headers)
            self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (status, code))
        with mock.patch.object(state_module, "write_private", side_effect=OSError("disk full")):
            resp = await client.post("/api/links", json={"name": "Two", "url": url(1)}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (503, "state_unavailable"))
        self.assertEqual(len((await self.links(client, cookie))["saved"]), 1)

    async def test_only_an_accepted_cast_that_asks_for_it_is_remembered(self):
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        for body, status in (({"tv": "nope", "remember": True}, 400), ({"url": "nope", "remember": True}, 400), ({"remember": 1}, 202)):
            self.assertEqual((await self.cast(client, headers, **body)).status, status)
            self.assertEqual(await self.links(client, cookie), EMPTY)
        self.assertEqual((await self.cast(client, headers, remember=True)).status, 409)  # a cast is in progress
        self.assertEqual(await self.links(client, cookie), EMPTY)

    async def test_a_remembered_link_is_never_logged(self):
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        with self.assertLogs(level="DEBUG") as logs:
            self.assertEqual((await self.cast(client, headers, remember=True)).status, 202)
            view = await self.links(client, cookie)
            self.assertEqual([link["url"] for link in view["recent"]], [URL])
            await client.post("/api/links", json={"name": "One", "url": URL}, headers=headers)
            await client.post("/api/links", json={"name": "Two", "url": URL}, headers=headers)
            with mock.patch.object(state_module, "write_private", side_effect=OSError("disk full")):
                await client.delete("/api/links/recent", headers=headers)
            await self.wait_status(client, cookie, lambda d: d["cast"]["phase"] == "playing")
        self.assertNotIn(SECRET, "\n".join(logs.output))

    async def test_a_failed_write_does_not_fail_the_cast(self):
        client = await self.start(FakeTv([TvState.IDLE]), state_dir=self.state_dir())
        cookie, csrf = await self.login(client)
        with mock.patch.object(state_module, "write_private", side_effect=OSError("disk full")):
            self.assertEqual((await self.cast(client, self.auth(cookie, csrf), remember=True)).status, 202)
        self.assertEqual(await self.links(client, cookie), EMPTY)

    async def test_without_a_state_directory(self):
        client = await self.start(FakeTv([TvState.IDLE]))
        cookie, csrf = await self.login(client)
        headers = self.auth(cookie, csrf)
        self.assertEqual((await self.cast(client, headers, remember=True)).status, 202)
        self.assertEqual(await self.links(client, cookie), EMPTY)
        resp = await client.post("/api/links", json={"name": "One", "url": URL}, headers=headers)
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (503, "state_unavailable"))
