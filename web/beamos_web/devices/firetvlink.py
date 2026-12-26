"""The messages between Beamos and its app on a TV: pairing and proved orders. firetv/PROTOCOL.md describes them."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode

import aiohttp
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from beamos_web.tv import ApprovalError, PairError, TvNeedsPairing, TvUnreachable

PORT = 18790
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8
ROUNDS = 200_000
MAX_BODY = 2048
TIMEOUT = 5.0
ORDER_TRIES = 3
FINISH_TIMEOUT = 20.0  # the TV computes PBKDF2 before it answers
_CURVE = ec.SECP256R1()
_FORM = re.compile(r"(?:(?:[A-Za-z0-9*._~+-]|%[0-9A-Fa-f]{2})+=(?:[A-Za-z0-9*._~+-]|%[0-9A-Fa-f]{2})*(?:&(?!$)|$))*", re.A)
_BAD_IN_NAME = re.compile("[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


class NoAnswer(TvUnreachable):
    """Nothing answered on the app's port."""


@dataclass(frozen=True)
class Keys:
    """What both sides keep of a pairing."""

    tv: bytes  # the TV's own id
    pairing: bytes
    order: bytes = field(repr=False)
    answer: bytes = field(repr=False)


@dataclass(frozen=True)
class Hello:
    """What the TV says about itself. Nothing proves it."""

    tv: bytes
    name: str
    number: bytes
    code: bool


def read_code(text: str) -> str:
    """The code as the TV has it, from what a person typed."""
    code = re.sub(r"[\s-]", "", text).upper()
    if re.search("[01OI]", code):
        raise PairError("The code has no 0, O, 1 or I. Check the TV and try again.")
    if len(code) != CODE_LENGTH or not set(code) <= set(ALPHABET):
        raise PairError("The code is the 8 letters and digits shown on the TV.")
    return code


def fields(*parts: bytes) -> bytes:
    return b"".join(len(part).to_bytes(4, "big") + part for part in parts)


def _mac(key: bytes, data: bytes) -> bytes:
    return hmac.digest(key, data, "sha256")


def public_bytes(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def shared_secret(key: ec.EllipticCurvePrivateKey, other: bytes) -> bytes:
    """Raises ValueError unless other is an uncompressed point on the curve."""
    if len(other) != 65 or other[0] != 4:
        raise ValueError("not an uncompressed point")
    return key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(_CURVE, other))


def transcript(beamos_key: bytes, beamos_name: str, tv_key: bytes, tv: bytes, attempt: bytes, tv_name: str) -> bytes:
    return hashlib.sha256(fields(b"beamos-tv/1 pairing", beamos_key, beamos_name.encode(), tv_key, tv, attempt,
                                 tv_name.encode())).digest()


def derive(secret: bytes, code: str, h: bytes, tv: bytes) -> tuple[bytes, Keys]:
    """The proof that ends the pairing, and the keys to keep."""
    slow = hashlib.pbkdf2_hmac("sha256", code.encode(), h, ROUNDS, 32)
    prk = _mac(h, secret + slow)

    def key(label: bytes) -> bytes:
        return _mac(prk, b"beamos-tv/1 " + label + b"\x01")

    return _mac(key(b"finish"), h), Keys(tv, key(b"pairing id")[:16], key(b"order"), key(b"answer"))


def order_proof(keys: Keys, method: str, path: str, number: bytes, nonce: bytes, body: bytes) -> bytes:
    return _mac(keys.order, fields(b"beamos-tv/1 order", method.encode(), path.encode(), keys.pairing, number, nonce, body))


def answer_proof(keys: Keys, order: bytes, status: int, body: bytes) -> bytes:
    return _mac(keys.answer, fields(b"beamos-tv/1 answer", order, b"%03d" % status, body))


def read_form(body: bytes) -> dict[str, str]:
    """Raises ValueError for a body that is not valid or has a field twice."""
    text = body.decode("ascii")
    if not text:
        return {}
    if not _FORM.fullmatch(text):
        raise ValueError("not a form")
    pairs = parse_qsl(text, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=16)
    form = dict(pairs)
    if len(form) != len(pairs):
        raise ValueError("a field appears twice")
    return form


def read_hex(form: Mapping[str, str], name: str, size: int) -> bytes:
    value = form.get(name, "")
    if not re.fullmatch("[0-9a-f]{%d}" % (2 * size), value):
        raise ValueError(f"bad {name}")
    return bytes.fromhex(value)


def read_name(form: Mapping[str, str]) -> str:
    name = form.get("name", "")
    if not 1 <= len(name) <= 40 or _BAD_IN_NAME.search(name):
        raise ValueError("bad name")
    return name


def read_hello(body: bytes) -> Hello:
    form = read_form(body)
    return Hello(read_hex(form, "tv", 16), read_name(form), read_hex(form, "number", 16), form.get("code") == "1")


async def hello(host: str, port: int = PORT) -> Hello:
    status, _, body = await _send(host, port, "GET", "/v1/hello")
    try:
        if status != 200:
            raise ValueError("no hello")
        return read_hello(body)
    except ValueError:
        raise TvUnreachable("the Beamos app did not answer") from None


async def pair(host: str, code: str, name: str, port: int = PORT) -> tuple[str, Keys]:
    """Pairs with the TV that shows the code; returns the TV's name and the keys. ApprovalError: the TV refused."""
    code = read_code(code)
    try:
        read_name({"name": name})
        name.encode()
    except ValueError:
        raise PairError("The name of this Beamos is not valid.") from None
    own = ec.generate_private_key(_CURVE)
    public = public_bytes(own)
    status, _, body = await _send(host, port, "POST", "/v1/pair/start", {"key": public.hex(), "name": name})
    _refused(status)
    try:
        form = read_form(body)
        tv_key, tv, attempt, tv_name = (read_hex(form, "key", 65), read_hex(form, "tv", 16),
                                        read_hex(form, "attempt", 16), read_name(form))
        secret = shared_secret(own, tv_key)
    except ValueError:
        raise PairError("The TV's answer is not valid.") from None
    h = transcript(public, name, tv_key, tv, attempt, tv_name)
    proof, keys = await asyncio.to_thread(derive, secret, code, h, tv)
    try:
        status, _, _ = await _send(host, port, "POST", "/v1/pair/finish",
                                   {"attempt": attempt.hex(), "proof": proof.hex()}, timeout=FINISH_TIMEOUT)
    except TvUnreachable:
        status = 200  # perhaps only the answer was lost; the order below shows it
    _refused(status)
    try:
        await order(host, keys, "/v1/state", port=port)  # its proved answer is what pairs
    except TvNeedsPairing:
        raise PairError("The TV did not finish the pairing.") from None
    return tv_name, keys


async def order(host: str, keys: Keys, path: str, form: Mapping[str, str] | None = None,
                port: int = PORT) -> tuple[int, dict[str, str]]:
    """Sends one order and returns the TV's proved answer. The caller sends one at a time to a TV."""
    seen = await hello(host, port)
    if seen.tv != keys.tv:
        raise TvUnreachable("another TV has this address")
    number, body = seen.number, urlencode(form or {}).encode()
    for tries_left in reversed(range(ORDER_TRIES)):
        nonce = secrets.token_bytes(16)
        proof = order_proof(keys, "POST", path, number, nonce, body)
        status, answered, answer = await _send(host, port, "POST", path, body, {
            "X-Beamos-Pairing": keys.pairing.hex(), "X-Beamos-Number": number.hex(), "X-Beamos-Nonce": nonce.hex(),
            "X-Beamos-Proof": proof.hex()})
        if status == 401:
            raise TvNeedsPairing("the TV does not know this Beamos")
        expected = answer_proof(keys, proof, status, answer).hex()
        if not hmac.compare_digest(answered.encode("utf-8", "surrogateescape"), expected.encode()):
            raise TvUnreachable("the answer is not from the paired TV")
        try:
            result = read_form(answer)
            if not tries_left or status != 409 or result.get("error") != "number":
                return status, result
            number = read_hex(result, "number", 16)
        except ValueError:
            raise TvUnreachable("the TV's answer is not valid") from None
    raise AssertionError("unreachable")


def _refused(status: int) -> None:
    if status == 200:
        return
    code = {403: "wrong_code", 410: "code_expired", 429: "too_many_tries"}.get(status)
    if code is None:
        raise PairError("The TV refused the pairing.")
    raise ApprovalError(code)


async def _send(host: str, port: int, method: str, path: str, form: Mapping[str, str] | bytes | None = None,
                headers: Mapping[str, str] | None = None, timeout: float = TIMEOUT) -> tuple[int, str, bytes]:
    """The status, the proof header and the body of the answer."""
    data = form if isinstance(form, bytes) or form is None else urlencode(form).encode()
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout), auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            async with session.request(
                method, f"http://{host}:{port}{path}", data=data, allow_redirects=False,
                headers={"X-Beamos": "1", "Content-Type": "application/x-www-form-urlencoded", **(headers or {})},
            ) as resp:
                body = bytearray()
                async for chunk in resp.content.iter_chunked(1024):
                    body += chunk
                    if len(body) > MAX_BODY:
                        raise TvUnreachable("the answer is too large")
                return resp.status, resp.headers.get("X-Beamos-Proof", ""), bytes(body)
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
        raise NoAnswer("the Beamos app does not answer") from None
