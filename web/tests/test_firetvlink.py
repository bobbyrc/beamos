"""firetv/PROTOCOL.md, Beamos' side: against the worked example and against tests/fake_firetvapp (loopback only)."""

import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric import ec

from beamos_web.devices import firetvlink as link
from beamos_web.tv import ApprovalError, PairError, TvNeedsPairing, TvUnreachable
from tests.fake_firetvapp import FakeFireTvApp

VECTORS = Path(__file__).resolve().parents[2] / "firetv" / "vectors.txt"
HOST = "127.0.0.1"
URL = "http://192.0.2.1:18763/" + "ab" * 32 + "/player"


def example() -> dict[str, str]:
    lines = VECTORS.read_text(encoding="utf-8").splitlines()
    return dict(line.split(" = ", 1) for line in lines if line and not line.startswith("#"))


class VectorTest(unittest.TestCase):
    def test_every_value_of_the_worked_example(self):
        v = example()
        beamos, tv = (ec.derive_private_key(int(v[f"{side} private key"], 16), ec.SECP256R1()) for side in ("beamos", "tv"))
        b, t = link.public_bytes(beamos), link.public_bytes(tv)
        self.assertEqual((b.hex(), t.hex()), (v["beamos public key"], v["tv public key"]))
        z = link.shared_secret(beamos, t)
        self.assertEqual(z, link.shared_secret(tv, b))
        self.assertEqual(z.hex(), v["shared secret"])
        h = link.transcript(b, v["beamos name"], t, bytes.fromhex(v["tv id"]), bytes.fromhex(v["attempt"]), v["tv name"])
        self.assertEqual(h.hex(), v["transcript"])
        finish, keys = link.derive(z, v["code"], h, bytes.fromhex(v["tv id"]))
        self.assertEqual(finish.hex(), v["finish proof"])
        self.assertEqual((keys.pairing.hex(), keys.order.hex(), keys.answer.hex()),
                         (v["pairing id"], v["order key"], v["answer key"]))
        order = link.order_proof(keys, v["order method"], v["order path"], bytes.fromhex(v["order number"]),
                                 bytes.fromhex(v["order nonce"]), v["order body"].encode())
        self.assertEqual(order.hex(), v["order proof"])
        self.assertEqual(link.answer_proof(keys, order, int(v["answer status"]), v["answer body"].encode()).hex(), v["answer proof"])

    def test_the_keys_are_not_in_a_repr(self):
        keys = link.Keys(b"tv", b"id", b"secret order", b"secret answer")
        self.assertNotIn("secret", repr(keys))


class CodeTest(unittest.TestCase):
    def test_lower_case_spaces_and_hyphens(self):
        for typed in ("K7MP4XQR", "k7mp-4xqr", " K7MP 4XQR "):
            self.assertEqual(link.read_code(typed), "K7MP4XQR")

    def test_a_character_that_no_code_has(self):
        for typed in ("K7MP4XQ0", "o7mp4xqr", "K7MP4XQ1", "i7mp4xqr"):
            with self.assertRaisesRegex(PairError, "no 0, O, 1 or I"):
                link.read_code(typed)

    def test_another_length_or_character(self):
        for typed in ("", "K7MP4XQ", "K7MP4XQRS", "K7MP4XQ!", "K7MP4XQ\u00c4"):
            with self.assertRaisesRegex(PairError, "8 letters and digits"):
                link.read_code(typed)


class FormTest(unittest.TestCase):
    def test_a_field_that_appears_twice(self):
        with self.assertRaises(ValueError):
            link.read_form(b"error=number&error=busy")

    def test_what_a_body_may_look_like(self):
        self.assertEqual(link.read_form(b"name=B%C3%BCro+1&code="), {"name": "B\u00fcro 1", "code": ""})
        self.assertEqual(link.read_form(b""), {})
        for body in (b"a=%zz", b"a=%ff", b"a=1&", b"&a=1", b"a", b"=1", b"a=1=2", b"a=\xc3\xbc", b"a=1\n",
                     b"&".join(b"a%d=1" % i for i in range(17))):
            with self.assertRaises(ValueError, msg=body):
                link.read_form(body)

    def test_a_key_that_is_not_on_the_curve(self):
        own = ec.generate_private_key(ec.SECP256R1())
        for other in (b"\x04" + b"\x01" * 64, link.public_bytes(own)[:33], b"\x00" * 65):
            with self.assertRaises(ValueError):
                link.shared_secret(own, other)


class LinkTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 0.0
        self.tv = FakeFireTvApp(clock=lambda: self.now)
        self.port = await self.tv.start()
        self.addAsyncCleanup(self.tv.stop)

    async def pair(self, code="k7mp-4xqr", name="Beamos at home"):
        return (await link.pair(HOST, code, name, self.port))[1]

    async def order(self, keys, path, form=None):
        return await link.order(HOST, keys, path, form, self.port)

    async def raw(self, keys, path, number, proved_path=None, nonce=b"n" * 16):
        """One order as an attacker could send it, with a proof made for proved_path."""
        proof = link.order_proof(keys, "POST", proved_path or path, number, nonce, b"")
        return await link._send(HOST, self.port, "POST", path, b"", {
            "X-Beamos-Pairing": keys.pairing.hex(), "X-Beamos-Number": number.hex(), "X-Beamos-Nonce": nonce.hex(),
            "X-Beamos-Proof": proof.hex()})

    async def number(self):
        return (await link.hello(HOST, self.port)).number

    async def test_pairing_and_orders(self):
        name, keys = await link.pair(HOST, "k7mp-4xqr", "Beamos at home", self.port)
        self.assertEqual((keys.tv, name), (self.tv.tv, "Living Room TV"))
        self.assertEqual(self.tv.keys, {keys.pairing: keys})
        self.assertEqual(self.tv.names[keys.pairing], "Beamos at home")
        self.assertEqual(await self.order(keys, "/v1/play", {"url": URL, "takeover": "1"}), (200, {}))
        self.assertEqual(self.tv.playing, (keys.pairing, URL))
        self.assertEqual((await self.order(keys, "/v1/state"))[1]["playing"], "yours")
        await self.order(keys, "/v1/stop")
        self.assertIsNone(self.tv.playing)

    async def test_a_wrong_code_stores_nothing(self):
        with self.assertRaises(ApprovalError) as caught:
            await self.pair("AAAAAAAA")
        self.assertEqual(caught.exception.code, "wrong_code")
        self.assertEqual((self.tv.wrong, self.tv.keys), (1, {}))

    async def test_a_name_that_the_tv_would_refuse(self):
        for name in ("", "x" * 41, "a\nb", "\ud800"):
            with self.assertRaisesRegex(PairError, "name of this Beamos"):
                await self.pair(name=name)

    async def test_no_code_on_the_screen(self):
        self.tv.code = None
        with self.assertRaises(ApprovalError) as caught:
            await self.pair()
        self.assertEqual(caught.exception.code, "code_expired")

    async def test_a_tv_that_does_not_know_the_code_is_not_paired(self):
        real = link._send

        async def says_yes(host, port, method, path, *args, **kwargs):
            if path == "/v1/pair/finish":
                return 200, "", b""
            return await real(host, port, method, path, *args, **kwargs)

        with patch.object(link, "_send", says_yes), self.assertRaisesRegex(PairError, "did not finish"):
            await self.pair()
        self.tv.edit = lambda path, status, body: (status, body + b"&more=1")
        with self.assertRaisesRegex(TvUnreachable, "not from the paired TV"):
            await self.pair()

    async def test_the_lost_answer_at_the_end_of_a_pairing(self):
        self.tv.lose_finish = True
        keys = await self.pair()
        self.assertEqual(self.tv.keys, {keys.pairing: keys})
        self.assertEqual(self.tv.accepted, ["/v1/state"])

    async def test_an_unknown_pairing_needs_pairing(self):
        keys = await self.pair()
        self.tv.keys.clear()
        with self.assertRaises(TvNeedsPairing):
            await self.order(keys, "/v1/stop")

    async def test_another_tv_at_the_address_gets_no_order(self):
        keys = await self.pair()
        self.tv.tv = b"x" * 16
        with self.assertRaisesRegex(TvUnreachable, "another TV"):
            await self.order(keys, "/v1/stop")

    async def test_a_changed_answer_is_refused(self):
        keys = await self.pair()
        for edit in (lambda path, status, body: (200, body + b"&app=9"), lambda path, status, body: (400, body)):
            self.tv.edit = edit
            with self.assertRaisesRegex(TvUnreachable, "not from the paired TV"):
                await self.order(keys, "/v1/state")

    async def test_an_old_answer_does_not_fit_a_new_order(self):
        keys = await self.pair()
        old = await link.hello(HOST, self.port)
        with patch.object(link, "hello", return_value=old):
            answers = []
            real = link._send

            async def record(*args, **kwargs):
                answers.append(await real(*args, **kwargs))
                return answers[-1]

            async def replay(*args, **kwargs):
                return answers[-1]

            with patch.object(link, "_send", record):
                await self.order(keys, "/v1/stop")
            with patch.object(link, "_send", replay), self.assertRaisesRegex(TvUnreachable, "not from the paired TV"):
                await self.order(keys, "/v1/stop")

    async def test_an_order_sent_twice_runs_once_and_gets_the_same_answer(self):
        keys = await self.pair()
        self.tv.accepted.clear()
        number = await self.number()
        first = await self.raw(keys, "/v1/stop", number)
        self.assertEqual(await self.raw(keys, "/v1/stop", number), first)
        self.assertEqual((first[0], self.tv.accepted), (200, ["/v1/stop"]))
        self.assertEqual((await self.raw(keys, "/v1/stop", number, nonce=b"m" * 16))[0], 409)

    async def test_an_order_held_back(self):
        keys = await self.pair()
        number = await self.number()
        self.now += 19
        self.assertEqual((await self.raw(keys, "/v1/stop", number))[0], 200)
        number = await self.number()
        self.now += 20
        await self.number()  # the replacement comes late, and still does not make the old one valid
        self.assertEqual((await self.raw(keys, "/v1/stop", number))[0], 409)

    async def test_an_order_for_one_path_is_not_valid_for_another(self):
        keys = await self.pair()
        self.assertEqual((await self.raw(keys, "/v1/forget", await self.number(), proved_path="/v1/stop"))[0], 401)

    async def test_a_number_that_another_order_used_is_asked_again(self):
        keys = await self.pair()
        with patch.object(link, "hello", return_value=link.Hello(self.tv.tv, "TV", b"\0" * 16, False)):
            self.assertEqual((await self.order(keys, "/v1/stop"))[0], 200)

    async def test_a_retry_does_not_replace_the_video_of_another_beamos(self):
        first = await self.pair()
        self.tv.code = "ABCDEFGH"
        second = await self.pair("ABCDEFGH", "Beamos in the office")
        await self.order(first, "/v1/play", {"url": URL, "takeover": "1"})
        self.assertEqual(await self.order(second, "/v1/play", {"url": URL, "takeover": "0"}), (409, {"error": "busy"}))
        await self.order(second, "/v1/stop")
        self.assertEqual((await self.order(second, "/v1/state"))[1]["playing"], "other")
        await self.order(second, "/v1/play", {"url": URL, "takeover": "1"})
        self.assertEqual(self.tv.playing[0], second.pairing)

    async def test_an_app_that_is_closed(self):
        await self.tv.stop()
        with self.assertRaises(TvUnreachable):
            await link.hello(HOST, self.port)

    async def test_an_answer_that_is_too_large(self):
        self.tv.name = "x" * 3000
        with self.assertRaises(TvUnreachable):
            await link.hello(HOST, self.port)


if __name__ == "__main__":
    unittest.main()
