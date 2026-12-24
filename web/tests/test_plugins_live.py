import asyncio
import os
import py_compile
import sys
import tempfile
import unittest
from importlib.util import cache_from_source
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from beamos_web.config import ConfigError
from beamos_web.plugins import LivePlugins, PluginError, load_plugin, store_dir

LIVE = web.AppKey("live", LivePlugins)
HELPERS = {"error": None, "read_json": None, "relay": None, "relay_failed": None}
PAGE = ('<html>\n  <script src="/static/app.js" defer></script>\n'
        '  <script src="/static/settings.js" defer></script>\n</html>\n')
MTIME = 1_700_000_000

HELLO = '''\
import asyncio

from aiohttp import web

API_VERSION = 1
VERSION = "__VERSION__"
ENTERED = asyncio.Event()
RELEASE = asyncio.Event()


async def slow(request):
    ENTERED.set()
    await RELEASE.wait()
    return web.json_response({"version": VERSION})


def setup(api):
    async def hello(request):
        return web.json_response({"version": VERSION, "id": request.match_info["id"]})

    api.add_route("GET", "/api/hello/{id}", hello)
    api.add_route("POST", "/api/hello/{id}", hello)
    api.add_route("GET", "/api/slow", slow)
    api.add_js("hello.js")
'''

ROUTE = '''\
from aiohttp import web

API_VERSION = 1


def setup(api):
    async def handler(request):
        return web.json_response({"plugin": "__NAME__"})

    api.add_route("GET", "__PATH__", handler)
'''


@web.middleware
async def plugin_routes(request, handler):
    # Same as app.py: core routes win; plugin routes answer what core does not have.
    if request.match_info.http_exception is None:
        return await handler(request)
    match = await request.app[LIVE].resolve(request)
    failure = match.http_exception
    if failure is None:
        request.match_info.update(match)
        return await match.handler(request)
    if failure.status == 405 and request.match_info.http_exception.status == 404:
        raise failure
    return await handler(request)


async def core_route(request):
    return web.json_response({"core": True})


class LivePluginsTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "plugins"
        self.app = web.Application(middlewares=[plugin_routes])
        self.app.router.add_get("/api/core", core_route)
        self.live = LivePlugins(self.app.router, lambda method, handler: handler, PAGE, [])
        self.app[LIVE] = self.live
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def write_plugin(self, name, source):
        web_dir = self.root / name / "web"
        (web_dir / "static").mkdir(parents=True, exist_ok=True)
        (web_dir / "plugin.py").write_text(source, encoding="utf-8")
        (web_dir / "static" / "hello.js").write_text("window.hello = true;\n", encoding="utf-8")
        return web_dir / "plugin.py"

    def hello(self, version="one"):
        self.write_plugin("hello", HELLO.replace("__VERSION__", version))
        return load_plugin(self.root, "hello", HELPERS)

    def route(self, name, path):
        self.write_plugin(name, ROUTE.replace("__NAME__", name).replace("__PATH__", path))
        return load_plugin(self.root, name, HELPERS)

    async def get_json(self, path, method="GET"):
        async with self.client.request(method, path) as resp:
            body = await resp.json() if resp.content_type == "application/json" else None
            return resp.status, body

    async def test_route_appears_after_show_and_is_gone_after_removal(self):
        hello = self.hello()
        self.live.show({"hello": hello})
        self.assertEqual(await self.get_json("/api/hello/x"), (200, {"version": "one", "id": "x"}))
        self.assertIs(sys.modules["beamos_plugin_hello"], hello._module)

        self.live.show({})
        self.assertEqual((await self.get_json("/api/hello/x"))[0], 404)
        self.assertNotIn("beamos_plugin_hello", sys.modules)

    async def test_updated_code_runs_even_with_same_size_mtime_and_a_planted_pycache(self):
        plugin_py = self.write_plugin("hello", HELLO.replace("__VERSION__", "one"))
        planted = Path(self.root.parent) / "planted.py"
        planted.write_text(HELLO.replace("__VERSION__", "two"), encoding="utf-8")
        os.utime(planted, (MTIME, MTIME))
        py_compile.compile(str(planted), cfile=cache_from_source(str(plugin_py)), doraise=True)
        os.utime(plugin_py, (MTIME, MTIME))
        self.live.show({"hello": load_plugin(self.root, "hello", HELPERS)})
        self.assertEqual((await self.get_json("/api/hello/x"))[1]["version"], "one")

        plugin_py.write_text(HELLO.replace("__VERSION__", "two"), encoding="utf-8")
        os.utime(plugin_py, (MTIME, MTIME))
        self.live.show({"hello": load_plugin(self.root, "hello", HELPERS)})
        self.assertEqual((await self.get_json("/api/hello/x"))[1]["version"], "two")

    async def test_clash_with_core_changes_nothing(self):
        hello = self.hello()
        self.live.show({"hello": hello})
        before = (dict(self.live.installed), self.live.page, dict(self.live.static))
        clash = self.route("clash", "/api/core")
        with self.assertRaisesRegex(PluginError, "Plugin clash"):
            self.live.show({"hello": hello, "clash": clash})
        self.assertEqual((dict(self.live.installed), self.live.page, dict(self.live.static)), before)
        self.assertIs(sys.modules["beamos_plugin_hello"], hello._module)
        self.assertEqual((await self.get_json("/api/hello/x"))[0], 200)
        self.assertEqual((await self.get_json("/api/core"))[1], {"core": True})

    async def test_clash_with_another_plugin_names_the_new_one(self):
        hello = self.hello()
        self.live.show({"hello": hello})
        before = (dict(self.live.installed), self.live.page, dict(self.live.static))
        world = self.route("world", "/api/hello/{name}")
        with self.assertRaisesRegex(PluginError, "Plugin world: route GET /api/hello/{name} clashes with plugin hello"):
            self.live.show({"hello": hello, "world": world})
        self.assertEqual((dict(self.live.installed), self.live.page, dict(self.live.static)), before)
        self.assertEqual((await self.get_json("/api/hello/x"))[1]["version"], "one")

    async def test_params_reach_the_handler(self):
        self.live.show({"hello": self.hello()})
        self.assertEqual((await self.get_json("/api/hello/abc-1"))[1]["id"], "abc-1")
        self.assertEqual((await self.get_json("/api/hello/abc", "POST"))[1]["id"], "abc")

    async def test_head_on_a_get_route_answers(self):
        self.live.show({"hello": self.hello()})
        async with self.client.head("/api/hello/x") as resp:
            self.assertEqual(resp.status, 200)

    async def test_wrong_method_on_a_plugin_route_is_405(self):
        self.live.show({"hello": self.hello()})
        self.assertEqual((await self.get_json("/api/hello/x", "PUT"))[0], 405)

    async def test_page_tags_follow_show(self):
        self.live.show({"hello": self.hello()})
        self.assertIn(b'<script src="/plugins/hello/hello.js" defer></script>', self.live.page)
        self.live.show({})
        self.assertNotIn(b"/plugins/hello/", self.live.page)
        self.assertIn(b'/static/settings.js', self.live.page)

    async def test_slow_request_finishes_with_the_old_code(self):
        old = self.hello("one")
        self.live.show({"hello": old})
        slow = asyncio.ensure_future(self.get_json("/api/slow"))
        await old._module.ENTERED.wait()

        new = self.hello("two")
        new._module.RELEASE.set()
        self.live.show({"hello": new})
        old._module.RELEASE.set()
        self.assertEqual((await slow)[1], {"version": "one"})
        self.assertEqual((await self.get_json("/api/slow"))[1], {"version": "two"})

    def test_store_dir(self):
        self.assertIsNone(store_dir({}))
        self.assertIsNone(store_dir({"BEAMOS_PLUGIN_STORE": ""}))
        self.assertEqual(store_dir({"BEAMOS_PLUGIN_STORE": "/var/lib/beamos/plugins"}),
                         Path("/var/lib/beamos/plugins"))
        with self.assertRaisesRegex(ConfigError, "BEAMOS_PLUGIN_STORE must be an absolute path"):
            store_dir({"BEAMOS_PLUGIN_STORE": "plugins"})


if __name__ == "__main__":
    unittest.main()
