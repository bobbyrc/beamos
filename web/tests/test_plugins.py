import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

import beamos_web
from beamos_web.app import create_app
from beamos_web.config import ConfigError
from beamos_web.plugins import PluginApi, PluginError, load_plugins, plugins_dir
from beamos_web.tv import TvState
from tests import test_app as ta
from tests.fakes import FakeTv, SyntheticRelay

DEMO = textwrap.dedent('''\
    from aiohttp import web

    API_VERSION = 1


    def setup(api):
        async def open_route(request):
            return web.json_response({"ran": True})

        async def relay_state(request):
            async with api.relay("GET", "/streams/current") as resp:
                return web.json_response({"status": resp.status, "body": await resp.json()})

        async def relay_fail(request):
            return api.relay_failed(api.RelayError("relay_unreachable"))

        async def echo(request):
            return web.json_response(await api.read_json(request))

        api.add_route("GET", "/api/demo", open_route)
        api.add_route("POST", "/api/demo", open_route)
        api.add_route("GET", "/api/demo/relay", relay_state)
        api.add_route("GET", "/api/demo/relay-fail", relay_fail)
        api.add_route("POST", "/api/demo/echo", echo)
        api.add_css("demo.css")
        api.add_js("demo.js")
''')
DEMO_STATIC = {"demo.css": "body {}\n", "demo.js": "window.demo = true;\n"}


def make_plugin(root: Path, name: str, source: str | None = DEMO, static: dict[str, str] | None = None) -> Path:
    web = root / name / "web"
    (web / "static").mkdir(parents=True)
    if source is not None:
        (web / "plugin.py").write_text(source, encoding="utf-8")
    for file, text in (static if static is not None else DEMO_STATIC).items():
        (web / "static" / file).write_text(text, encoding="utf-8")
    return root / name


def page_plugin(name: str) -> str:
    return f'API_VERSION = 1\n\n\ndef setup(api):\n    api.add_css("{name}.css")\n    api.add_js("{name}.js")\n'


def login_headers(cookie: str, csrf: str, origin: str = ta.ORIGIN) -> dict[str, str]:
    return {"Cookie": cookie, "Origin": origin, "X-CSRF-Token": csrf}


class PluginLoadTests(unittest.TestCase):
    def test_plugins_dir_default_env_and_relative_refused(self):
        default = Path(beamos_web.__file__).resolve().parent.parent / "plugins"
        self.assertEqual(plugins_dir({}), default)
        self.assertEqual(default.name, "plugins")
        self.assertEqual(plugins_dir({"BEAMOS_PLUGINS_DIR": ""}), default)
        self.assertEqual(plugins_dir({"BEAMOS_PLUGINS_DIR": "/opt/beamos/plugins"}), Path("/opt/beamos/plugins"))
        with self.assertRaises(ConfigError):
            plugins_dir({"BEAMOS_PLUGINS_DIR": "plugins"})

    def test_missing_none_and_plain_entries_load_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(load_plugins(None), [])
            self.assertEqual(load_plugins(Path(root, "missing")), [])
            Path(root, "README").write_text("notes", encoding="utf-8")
            Path(root, "relay-only").mkdir()
            Path(root, "relay-only", "relay.cjs").write_text("// relay", encoding="utf-8")
            self.assertEqual(load_plugins(Path(root)), [])

    def test_unreadable_plugins_directory_is_one_line(self):
        with tempfile.TemporaryDirectory() as root:
            loop, file = Path(root, "loop"), Path(root, "file")
            loop.symlink_to(loop)
            file.write_text("", encoding="utf-8")
            for path in (loop, file):
                with self.subTest(path=path.name), self.assertRaisesRegex(PluginError, "^Can't read the plugins directory$"):
                    load_plugins(path)

    def test_bad_names_are_refused_and_named(self):
        for name in ("Bad", "1x", "a_b", "x" * 33):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as root:
                make_plugin(Path(root), name)
                with self.assertRaises(PluginError) as caught:
                    load_plugins(Path(root))
                self.assertIn(name, str(caught.exception))

    def test_broken_plugins_stop_startup_with_one_line_naming_them(self):
        cases = {
            "apiver": "API_VERSION = 2\n\n\ndef setup(api):\n    pass\n",
            "nover": "def setup(api):\n    pass\n",
            "nosetup": "API_VERSION = 1\n",
            "asyncsetup": "API_VERSION = 1\n\n\nasync def setup(api):\n    pass\n",
            "twoline": 'API_VERSION = 1\nraise RuntimeError("first\\nsecond")\n',
            "setupfail": 'API_VERSION = 1\n\n\ndef setup(api):\n    raise ValueError("no\\nway")\n',
            "syntax": "API_VERSION = 1\n\n\ndef setup(api:\n",
            "noplugin": None,
        }
        for name, source in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as root:
                make_plugin(Path(root), name, source=source)
                with self.assertRaises(PluginError) as caught:
                    load_plugins(Path(root))
                self.assertIn(name, str(caught.exception))
                self.assertNotIn("\n", str(caught.exception))

    def test_symlinks_that_leave_the_directory_are_refused(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            root, outside = Path(root), Path(outside)
            make_plugin(outside, "elsewhere")
            (root / "linked").symlink_to(outside / "elsewhere")
            with self.assertRaises(PluginError) as caught:
                load_plugins(root)
            self.assertIn("linked", str(caught.exception))
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            root, outside = Path(root), Path(outside)
            make_plugin(root, "demo", source=None)
            (outside / "plugin.py").write_text(DEMO, encoding="utf-8")
            (root / "demo" / "web" / "plugin.py").symlink_to(outside / "plugin.py")
            with self.assertRaises(PluginError):
                load_plugins(root)
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            root, outside = Path(root), Path(outside)
            make_plugin(root, "demo", source=DEMO, static={})
            (root / "demo" / "web" / "static").rmdir()
            (root / "demo" / "web" / "static").symlink_to(outside)
            with self.assertRaises(PluginError):
                load_plugins(root)

    def test_static_file_symlink_outside_is_refused_by_add_css(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            static = Path(root, "static")
            static.mkdir()
            Path(outside, "secret.css").write_text("x", encoding="utf-8")
            (static / "secret.css").symlink_to(Path(outside, "secret.css"))
            api = PluginApi("demo", static, error=None, read_json=None, relay=None, relay_failed=None)
            with self.assertRaises(ValueError):
                api.add_css("secret.css")
            with self.assertRaises(ValueError):
                api.add_js("missing.js")

    def test_bad_routes_and_handlers_are_refused(self):
        api = PluginApi("demo", Path("."), error=None, read_json=None, relay=None, relay_failed=None)

        async def handler(request):
            return None

        def sync_handler(request):
            return None

        for method, path, fn in (("GET", "/other", handler), ("GET", "/api/../x", handler),
                                 ("*", "/api/x", handler), ("GET", "/api/x", sync_handler)):
            with self.subTest(method=method, path=path), self.assertRaises(ValueError):
                api.add_route(method, path, fn)
        self.assertEqual(api.routes, [])

    def test_plugin_error_is_a_config_error(self):
        self.assertTrue(issubclass(PluginError, ConfigError))

    def test_route_clashes_with_core_or_itself_are_refused(self):
        handler = "async def handler(request):\n    return None\n\n\n"
        cases = {
            "core": 'api.add_route("GET", "/api/status", handler)',
            "pattern": 'api.add_route("DELETE", "/api/tvs/x", handler)',
            "self": 'api.add_route("GET", "/api/y/a", handler)\n    api.add_route("GET", "/api/y/{b}", handler)',
        }
        for label, calls in cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as root:
                source = f"API_VERSION = 1\n\n\n{handler}def setup(api):\n    {calls}\n"
                make_plugin(Path(root), "demo", source=source, static={})
                with self.assertRaises(PluginError) as caught:
                    create_app(ta.make_config("http://beamos"), FakeTv([TvState.IDLE]), plugins_dir=Path(root))
                self.assertIn("demo", str(caught.exception))
                self.assertNotIn("\n", str(caught.exception))

    def test_two_plugins_clash_with_each_other(self):
        with tempfile.TemporaryDirectory() as root:
            shared = ('from aiohttp import web\n\nAPI_VERSION = 1\n\n\nasync def handler(request):\n'
                      '    return web.json_response({})\n\n\ndef setup(api):\n    api.add_route("GET", "/api/shared", handler)\n')
            make_plugin(Path(root), "a", source=shared, static={})
            make_plugin(Path(root), "b", source=shared, static={})
            with self.assertRaises(PluginError) as caught:
                create_app(ta.make_config("http://beamos"), FakeTv([TvState.IDLE]), plugins_dir=Path(root))
            self.assertIn("plugin a", str(caught.exception))


class PluginAppTests(IsolatedAsyncioTestCase):
    async def start(self, plugins: Path | None, relay=None):
        relay = relay or SyntheticRelay()
        relay_server = TestServer(relay.app())
        await relay_server.start_server()
        self.addAsyncCleanup(relay_server.close)
        session = aiohttp.ClientSession()
        self.addAsyncCleanup(session.close)
        config = ta.make_config(str(relay_server.make_url("")).rstrip("/"))
        app = create_app(config, FakeTv([TvState.IDLE]), relay_session=session, ready_timeout=0.5,
                         poll_interval=0.01, plugins_dir=plugins)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def login(self, client):
        resp = await client.post("/api/login", json={"password": ta.PASSWORD}, headers={"Origin": ta.ORIGIN})
        self.assertEqual(resp.status, 204)
        cookie = resp.headers["Set-Cookie"].split(";")[0]
        session = await client.get("/api/session", headers={"Cookie": cookie})
        return cookie, (await session.json())["csrfToken"]

    async def test_no_plugins_page_has_no_plugin_references(self):
        client = await self.start(None)
        text = await (await client.get("/")).text()
        self.assertNotIn("/plugins/", text)

    async def test_plugin_files_are_served_with_static_headers_and_404_otherwise(self):
        with tempfile.TemporaryDirectory() as root:
            make_plugin(Path(root), "demo", static={**DEMO_STATIC, "tool.py": "print(1)\n"})
            client = await self.start(Path(root))
            resp = await client.get("/plugins/demo/demo.css")
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.content_type, "text/css")
            static = await client.get("/static/app.css")
            for header in ("Content-Security-Policy", "X-Content-Type-Options", "Referrer-Policy", "Cache-Control"):
                self.assertEqual(resp.headers.get(header), static.headers.get(header))
            for path in ("/plugins/demo/..%2Fplugin.py", "/plugins/demo/%2e%2e%2fplugin.py", "/plugins/demo/plugin.py",
                         "/plugins/nobody/demo.css", "/plugins/demo/nothing.css", "/plugins/demo/tool.py"):
                with self.subTest(path=path):
                    self.assertEqual((await client.get(path)).status, 404)

    async def test_symlink_added_after_startup_is_404(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            make_plugin(Path(root), "demo")
            Path(outside, "late.css").write_text("x", encoding="utf-8")
            client = await self.start(Path(root))
            (Path(root, "demo", "web", "static", "late.css")).symlink_to(Path(outside, "late.css"))
            self.assertEqual((await client.get("/plugins/demo/late.css")).status, 404)

    async def test_page_lists_plugin_assets_between_the_app_files(self):
        with tempfile.TemporaryDirectory() as root:
            make_plugin(Path(root), "a", source=page_plugin("a"), static={"a.css": "", "a.js": ""})
            make_plugin(Path(root), "b", source=page_plugin("b"), static={"b.css": "", "b.js": ""})
            client = await self.start(Path(root))
            text = await (await client.get("/")).text()
            order = [text.index(part) for part in (
                "/static/app.css", "/plugins/a/a.css", "/plugins/b/b.css", "/static/app.js",
                "/plugins/a/a.js", "/plugins/b/b.js", "/static/settings.js")]
            self.assertEqual(order, sorted(order))

    async def test_plugin_scripts_come_after_the_device_files(self):
        with tempfile.TemporaryDirectory() as root:
            make_plugin(Path(root), "a", source=page_plugin("a"), static={"a.css": "", "a.js": ""})
            client = await self.start(Path(root))
            text = await (await client.get("/")).text()
            order = [text.index(part) for part in (
                "/static/app.js", "/static/devices/appletv.js", "/static/devices/firetv.js",
                "/plugins/a/a.js", "/static/settings.js")]
            self.assertEqual(order, sorted(order))

    async def test_plugin_routes_check_session_origin_and_csrf(self):
        with tempfile.TemporaryDirectory() as root:
            make_plugin(Path(root), "demo")
            client = await self.start(Path(root))
            self.assertEqual((await client.get("/api/demo")).status, 401)
            self.assertEqual((await client.post("/api/demo")).status, 401)
            cookie, csrf = await self.login(client)
            self.assertEqual((await client.get("/api/demo", headers={"Cookie": cookie})).status, 200)
            wrong_origin = await client.post("/api/demo", headers=login_headers(cookie, csrf, "http://evil.example"))
            self.assertEqual(wrong_origin.status, 403)
            wrong_csrf = await client.post("/api/demo", headers=login_headers(cookie, "nope"))
            self.assertEqual(wrong_csrf.status, 403)
            ok = await client.post("/api/demo", headers=login_headers(cookie, csrf))
            self.assertEqual(ok.status, 200)
            self.assertEqual(await ok.json(), {"ran": True})

    async def test_plugin_relay_read_json_and_relay_failed(self):
        with tempfile.TemporaryDirectory() as root:
            make_plugin(Path(root), "demo")
            client = await self.start(Path(root))
            cookie, csrf = await self.login(client)
            relay = await client.get("/api/demo/relay", headers={"Cookie": cookie})
            self.assertEqual(relay.status, 200)
            data = await relay.json()
            self.assertEqual(data["status"], 200)
            self.assertEqual(data["body"]["state"], "idle")
            failed = await client.get("/api/demo/relay-fail", headers={"Cookie": cookie})
            self.assertEqual(failed.status, 502)
            self.assertEqual((await failed.json())["error"]["code"], "relay_unreachable")
            refused = await client.post("/api/demo/echo", json=[1, 2], headers=login_headers(cookie, csrf))
            self.assertEqual(refused.status, 400)
            echoed = await client.post("/api/demo/echo", json={"a": 1}, headers=login_headers(cookie, csrf))
            self.assertEqual(await echoed.json(), {"a": 1})
