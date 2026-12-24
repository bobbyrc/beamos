"""Loopback stand-ins for the devices discovery probes. A FakeHome maps each fake (address, port) to a listener on 127.0.0.1, so a Prober built with `dial=home.dial` reaches only what the test set up; anything unmapped is refused. Nothing here dials a real address."""

from __future__ import annotations

import asyncio
import datetime
import json
import plistlib
import ssl
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

Responder = Callable[[bytes, asyncio.StreamReader], Awaitable[bytes]]  # (request head, reader) -> raw reply


def http(body: bytes, status: str = "200 OK", headers: str = "") -> bytes:
    return f"HTTP/1.1 {status}\r\n{headers}Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body


def reply(data: bytes, delay: float = 0.0) -> Responder:
    async def respond(head: bytes, reader: asyncio.StreamReader) -> bytes:
        await asyncio.sleep(delay)
        return data

    return respond


def json_reply(obj: Any, delay: float = 0.0) -> Responder:
    return reply(http(json.dumps(obj).encode(), headers="Content-Type: application/json\r\n"), delay)


class FakeHome:
    """Start with `await home.start()`, stop with `await home.stop()`."""

    def __init__(self) -> None:
        self._ports: dict[tuple[str, int], int] = {}  # (fake address, port) -> loopback port
        self._servers: list[asyncio.Server] = []
        self._writers: set[asyncio.StreamWriter] = set()
        self._tmp: tempfile.TemporaryDirectory | None = None
        self._tls: ssl.SSLContext | None = None
        self.dialled: list[tuple[str, int]] = []  # every dial call
        self.adb_serials: dict[str, str] = {}  # fake address -> Fire TV serial
        self.open_now = 0  # requests being answered right now
        self.peak = 0  # most requests answered at once

    async def start(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "beamos-test")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256())
        )
        cert_path, key_path = Path(self._tmp.name, "cert.pem"), Path(self._tmp.name, "key.pem")
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._tls.load_cert_chain(cert_path, key_path)

    async def stop(self) -> None:
        for server in self._servers:
            server.close()
        for writer in list(self._writers):
            writer.close()
        for server in self._servers:
            await server.wait_closed()
        self._servers.clear()
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None

    def dial(self, host: str, port: int) -> tuple[str, int] | None:
        self.dialled.append((host, port))
        mapped = self._ports.get((host, port))
        return None if mapped is None else ("127.0.0.1", mapped)

    async def serve(self, host: str, port: int, responder: Responder | None, *, tls: bool = False) -> int:
        """Listens for (host, port) and returns the loopback port. responder None: accept and say nothing."""

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            self._writers.add(writer)
            try:
                if responder is None:
                    await reader.read()
                    return
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                except (asyncio.IncompleteReadError, ConnectionError):
                    return
                self.open_now += 1
                self.peak = max(self.peak, self.open_now)
                try:
                    writer.write(await responder(head, reader))
                    await writer.drain()
                except (ConnectionError, OSError):
                    pass
                finally:
                    self.open_now -= 1
            except (ConnectionError, OSError):
                pass
            finally:
                self._writers.discard(writer)
                writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=self._tls if tls else None)
        self._servers.append(server)
        loopback = server.sockets[0].getsockname()[1]
        self._ports[(host, port)] = loopback
        return loopback

    async def apple(self, host: str, name: str = "Living Room", model: str = "AppleTV14,1",
                    device_id: str = "AA:BB:CC:00:00:01", delay: float = 0.0) -> None:
        await self.airplay(host, {"name": name, "model": model, "deviceID": device_id}, delay)

    async def roku(self, host: str, name: str = "65in TCL Roku TV", device_id: str = "AA:BB:CC:00:00:50",
                   delay: float = 0.0) -> None:
        await self.airplay(host, {"name": name, "model": "J102X", "manufacturer": "TCL", "integrator": "Roku",
                                  "operatingSystem": "RokuOS", "deviceID": device_id}, delay)

    async def airplay(self, host: str, info: dict, delay: float = 0.0) -> None:
        """An AirPlay /info reply (port 7000) with the given plist keys."""
        body = plistlib.dumps(info)
        await self.serve(host, 7000, reply(http(body, headers="Content-Type: application/x-apple-plist+xml\r\n"), delay))

    async def cast(self, host: str, name: str = "Bedroom", display: bool | None = True, udn: str = "cast-id-1",
                   tls: bool = True, delay: float = 0.0) -> None:
        """tls=False: only the plain port 8008, which has no device_info."""
        if tls:
            info = {"name": name, "device_info": {"ssdp_udn": udn, "capabilities": {"display_supported": display}}}
            await self.serve(host, 8443, json_reply(info, delay), tls=True)
            await self.serve(host, 8008, json_reply({"name": name}, delay))
        else:
            await self.serve(host, 8008, json_reply({"name": name}, delay))

    async def open_port(self, host: str, port: int = 5555) -> None:
        await self.serve(host, port, None)

    def map_port(self, host: str, port: int, loopback: int) -> None:
        """Sends (host, port) to a listener the test started itself, such as a FakeAdbd."""
        self._ports[(host, port)] = loopback

    def move(self, old_host: str, new_host: str) -> None:
        self._rekey(lambda h: new_host if h == old_host else h)

    def swap(self, a: str, b: str) -> None:
        self._rekey(lambda h: b if h == a else a if h == b else h)

    def remove(self, host: str) -> None:
        self._ports = {k: v for k, v in self._ports.items() if k[0] != host}
        self.adb_serials.pop(host, None)

    async def serial(self, host: str) -> str | None:
        return self.adb_serials.get(host)

    def _rekey(self, fn: Callable[[str], str]) -> None:
        self._ports = {(fn(h), p): v for (h, p), v in self._ports.items()}
        self.adb_serials = {fn(h): s for h, s in self.adb_serials.items()}
