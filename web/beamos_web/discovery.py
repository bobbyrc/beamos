"""Finds TVs by probing addresses. What to send and how to read the replies is each TV kind's own (`probe`, `match` and `read_id` in beamos_web/devices); this module only opens the connections.

Every network operation holds one slot, so at most `limit` sockets are open at once: a sweep takes its slots, and a single read of one TV (`read_id`) takes a reserved slot, so a sweep never makes it wait. Knows nothing about saved TVs."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
from typing import Awaitable, Callable, Collection, Sequence

import aiohttp

from beamos_web import devices
from beamos_web.devices.base import NAME_MAX, Found, clean_id  # noqa: F401 - NAME_MAX and Found are used from here

log = logging.getLogger("beamos_web")

LIMIT = 128
RESERVED = 8  # slots kept for single reads, so a sweep never makes one wait
CONNECT_TIMEOUT = 0.8
READ_TIMEOUT = 3.0
SWEEP_BUDGET = 14.0  # seconds for a whole sweep, so the connect timeout shrinks as networks grow
MAX_REPLY = 64 * 1024
SERIAL_WAIT = 5.0
_PORTS = len({port for device in devices.DEVICES for port in device.ports})  # tried on each address


def _direct(host: str, port: int) -> tuple[str, int]:
    return host, port


class Prober:
    def __init__(
        self,
        *,
        dial: Callable[[str, int], tuple[str, int] | None] = _direct,
        serial: Callable[[str], Awaitable[str | None]] | None = None,
        limit: int = LIMIT,
        connect_timeout: float = CONNECT_TIMEOUT,
        read_timeout: float = READ_TIMEOUT,
    ) -> None:
        self._dial = dial
        self._serial = serial
        self.reads_serial = serial is not None
        reserved = max(1, min(RESERVED, limit // 2))
        self._limit = max(1, limit - reserved)  # the sweep's slots
        self._slots = asyncio.Semaphore(self._limit)
        self._single = asyncio.Semaphore(reserved)
        self.connect_timeout = connect_timeout
        self._read_timeout = read_timeout
        self._session: aiohttp.ClientSession | None = None

    async def read_id(self, kind: str, host: str) -> str | None:
        """The device id of a host of a known kind, read from its id port; None when it is not there."""
        return await self._read_id(kind, host, self._single)

    async def _read_id(self, kind: str, host: str, slots: asyncio.Semaphore) -> str | None:
        device = devices.find(kind)
        return None if device is None else await device.read_id(self, host, slots)

    async def sweep(self, networks: Sequence[str], on_found: Callable[[Found], None], *,
                    saved: Collection[str] = ()) -> None:
        """saved: the kinds that are in the TV list."""
        hosts = _hosts(networks)
        if not hosts:
            return
        timeout = min(self.connect_timeout, SWEEP_BUDGET * self._limit / (len(hosts) * _PORTS))
        await _each(hosts, lambda host: self._host(host, timeout, saved, on_found))

    async def sweep_ids(self, kind: str, networks: Sequence[str], on_found: Callable[[Found], None]) -> None:
        async def one(host: str) -> None:
            device_id = await self._read_id(kind, host, self._slots)
            if device_id is not None:
                on_found(Found(kind, host, device_id=device_id))

        await _each(_hosts(networks), one)

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _host(self, host: str, timeout: float, saved: Collection[str], on_found: Callable[[Found], None]) -> None:
        probes = list(dict.fromkeys(device.probe for device in devices.DEVICES))  # a probe two kinds share runs once
        replies = dict(zip(probes, await asyncio.gather(*(probe(self, host, timeout, self._slots) for probe in probes))))
        for device in devices.DEVICES:
            found = await device.match(self, host, replies, device.kind in saved, self._slots)
            if found is not None:
                on_found(found)
                return

    async def serial_id(self, host: str, slots: asyncio.Semaphore) -> str | None:
        if self._serial is None:
            return None
        async with slots:
            try:
                return clean_id(await asyncio.wait_for(self._serial(host), SERIAL_WAIT))
            except Exception:
                return None

    async def open(self, host: str, port: int, timeout: float) -> bool:
        target = self._dial(host, port)
        if target is None:
            return False
        try:
            async with asyncio.timeout(timeout):
                _, writer = await asyncio.open_connection(*target)
        except (OSError, TimeoutError, ValueError):
            return False
        writer.close()
        return True

    async def get(
        self, scheme: str, host: str, port: int, path: str, headers: dict[str, str] | None, timeout: float
    ) -> bytes | None:
        if not await self.open(host, port, timeout):
            return None
        target = self._dial(host, port)
        if self._session is None:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=0, force_close=True, ssl=False),  # self-signed TVs
                cookie_jar=aiohttp.DummyCookieJar(),
                auto_decompress=False,
                trust_env=False,
            )
        try:
            async with self._session.get(
                f"{scheme}://{target[0]}:{target[1]}{path}",
                headers=headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=self._read_timeout),
            ) as resp:
                if resp.status != 200:
                    return None
                body = bytearray()
                async for chunk in resp.content.iter_chunked(8192):
                    body += chunk
                    if len(body) > MAX_REPLY:
                        return None
                return bytes(body)
        except Exception:
            return None

    async def json(self, scheme: str, host: str, port: int, path: str, timeout: float) -> dict | None:
        body = await self.get(scheme, host, port, path, None, timeout)
        try:
            value = json.loads(body) if body else None
        except (ValueError, RecursionError):
            return None
        return value if isinstance(value, dict) else None


def _hosts(networks: Sequence[str]) -> list[str]:
    return [str(host) for net in networks for host in ipaddress.ip_network(net, strict=False).hosts()]


async def _each(hosts: Sequence[str], probe: Callable[[str], Awaitable[None]]) -> None:
    async def guarded(host: str) -> None:
        try:
            await probe(host)
        except Exception:  # one failing host never ends the sweep
            log.debug("probe failed")

    async with asyncio.TaskGroup() as group:
        for host in hosts:
            group.create_task(guarded(host))
