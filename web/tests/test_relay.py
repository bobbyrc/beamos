import os
import shutil
from unittest import IsolatedAsyncioTestCase, skipIf

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from beamos_web.relay import RelayClient, RelayError
from tests.fakes import TOKEN, SyntheticRelay, serve_unix, short_socket_dir, unused_origin

URL = "https://example.com/show"


class RelayClientTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.relay = SyntheticRelay()
        self.server = TestServer(self.relay.app())
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.http = aiohttp.ClientSession()
        self.addAsyncCleanup(self.http.close)
        self.api = str(self.server.make_url("/")).rstrip("/")
        self.client = RelayClient(self.api, TOKEN, self.http, timeout=2.0)

    async def assert_relay_error(self, code, status, awaitable):
        with self.assertRaises(RelayError) as cm:
            await awaitable
        self.assertEqual(cm.exception.code, code)
        self.assertEqual(cm.exception.status, status)
        self.assertEqual(str(cm.exception), code)

    async def test_start_returns_validated_body(self):
        body = await self.client.start(URL)
        self.assertEqual(body["state"], "starting")
        self.assertTrue(body["streamId"].startswith("s-"))
        self.assertNotIn("playlistUrl", body)
        self.assertEqual(self.relay.received_urls, [URL])

    async def test_start_choice_sends_only_choice_id(self):
        choice_id = "a" * 32
        await self.client.start({"choiceId": choice_id})
        self.assertEqual(self.relay.received_choice_ids, [choice_id])
        self.assertEqual(self.relay.received_urls, [])

    async def test_start_choice_rejects_malformed_or_mixed_choice(self):
        for value in ({"choiceId": "x"}, {"choiceId": "a" * 32, "url": URL}, {"choiceId": "../" + "a" * 29}):
            with self.subTest(value=list(value)):
                await self.assert_relay_error("relay_rejected", None, self.client.start(value))

    async def test_start_status_mapping(self):
        cases = {409: "relay_busy", 400: "relay_rejected", 422: "relay_rejected", 500: "relay_bad_response"}
        for status, code in cases.items():
            with self.subTest(status=status):
                self.relay.start_status = status
                await self.assert_relay_error(code, status, self.client.start(URL))
        self.relay.start_status = None

    async def test_wrong_token_is_relay_auth(self):
        client = RelayClient(self.api, "wrong", self.http, timeout=2.0)
        await self.assert_relay_error("relay_auth", 401, client.start(URL))
        await self.assert_relay_error("relay_auth", 401, client.current())
        await self.assert_relay_error("relay_auth", 401, client.stop("s-x"))

    async def test_current_idle(self):
        self.assertEqual(await self.client.current(), {"state": "idle", "error": None})

    async def test_body_validation(self):
        bad = [
            "not json",
            "[]",
            '{"state": "bogus"}',
            '{"state": 5, "streamId": "s-1"}',
            '{"state": "starting", "error": null}',
            '{"state": "starting", "streamId": "", "error": null}',
            '{"state": "ready", "streamId": "s-1", "error": null}',
            '{"state": "starting", "streamId": "s-1", "error": 7}',
            '{"state": "starting", "streamId": "s-1", "playlistUrl": "http://x/live.m3u8"}',
            '{"state": "idle", "streamId": "s-1", "playlistUrl": "http://x/live.m3u8"}',
        ]
        for text in bad:
            with self.subTest(body=text):
                self.relay.next_response = (200, text)
                await self.assert_relay_error("relay_bad_response", None, self.client.current())
        self.relay.next_response = (200, '{"state": "starting", "streamId": "s-1", "error": null}')
        self.assertEqual((await self.client.current())["streamId"], "s-1")

    async def test_stop_matching_id_goes_idle(self):
        sid = (await self.client.start(URL))["streamId"]
        self.assertEqual((await self.client.stop(sid))["state"], "idle")
        self.assertEqual(self.relay.stop_requests, [sid])
        self.assertIsNone(self.relay.stream_id)

    async def test_stop_mismatched_id_is_stream_changed(self):
        sid = (await self.client.start(URL))["streamId"]
        await self.assert_relay_error("stream_changed", 409, self.client.stop("s-other"))
        self.assertEqual(self.relay.stream_id, sid)

    async def test_offline_relay_is_unreachable(self):
        client = RelayClient(unused_origin(), TOKEN, self.http, timeout=2.0)
        await self.assert_relay_error("relay_unreachable", None, client.start(URL))
        await self.assert_relay_error("relay_unreachable", None, client.current())
        await self.assert_relay_error("relay_unreachable", None, client.stop("s-x"))


@skipIf(os.name == "nt", "no Unix sockets")
class UnixSocketRelayTests(IsolatedAsyncioTestCase):
    """Real HTTP over a Unix socket, as the production service is reached."""

    async def asyncSetUp(self):
        self.relay = SyntheticRelay()
        self.dir = short_socket_dir()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "api.sock")
        self.runner = await serve_unix(self.relay.app(), self.path)
        self.addAsyncCleanup(self.runner.cleanup)
        self.http = aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=self.path))
        self.addAsyncCleanup(self.http.close)
        self.client = RelayClient("http://beamos", TOKEN, self.http, timeout=2.0)

    async def assert_relay_error(self, code, status, awaitable):
        with self.assertRaises(RelayError) as cm:
            await awaitable
        self.assertEqual(cm.exception.code, code)
        self.assertEqual(cm.exception.status, status)

    async def test_start_current_scoped_stop(self):
        started = await self.client.start(URL)
        self.assertEqual(started["state"], "starting")
        sid = started["streamId"]
        self.assertEqual((await self.client.current())["streamId"], sid)
        self.assertEqual((await self.client.stop(sid))["state"], "idle")
        self.assertIsNone(self.relay.stream_id)
        self.assertEqual(self.relay.received_urls, [URL])

    async def test_wrong_token_is_relay_auth(self):
        client = RelayClient("http://beamos", "wrong", self.http, timeout=2.0)
        await self.assert_relay_error("relay_auth", 401, client.current())

    async def test_stale_stop_is_stream_changed_and_stream_keeps_running(self):
        sid = (await self.client.start(URL))["streamId"]
        await self.assert_relay_error("stream_changed", 409, self.client.stop("s-stale"))
        self.assertEqual((await self.client.current())["streamId"], sid)
        self.assertEqual(self.relay.stream_id, sid)

    async def test_missing_socket_path_is_unreachable(self):
        missing = os.path.join(self.dir, "absent.sock")
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=missing)) as other:
            client = RelayClient("http://beamos", TOKEN, other, timeout=2.0)
            await self.assert_relay_error("relay_unreachable", None, client.current())

    async def test_socket_removed_after_cleanup_is_unreachable(self):
        await self.runner.cleanup()
        if os.path.exists(self.path):
            os.unlink(self.path)
        await self.assert_relay_error("relay_unreachable", None, self.client.current())

    async def test_redirect_is_bad_response_and_target_is_never_requested(self):
        hits = []

        async def redirect(request):
            return web.Response(status=302, headers={"Location": "/target"})

        async def target(request):
            hits.append(request.path)
            return web.json_response({"state": "idle", "error": None})

        app = web.Application()
        app.router.add_get("/streams/current", redirect)
        app.router.add_get("/target", target)
        runner = await serve_unix(app, os.path.join(self.dir, "redirect.sock"))
        self.addAsyncCleanup(runner.cleanup)
        async with aiohttp.ClientSession(
            connector=aiohttp.UnixConnector(path=os.path.join(self.dir, "redirect.sock"))
        ) as session:
            client = RelayClient("http://beamos", TOKEN, session, timeout=2.0)
            await self.assert_relay_error("relay_bad_response", 302, client.current())
        self.assertEqual(hits, [])




class RelayClientsTests(IsolatedAsyncioTestCase):
    asyncSetUp = RelayClientTests.asyncSetUp
    assert_relay_error = RelayClientTests.assert_relay_error

    async def test_get_clients_null_and_list(self):
        self.assertIsNone(await self.client.get_clients())
        self.relay.clients = ["10.20.30.125", "10.20.30.0/24"]
        self.assertEqual(await self.client.get_clients(), ["10.20.30.125", "10.20.30.0/24"])

    async def test_put_clients_round_trip(self):
        await self.client.put_clients(["10.20.30.0/24"])
        self.assertEqual(self.relay.clients, ["10.20.30.0/24"])
        self.assertEqual(await self.client.get_clients(), ["10.20.30.0/24"])
        await self.client.put_clients(None)
        self.assertIsNone(self.relay.clients)
        self.assertEqual(self.relay.clients_puts, [["10.20.30.0/24"], None])

    async def test_clients_wrong_token_is_relay_auth(self):
        client = RelayClient(self.api, "wrong", self.http, timeout=2.0)
        await self.assert_relay_error("relay_auth", 401, client.get_clients())
        await self.assert_relay_error("relay_auth", 401, client.put_clients(None))

    async def test_clients_other_status_is_bad_response(self):
        self.relay.clients_status = 503
        await self.assert_relay_error("relay_bad_response", 503, self.client.get_clients())
        await self.assert_relay_error("relay_bad_response", 503, self.client.put_clients(None))

    async def test_clients_bad_body_is_bad_response(self):
        for text in ('{"clients": "10.0.0.1"}', '{"clients": [1]}', '{}', '[]', 'not json'):
            with self.subTest(text=text):
                app = web.Application()
                app.router.add_route("*", "/clients", lambda r: web.Response(text=text, content_type="application/json"))
                server = TestServer(app)
                await server.start_server()
                self.addAsyncCleanup(server.close)
                client = RelayClient(str(server.make_url("/")).rstrip("/"), TOKEN, self.http, timeout=2.0)
                await self.assert_relay_error("relay_bad_response", None, client.get_clients())
                await self.assert_relay_error("relay_bad_response", None, client.put_clients(None))

    async def serve(self, handler):
        app = web.Application()
        app.router.add_route("*", "/plugins", handler)
        app.router.add_route("*", "/plugins/reload", handler)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        return RelayClient(str(server.make_url("/")).rstrip("/"), TOKEN, self.http, timeout=2.0)

    async def test_plugins_list_and_reload_are_cut_down_to_four_fields(self):
        body = {"plugins": [
            {"name": "hello", "source": "installed", "loaded": True, "error": None, "extra": 1},
            {"name": "bye", "source": "built-in", "loaded": False, "error": "line one\n\n  line   two"},
        ]}
        client = await self.serve(lambda request: web.json_response(body))
        expected = [
            {"name": "hello", "source": "installed", "loaded": True, "error": None},
            {"name": "bye", "source": "built-in", "loaded": False, "error": "line one line two"},
        ]
        self.assertEqual(await client.plugins(), expected)
        self.assertEqual(await client.reload_plugins(), expected)

    async def test_plugin_error_is_cut_to_300_characters(self):
        body = {"plugins": [{"name": "hello", "source": "installed", "loaded": False, "error": "x" * 500}]}
        client = await self.serve(lambda request: web.json_response(body))
        self.assertEqual(len((await client.plugins())[0]["error"]), 300)

    async def test_plugins_bad_body_is_bad_response(self):
        bad = ['{"plugins": {}}', '[]', '{"plugins": [1]}', '{"plugins": [{"name": "a", "source": "x", "loaded": true}]}',
               '{"plugins": [{"name": "a", "source": "built-in", "loaded": 1, "error": null}]}',
               '{"plugins": [{"name": "a", "source": "built-in", "loaded": true, "error": 5}]}', 'not json']
        for text in bad:
            with self.subTest(text=text):
                client = await self.serve(lambda request, text=text: web.Response(
                    text=text, content_type="application/json"))
                await self.assert_relay_error("relay_bad_response", None, client.plugins())
                await self.assert_relay_error("relay_bad_response", None, client.reload_plugins())

    async def test_reload_busy_and_other_status(self):
        client = await self.serve(lambda request: web.json_response({}, status=409))
        await self.assert_relay_error("relay_busy", 409, client.reload_plugins())
        await self.assert_relay_error("relay_bad_response", 409, client.plugins())
        client = await self.serve(lambda request: web.json_response({}, status=503))
        await self.assert_relay_error("relay_bad_response", 503, client.reload_plugins())

    async def test_plugins_wrong_token_is_relay_auth(self):
        app = web.Application()
        app.router.add_route("*", "/plugins", lambda request: web.json_response({"plugins": []}, status=401))
        app.router.add_route("*", "/plugins/reload", lambda request: web.json_response({}, status=403))
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        client = RelayClient(str(server.make_url("/")).rstrip("/"), TOKEN, self.http, timeout=2.0)
        await self.assert_relay_error("relay_auth", 401, client.plugins())
        await self.assert_relay_error("relay_auth", 403, client.reload_plugins())

    async def test_plugins_offline_is_unreachable(self):
        client = RelayClient(unused_origin(), TOKEN, self.http, timeout=2.0)
        await self.assert_relay_error("relay_unreachable", None, client.plugins())
        await self.assert_relay_error("relay_unreachable", None, client.reload_plugins())

    async def test_clients_offline_is_unreachable(self):
        client = RelayClient(unused_origin(), TOKEN, self.http, timeout=2.0)
        await self.assert_relay_error("relay_unreachable", None, client.get_clients())
        await self.assert_relay_error("relay_unreachable", None, client.put_clients(["10.20.30.1"]))
