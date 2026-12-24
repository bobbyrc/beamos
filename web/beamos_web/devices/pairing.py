"""Pairs over pyatv with a PIN shown on the TV: Companion (Apple TV) and AirPlay (Apple TV and Roku)."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pyatv
from pyatv.const import Protocol

from beamos_web.devices import airplay
from beamos_web.tv import PairError

_PROTOCOLS = {"companion": Protocol.Companion, "airplay": Protocol.AirPlay}


class Pairing:
    """An open pairing with one Apple TV: the TV is showing a PIN and waiting for finish()."""

    def __init__(self, identifier: str, handler: Any) -> None:
        self.identifier = identifier
        self._handler = handler

    async def finish(self, pin: str) -> str:
        """Send the PIN and return the Companion credentials."""
        if not re.fullmatch(r"\d{4}", pin):
            raise PairError("The PIN is the 4 digits shown on the TV.")
        try:
            self._handler.pin(int(pin))
            await self._handler.finish()
            if not self._handler.has_paired or not self._handler.service.credentials:
                raise PairError("Pairing was not accepted by the TV.")
            return self._handler.service.credentials
        except PairError:
            raise
        except Exception:
            raise PairError("Pairing failed.") from None

    async def close(self) -> None:
        """Close the connection to the TV. Safe to call more than once."""
        try:
            await self._handler.close()
        except Exception:
            pass


async def begin(host: str, protocol: str = "companion") -> Pairing:
    """Start pairing with the Apple TV at host over protocol; the TV now shows a PIN."""
    loop = asyncio.get_running_loop()
    proto = _PROTOCOLS[protocol]
    if proto is Protocol.AirPlay:
        # Falls back to the TV's GET /info when a scan finds nothing (another network segment).
        conf = await airplay.config(host)
    else:
        confs = await pyatv.scan(loop, hosts=[host], protocol=proto, timeout=5)
        conf = confs[0] if len(confs) == 1 else None
    if conf is None:
        raise PairError("No Apple TV answered at that address.")
    try:
        handler = await pyatv.pair(conf, proto, loop)
    except Exception:
        raise PairError("Couldn't start pairing.") from None
    pairing = Pairing(conf.identifier, handler)
    try:
        await handler.begin()
    except BaseException as exc:  # a cancelled wait_for must still close the TV connection
        await pairing.close()
        if isinstance(exc, Exception):
            raise PairError("Pairing failed.") from None
        raise
    return pairing
