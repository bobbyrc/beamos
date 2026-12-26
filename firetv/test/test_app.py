"""Beamos' real side against the TV's real side, which runs on plain Java (TestTv.java). Loopback only; test.sh starts it."""

import asyncio
import http.server
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from beamos_web.devices import firetvlink as link
from beamos_web.tv import ApprovalError, TvNeedsPairing

HOST = "127.0.0.1"
VECTORS = Path(__file__).resolve().parents[1] / "vectors.txt"
URL = "http://192.0.2.1:18763/" + "ab" * 32 + "/player"
HEAD = "X-Beamos: 1\r\nHost: 127.0.0.1:18790\r\n"


class AppTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tv = subprocess.Popen([os.environ["JAVA"], "-cp", os.environ["CLASSES"], "io.github.bobbyrc.beamos.tv.TestTv", str(VECTORS)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        self.addCleanup(self.end)
        self.assertEqual(self.tv.stdout.readline(), "example right\n")
        self.port = int(self.tv.stdout.readline())

    def end(self):
        self.tv.stdin.close()
        self.assertEqual(self.tv.wait(10), 0)
        self.tv.stdout.close()

    def tell(self, command):
        self.tv.stdin.write(command + "\n")
        self.tv.stdin.flush()
        return self.tv.stdout.readline().strip()

    async def pair(self, name="Beamos im B\u00fcro \U0001f4fa"):
        return (await link.pair(HOST, self.tell("open"), name, self.port))[1]

    async def order(self, keys, path, **form):
        return await link.order(HOST, keys, path, form, self.port)

    async def start(self, name="Beamos"):
        own = link.ec.generate_private_key(link.ec.SECP256R1())
        status, _, body = await link._send(HOST, self.port, "POST", "/v1/pair/start", {"key": link.public_bytes(own).hex(), "name": name})
        return status, own, link.read_form(body)

    async def finish(self, attempt, proof=b"\0" * 32):
        return (await link._send(HOST, self.port, "POST", "/v1/pair/finish", {"attempt": attempt, "proof": proof.hex()}))[0]

    async def raw(self, keys, path, number, nonce=b"n" * 16, body=b""):
        proof = link.order_proof(keys, "POST", path, number, nonce, body)
        return await link._send(HOST, self.port, "POST", path, body, {
            "X-Beamos-Pairing": keys.pairing.hex(), "X-Beamos-Number": number.hex(), "X-Beamos-Nonce": nonce.hex(), "X-Beamos-Proof": proof.hex()})

    def http(self, text):
        """The status of the answer to these bytes; None when there is no answer."""
        with socket.create_connection((HOST, self.port), 8) as s:
            s.sendall(text.encode("latin-1"))
            try:
                line = s.makefile("rb").readline()
            except ConnectionResetError:
                return None
        return int(line.split()[1]) if line else None

    async def test_pairing_orders_and_a_restart(self):
        keys = await self.pair()
        self.assertEqual(self.tell("shown"), "paired Beamos im B\u00fcro \U0001f4fa")
        self.assertEqual((self.tell("code"), self.tell("stored")), ("null", "1"))
        self.assertEqual(await self.order(keys, "/v1/state"), (200, {"playing": "none", "app": "test"}))
        self.assertEqual(await self.order(keys, "/v1/play", url=URL, takeover="1"), (200, {}))
        self.assertEqual(self.tell("shown"), URL)
        self.assertEqual((await self.order(keys, "/v1/state"))[1]["playing"], "yours")
        self.assertEqual(await self.order(keys, "/v1/stop"), (200, {}))
        self.assertEqual(self.tell("shown"), "nothing")
        self.tell("restart")
        self.assertEqual((await self.order(keys, "/v1/state"))[1]["playing"], "none")
        self.assertEqual((await self.order(keys, "/v1/forget"))[0], 200)
        with self.assertRaises(TvNeedsPairing):
            await self.order(keys, "/v1/state")
        self.assertEqual(self.tell("stored"), "0")

    async def test_addresses_and_forms_that_the_app_refuses(self):
        keys = await self.pair()
        self.tell("open")
        for url in ("https" + URL[4:], URL + "?x=1", URL + "\n", URL[:-7], URL.replace(":18763", ""), URL.replace("18763", "65536"),
                    URL.replace("18763", "01234"), URL.replace("192.0.2.1", "user@192.0.2.1"), URL.replace("ab", "AB"), "file:///etc/hosts"):
            self.assertEqual(await self.order(keys, "/v1/play", url=url, takeover="1"), (400, {"error": "url"}), url)
        self.assertEqual(await self.order(keys, "/v1/play", url=URL), (400, {"error": "form"}))
        self.assertEqual(await self.order(keys, "/v1/play", url=URL, takeover="2"), (400, {"error": "form"}))
        self.assertTrue(self.tell("shown").startswith("paired"))

    async def test_two_servers(self):
        first, second = await self.pair("One"), await self.pair("Two")
        await self.order(first, "/v1/play", url=URL, takeover="0")
        self.assertEqual(await self.order(second, "/v1/play", url=URL, takeover="0"), (409, {"error": "busy"}))
        await self.order(second, "/v1/stop")
        self.assertEqual((self.tell("shown"), (await self.order(second, "/v1/state"))[1]["playing"]), (URL, "other"))
        other = URL.replace("ab", "cd")
        await self.order(second, "/v1/play", url=other, takeover="1")
        self.assertEqual((self.tell("shown"), (await self.order(first, "/v1/state"))[1]["playing"]), (other, "other"))
        self.tell("ended -1")  # the end of the first video arrives late
        self.assertEqual((await self.order(second, "/v1/state"))[1]["playing"], "yours")
        self.tell("ended 0")
        self.assertEqual((await self.order(second, "/v1/state"))[1]["playing"], "none")
        await self.order(second, "/v1/play", url=other, takeover="0")
        await self.order(second, "/v1/forget")
        self.assertEqual(self.tell("shown"), "nothing")

    async def test_the_person_removes_a_pairing_on_the_tv(self):
        first, second = await self.pair("One"), await self.pair("Two")
        await self.order(first, "/v1/play", url=URL, takeover="1")
        self.assertEqual(self.tell("names"), "[One, Two]")
        self.tell("remove first")
        self.assertEqual((self.tell("names"), self.tell("shown")), ("[Two]", "nothing"))
        with self.assertRaises(TvNeedsPairing):
            await self.order(first, "/v1/state")
        self.assertEqual((await self.order(second, "/v1/state"))[0], 200)

    async def test_only_the_eight_pairings_used_last_stay(self):
        all_keys = [await self.pair(f"Beamos {i}") for i in range(8)]
        await self.order(all_keys[0], "/v1/state")
        number = (await link.hello(HOST, self.port)).number
        self.assertEqual((await self.raw(all_keys[1], "/v1/state", b"\0" * 16))[0], 409)  # not a use
        await self.pair("Beamos 8")
        self.assertEqual((await self.order(all_keys[0], "/v1/state"))[0], 200)
        with self.assertRaises(TvNeedsPairing):
            await self.order(all_keys[1], "/v1/state")
        self.assertNotEqual(number, (await link.hello(HOST, self.port)).number)

    async def test_repeated_changed_and_late_orders(self):
        keys = await self.pair()
        await self.order(keys, "/v1/play", url=URL, takeover="1")
        number = (await link.hello(HOST, self.port)).number
        first = await self.raw(keys, "/v1/stop", number)
        self.assertEqual(first[0], 200)
        self.assertEqual(await self.raw(keys, "/v1/stop", number), first)
        self.assertEqual((await self.raw(keys, "/v1/stop", number, nonce=b"m" * 16))[0], 409)
        number = (await link.hello(HOST, self.port)).number
        self.tell("skip 19000")
        self.assertEqual((await self.raw(keys, "/v1/stop", number))[0], 200)
        number = (await link.hello(HOST, self.port)).number
        self.tell("skip 10000")
        self.assertNotEqual((await link.hello(HOST, self.port)).number, number)
        self.tell("skip 10000")
        self.assertEqual((await self.raw(keys, "/v1/stop", number))[0], 409)
        wrong = link.Keys(keys.tv, keys.pairing, b"\0" * 32, keys.answer)
        self.assertEqual((await self.raw(wrong, "/v1/stop", number))[0], 401)
        unknown = link.Keys(keys.tv, b"\0" * 16, keys.order, keys.answer)
        self.assertEqual((await self.raw(unknown, "/v1/stop", number))[0], 401)

    async def test_many_copies_of_one_order_run_once(self):
        keys = await self.pair()
        number = (await link.hello(HOST, self.port)).number
        answers = await asyncio.gather(*(self.raw(keys, "/v1/state", number) for _ in range(4)))
        self.assertEqual(len(set(answers)), 1)
        self.assertEqual(answers[0][0], 200)

    async def test_wrong_codes(self):
        code = self.tell("open")
        for _ in range(5):
            with self.assertRaises(ApprovalError) as caught:
                await link.pair(HOST, "AAAAAAAA", "Beamos", self.port)
            self.assertEqual(caught.exception.code, "wrong_code")
        with self.assertRaises(ApprovalError) as caught:
            await link.pair(HOST, code, "Beamos", self.port)
        self.assertEqual(caught.exception.code, "too_many_tries")
        self.assertEqual((self.tell("code"), self.tell("stored")), (code, "0"))
        self.tell("skip 60000")
        await link.pair(HOST, code, "Beamos", self.port)

    async def test_the_life_of_codes_and_attempts(self):
        self.assertEqual((await self.start())[0], 410)
        code = self.tell("open")
        attempt = (await self.start())[2]["attempt"]
        self.tell("skip 30000")
        self.assertEqual(await self.finish(attempt), 410)
        old = (await self.start())[2]["attempt"]
        new = (await self.start())[2]["attempt"]
        self.assertEqual(await self.finish(old), 410)
        self.assertEqual(await self.finish("00"), 400)
        self.assertEqual(await self.finish(new), 403)
        self.assertEqual(await self.finish(new), 410)
        self.tell("skip 240000")
        attempt = (await self.start())[2]["attempt"]
        self.tell("skip 29000")
        self.assertEqual(self.tell("code"), code)
        self.tell("skip 1000")
        self.assertNotEqual(self.tell("code"), code)
        self.assertEqual(await self.finish(attempt), 410)

    async def test_a_pairing_that_never_gives_an_order_is_not_kept(self):
        code = self.tell("open")
        real = link.order

        async def late(*args, **kwargs):
            self.tell("skip 60000")
            return await real(*args, **kwargs)

        with patch.object(link, "order", late), self.assertRaisesRegex(Exception, "did not finish"):
            await link.pair(HOST, code, "Beamos", self.port)
        self.assertEqual((self.tell("stored"), self.tell("code")), ("0", code))

    async def test_keys_and_names_that_are_not_valid(self):
        self.tell("open")
        good = link.public_bytes(link.ec.generate_private_key(link.ec.SECP256R1())).hex()
        for key, name in (("04" + "01" * 64, "Beamos"), (good.upper(), "Beamos"), (good[:-2], "Beamos"), (good, ""), (good, "x" * 41), (good, "a\nb"), (good, "\u202eb")):
            self.assertEqual((await link._send(HOST, self.port, "POST", "/v1/pair/start", {"key": key, "name": name}))[0], 400)
        self.assertEqual((await self.start("\U0001f4fa" * 40))[0], 200)
        for body in (b"key=" + good.encode() + b"&name=%ff", b"key=" + good.encode() + b"&name=a&name=b", b"key=" + good.encode() + b"&name=%z1",
                     b"key=" + good.encode() + b"&name=a&", b"key=" + good.encode() + b"&name=a&=b"):
            self.assertEqual((await link._send(HOST, self.port, "POST", "/v1/pair/start", body))[0], 400, body)

    def test_requests_that_are_not_ours(self):
        for text, status in (
            ("GET /v1/hello HTTP/1.1\r\n" + HEAD + "\r\n", 200),
            ("GET /v1/hello HTTP/1.1\r\nHost: 127.0.0.1:18790\r\n\r\n", 403),
            ("GET /v1/hello HTTP/1.1\r\nX-Beamos: 1\r\nHost: tv.example:18790\r\n\r\n", 403),
            ("GET /v1/hello HTTP/1.1\r\nX-Beamos: 1\r\n\r\n", 403),
            ("GET /v1/hello HTTP/1.1\r\n" + HEAD + "X-BEAMOS: 1\r\n\r\n", 400),
            ("GET /v1/hello?x HTTP/1.1\r\n" + HEAD + "\r\n", 404),
            ("GET /v1/stop HTTP/1.1\r\n" + HEAD + "\r\n", 404),
            ("POST /v1/hello HTTP/1.1\r\n" + HEAD + "Content-Length: 0\r\n\r\n", 404),
            ("POST /v1/other HTTP/1.1\r\n" + HEAD + "Content-Length: 0\r\n\r\n", 404),
            ("POST /v1/stop HTTP/1.1\r\n" + HEAD + "Content-Length: 0\r\n\r\n", 400),
            ("POST /v1/stop HTTP/1.1\r\n" + HEAD + "\r\n", 400),
            ("POST /v1/stop HTTP/1.1\r\n" + HEAD + "Transfer-Encoding: chunked\r\n\r\n", 400),
            ("POST /v1/stop HTTP/1.1\r\n" + HEAD + "Content-Length: 2049\r\n\r\n", 413),
            ("POST /v1/stop HTTP/1.1\r\n" + HEAD + "Content-Length: 99999999999\r\n\r\n", 413),
            ("GET /v1/hello HTTP/1.1\r\n" + HEAD + "X_Y: 1\r\n\r\n", 200),
            ("GET /v1/hello HTTP/1.1\r\n" + HEAD + "A: " + "x" * 4096, 413),
            ("nonsense\r\n\r\n", 400),
        ):
            self.assertEqual(self.http(text), status, text[:80])

    async def test_silent_clients_do_not_keep_others_out(self):
        silent = [socket.create_connection((HOST, self.port), 8) for _ in range(4)]
        self.addCleanup(lambda: [s.close() for s in silent])
        await asyncio.sleep(0.3)
        self.assertIsNone(self.http("GET /v1/hello HTTP/1.1\r\n" + HEAD + "\r\n"))  # a fifth of the same address
        start = asyncio.get_running_loop().time()
        silent[0].sendall(b"G")  # sending slowly does not help
        self.assertEqual(await asyncio.to_thread(silent[0].recv, 1), b"")
        self.assertLess(asyncio.get_running_loop().time() - start, 6)
        await asyncio.sleep(0.3)
        self.assertEqual((await link.hello(HOST, self.port)).name, "Living Room TV")

    @unittest.skipUnless(sys.platform == "linux", "other systems have only 127.0.0.1")
    async def test_many_addresses_do_not_keep_others_out(self):
        silent = [socket.create_connection((HOST, self.port), 8, (f"127.0.0.{2 + i // 4}", 0)) for i in range(32)]
        self.addCleanup(lambda: [s.close() for s in silent])
        await asyncio.sleep(0.3)
        self.assertEqual((await link.hello(HOST, self.port)).name, "Living Room TV")
        silent[0].settimeout(1)
        self.assertEqual(silent[0].recv(1), b"")  # the one that had waited longest

    def relay(self, port=0, status=200):
        """Beamos' player page: answers every request with this status until it is closed."""
        class Page(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.send_response(status)
                self.end_headers()
                self.server.asked += 1

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer((HOST, port), Page)
        server.asked = 0
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()

        def close():
            server.shutdown()
            thread.join()
            server.server_close()
        self.addCleanup(lambda: thread.is_alive() and close())
        return server, close

    def until(self, true):
        end = time.monotonic() + 8
        while not true():
            self.assertLess(time.monotonic(), end)
            time.sleep(0.02)

    def asked_again(self, server):
        """A whole check has begun and ended after this call."""
        asked = server.asked
        self.until(lambda: server.asked >= asked + 3)

    def watch(self, server):
        self.tell(f"watch http://{HOST}:{server.server_port}/{'ab' * 32}/player")
        self.asked_again(server)

    def test_a_beamos_that_is_gone_for_5_minutes(self):
        server, close = self.relay()
        self.watch(server)
        close()
        self.tell("skip 290000")
        time.sleep(0.3)
        self.assertEqual(self.tell("shown"), "nothing")
        self.tell("skip 10000")
        self.until(lambda: self.tell("shown") == "gone")

    def test_a_beamos_that_was_started_again_and_does_not_know_the_video(self):
        server, close = self.relay()
        self.watch(server)
        close()
        self.asked_again(self.relay(server.server_port, 404)[0])
        self.tell("skip 300000")
        self.until(lambda: self.tell("shown") == "gone")

    def test_a_beamos_that_is_back_in_time_gets_5_new_minutes(self):
        server, close = self.relay()
        self.watch(server)
        for _ in range(3):
            close()
            self.tell("skip 290000")
            time.sleep(0.3)
            server, close = self.relay(server.server_port)
            self.asked_again(server)
        self.assertEqual(self.tell("shown"), "nothing")

    def test_a_long_pause(self):
        server, _ = self.relay()
        self.watch(server)
        for _ in range(3):
            self.tell("skip 7200000")
            self.asked_again(server)
        self.assertEqual(self.tell("shown"), "nothing")


if __name__ == "__main__":
    unittest.main()
