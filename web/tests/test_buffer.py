"""The video buffer setting: saved here, enforced by the relay, and never a reason for a cast to fail."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from unittest import mock

import aiohttp

from beamos_web.relay import RelayClient, RelayError
from tests.fakes import TOKEN
from tests.test_clients import _Base

URL = "/api/settings/buffer"
RELAY = {"inUse": 256, "automatic": 256, "min": 64, "max": 512, "automaticSeconds": 120, "maxSeconds": 1800,
         "megabytes": None, "bitsPerSecond": None, "unlistedSeconds": None}


class BufferTests(_Base):
    async def put(self, client, headers, megabytes):
        return await client.put(URL, json={"megabytes": megabytes}, headers=headers)

    async def get(self, client, cookie):
        resp = await client.get(URL, headers={"Cookie": cookie})
        self.assertEqual(resp.status, 200)
        return await resp.json()

    async def refused(self, resp, status, code):
        self.assertEqual((resp.status, (await resp.json())["error"]["code"]), (status, code))

    async def test_default_is_automatic_and_a_size_is_saved_and_sent(self):
        directory = self.state_dir()
        client, cookie, _, headers = await self.session(state_dir=directory)
        self.assertEqual(await self.get(client, cookie),
                         {"megabytes": None, "applied": True, "supported": True, "relay": RELAY})
        resp = await self.put(client, headers, 512)
        self.assertEqual((resp.status, await resp.json()),
                         (200, {"megabytes": 512, "applied": True, "supported": True,
                                "relay": {**RELAY, "megabytes": 512, "inUse": 512}}))
        path = Path(directory, "buffer.json")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"megabytes": 512})
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        restarted, cookie, _, _ = await self.session(state_dir=directory)
        view = await self.get(restarted, cookie)  # with a new relay, which was not told yet
        self.assertEqual((view["megabytes"], view["applied"]), (512, False))

    async def test_back_to_automatic(self):
        client, cookie, _, headers = await self.session(state_dir=self.state_dir())
        await self.put(client, headers, 128)
        self.assertEqual((await self.put(client, headers, None)).status, 200)
        self.assertEqual(self.relay.buffer_puts, [128, None])
        self.assertIsNone((await self.get(client, cookie))["megabytes"])

    async def test_bad_sizes_are_refused_and_nothing_is_saved_or_sent(self):
        directory = self.state_dir()
        client, _, _, headers = await self.session(state_dir=directory)
        for body in ({"megabytes": 63}, {"megabytes": 513}, {"megabytes": 0}, {"megabytes": -1}, {"megabytes": "128"},
                     {"megabytes": 128.5}, {"megabytes": True}, {"megabytes": 10 ** 9}, {}, {"megabytes": 128, "x": 1}):
            with self.subTest(body=body):
                await self.refused(await client.put(URL, json=body, headers=headers), 400, "invalid_buffer")
        self.assertEqual(self.relay.buffer_puts, [])
        self.assertFalse(Path(directory, "buffer.json").exists())

    async def test_without_state_dir_is_503(self):
        client, _, _, headers = await self.session(state_dir=None)
        await self.refused(await self.put(client, headers, 128), 503, "state_unavailable")
        self.assertEqual(self.relay.buffer_puts, [])

    async def test_failed_save_keeps_the_old_size_and_sends_nothing(self):
        client, cookie, _, headers = await self.session(state_dir=self.state_dir())
        await self.put(client, headers, 128)
        with mock.patch("beamos_web.state.write_private", side_effect=OSError("disk full")):
            await self.refused(await self.put(client, headers, 512), 503, "state_unavailable")
        self.assertEqual(self.relay.buffer_puts, [128])
        self.assertEqual((await self.get(client, cookie))["megabytes"], 128)

    async def test_session_origin_and_csrf(self):
        client, cookie, csrf, headers = await self.session(state_dir=self.state_dir())
        self.assertEqual((await client.get(URL)).status, 401)
        for change, status in (({"Cookie": ""}, 401), ({"Origin": "https://evil.example"}, 403), ({"X-CSRF-Token": "no"}, 403)):
            with self.subTest(change=change):
                self.assertEqual((await self.put(client, {**headers, **change}, 128)).status, status)
        self.assertEqual(self.relay.buffer_puts, [])

    async def test_offline_relay_saves_and_reports_not_applied(self):
        client, cookie, _, headers = await self.session(state_dir=self.state_dir())
        self.relay.buffer_status = 503
        resp = await self.put(client, headers, 512)
        self.assertEqual((resp.status, await resp.json()),
                         (200, {"megabytes": 512, "applied": False, "supported": True, "relay": None}))

    async def test_a_restarted_relay_gets_the_size_again_before_a_cast(self):
        client, cookie, _, headers = await self.session(state_dir=self.state_dir())
        await self.put(client, headers, 512)
        self.relay.buffer = None  # the relay restarted and forgot it
        await self.start_cast(client, cookie, headers["X-CSRF-Token"])
        self.assertEqual(self.relay.buffer, 512)

    async def test_an_older_or_refusing_relay_does_not_break_a_cast(self):
        for status in (404, 400, 503):
            with self.subTest(status=status):
                client, cookie, _, headers = await self.session(state_dir=self.state_dir())
                self.relay.buffer_status = status
                await self.put(client, headers, 512)
                self.assertEqual((await self.get(client, cookie))["supported"], status != 404)
                await self.start_cast(client, cookie, headers["X-CSRF-Token"])
                self.assertEqual(self.tv.launched[-1][0], "living-room")

    async def test_concurrent_saves_leave_the_relay_on_the_last_saved_size(self):
        client, cookie, _, headers = await self.session(state_dir=self.state_dir())
        original = RelayClient.put_buffer
        pushes = []

        async def slow_first(relay, megabytes):
            pushes.append(megabytes)
            if len(pushes) == 1:
                await asyncio.sleep(0.2)
            return await original(relay, megabytes)

        with mock.patch.object(RelayClient, "put_buffer", slow_first):
            await asyncio.gather(self.put(client, headers, 64), self.put(client, headers, 128))
        self.assertEqual(self.relay.buffer, (await self.get(client, cookie))["megabytes"])

    async def test_a_damaged_file_counts_as_automatic(self):
        for text in ("{", "[]", '{"megabytes": "128"}', '{"megabytes": -5}', '{"megabytes": 128, "x": 1}'):
            with self.subTest(text=text):
                directory = self.state_dir()
                Path(directory, "buffer.json").write_text(text, encoding="utf-8")
                client, cookie, _, _ = await self.session(state_dir=directory)
                self.assertIsNone((await self.get(client, cookie))["megabytes"])

    async def test_a_strange_relay_answer_is_a_bad_response(self):
        await self.session()
        http = aiohttp.ClientSession()
        self.addAsyncCleanup(http.close)
        client = RelayClient(self.relay_url, TOKEN, http)
        for text in ("[]", "{}", json.dumps({**RELAY, "max": "512"}), json.dumps({**RELAY, "bitsPerSecond": 1.5})):
            with self.subTest(text=text):
                self.relay.next_response = (200, text)
                with self.assertRaises(RelayError) as caught:
                    await client.get_buffer()
                self.assertEqual(caught.exception.code, "relay_bad_response")
