"""The TV kinds, in one explicit list, and the controller that sends each TV to its own kind's controller."""

from __future__ import annotations

from typing import Any

from beamos_web.devices import appletv, chromecast, firetv, firetvapp, roku
from beamos_web.devices.base import Device, PairStep
from beamos_web.tv import PairingSession, Playback, TvCheck, TvConfig, TvController, TvUnreachable

# In the order a found device is recognised: a Roku with port 5555 open is a Roku, not a possible Fire TV. The Beamos app says
# itself what it is, so it comes first.
DEVICES: tuple[Device, ...] = (firetvapp.DEVICE, appletv.DEVICE, roku.DEVICE, chromecast.DEVICE, firetv.DEVICE)
KINDS = tuple(sorted(device.kind for device in DEVICES))


def find(kind: object) -> Device | None:
    """The device of a kind from outside, which may be any JSON value."""
    return next((device for device in DEVICES if device.kind == kind), None)


def of(tv: TvConfig) -> Device:
    device = find(tv.kind)
    if device is None:
        raise ValueError(f"unknown TV kind {tv.kind!r}")
    return device


DEFAULT = find(TvConfig.kind)  # a TV saved, or a pairing started, without a kind


def pairing_step(protocol: str) -> tuple[Device, PairStep]:
    for device in DEVICES:
        for step in device.pairing:
            if step.protocol == protocol:
                return device, step
    raise ValueError(f"unknown pairing protocol {protocol!r}")


def controllers(state_dir: str | None) -> dict[str, Any]:
    """One controller per kind, for RoutingController."""
    return {kind: find(kind).controller(state_dir) for kind in KINDS}


class RoutingController:
    """Sends each TV to the controller for its kind; a kind without a controller is unreachable."""

    def __init__(self, **by_kind: Any) -> None:
        self._by_kind = by_kind

    def _controller(self, device: Device) -> TvController:
        controller = self._by_kind.get(device.kind)
        if controller is None:
            raise TvUnreachable(f"no {device.label} controller")
        return controller

    def _for(self, tv: TvConfig) -> TvController:
        return self._controller(of(tv))

    def _with(self, hook: str, kind: str | None = None) -> list[Any]:
        """The controllers, of one kind or of all, whose kind lists this optional method."""
        return [c for k, c in self._by_kind.items()
                if c is not None and kind in (None, k) and hook in find(k).hooks]

    def use_relay(self, current: Any) -> None:
        for controller in self._with("use_relay"):
            controller.use_relay(current)

    def restored(self, tv: TvConfig) -> None:
        for controller in self._with("restored", tv.kind):
            controller.restored(tv)

    def nobody_asks(self, tv: TvConfig) -> None:
        for controller in self._with("nobody_asks", tv.kind):
            controller.nobody_asks(tv)

    def needs_pairing(self, tv: TvConfig) -> bool:
        return any(controller.needs_pairing(tv) for controller in self._with("needs_pairing", tv.kind))

    async def serial(self, host: str) -> str | None:
        for controller in self._with("serial"):
            return await controller.serial(host)
        return None

    async def check(self, tv: TvConfig) -> TvCheck:
        return await self._for(tv).check(tv)

    async def wake(self, tv: TvConfig) -> None:
        await self._for(tv).wake(tv)

    async def launch_if_idle(self, tv: TvConfig, playlist: str) -> TvCheck:
        return await self._for(tv).launch_if_idle(tv, playlist)

    async def home(self, tv: TvConfig) -> None:
        await self._for(tv).home(tv)

    async def end(self, tv: TvConfig) -> bool | None:
        return await self._for(tv).end(tv)

    async def playback(self, tv: TvConfig, playlist: str) -> Playback:
        return await self._for(tv).playback(tv, playlist)

    async def replay(self, tv: TvConfig, playlist: str) -> None:
        await self._for(tv).replay(tv, playlist)

    async def start_pairing(self, host: str, protocol: str) -> PairingSession:
        device, _ = pairing_step(protocol)
        return await self._controller(device).start_pairing(host, protocol)

    async def close(self) -> None:
        for controller in self._with("close"):
            await controller.close()

    async def identify(self, host: str) -> str:
        for controller in self._with("identify"):
            return await controller.identify(host)
        raise TvUnreachable("no controller identifies a TV by address")
