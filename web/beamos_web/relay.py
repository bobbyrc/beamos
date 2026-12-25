"""Client for the Beamos stream service. Errors carry codes only: never URLs or bodies."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import aiohttp

STATES = frozenset({"idle", "starting", "ready", "recovering", "failed"})

_AUTH = {401: "relay_auth", 403: "relay_auth"}
_START_ERRORS = {**_AUTH, 400: "relay_rejected", 409: "relay_busy", 422: "relay_rejected"}
_CURRENT_ERRORS = dict(_AUTH)
_STOP_ERRORS = {**_AUTH, 409: "stream_changed"}


class RelayError(Exception):
    def __init__(self, code: str, status: int | None = None, retry_after: int | None = None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry_after = retry_after


def _bad_response() -> RelayError:
    return RelayError("relay_bad_response")


def _validate(body: Any, playlist_url: bool = True) -> dict:
    """playlist_url: a ready stream must name its LAN playlist. The one for a browser has none."""
    if not isinstance(body, dict):
        raise _bad_response()
    state = body.get("state")
    error = body.get("error")
    stream_id = body.get("streamId")
    playlist = body.get("playlistUrl")
    if not isinstance(state, str) or state not in STATES:
        raise _bad_response()
    if error is not None and not isinstance(error, str):
        raise _bad_response()
    if state != "idle" and not (isinstance(stream_id, str) and stream_id):
        raise _bad_response()
    if state == "ready" and playlist_url:
        if not isinstance(playlist, str):
            raise _bad_response()
    elif playlist is not None:
        raise _bad_response()
    return body


def _device_body(body: Any) -> dict:
    return _validate(body, playlist_url=False)


_PLUGIN_SOURCES = ("built-in", "installed")


def _plugins_body(body: Any) -> list[dict]:
    if not isinstance(body, dict) or not isinstance(body.get("plugins"), list):
        raise _bad_response()
    plugins = []
    for entry in body["plugins"]:
        if not isinstance(entry, dict):
            raise _bad_response()
        name, source, loaded, error = entry.get("name"), entry.get("source"), entry.get("loaded"), entry.get("error")
        if (not isinstance(name, str) or source not in _PLUGIN_SOURCES or not isinstance(loaded, bool)
                or not (error is None or isinstance(error, str))):
            raise _bad_response()
        if error is not None:
            error = " ".join(error.split())[:300]  # the relay's text is shown in the browser; keep it short
        plugins.append({"name": name, "source": source, "loaded": loaded, "error": error})
    return plugins


def _clients_body(body: Any) -> list[str] | None:
    if not isinstance(body, dict) or "clients" not in body:
        raise _bad_response()
    clients = body["clients"]
    if clients is not None and not (isinstance(clients, list) and all(isinstance(c, str) for c in clients)):
        raise _bad_response()
    return clients


_BUFFER_NUMBERS = ("inUse", "automatic", "min", "max", "automaticSeconds", "maxSeconds")


def _buffer_body(body: Any) -> dict:
    if not isinstance(body, dict):
        raise _bad_response()
    view = {key: body.get(key) for key in (*_BUFFER_NUMBERS, "megabytes", "bitsPerSecond", "unlistedSeconds")}
    if any(type(value) is not int or value < 1 for key, value in view.items()
           if key in _BUFFER_NUMBERS or value is not None):
        raise _bad_response()
    return view


class RelayClient:
    def __init__(self, api_url: str, token: str, session: aiohttp.ClientSession, timeout: float = 5.0):
        self._api_url = api_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        self._session = session
        self._timeout = aiohttp.ClientTimeout(total=timeout)

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """One authenticated call, as an aiohttp context manager. Redirects are never followed."""
        timeout = kwargs.pop("timeout", self._timeout)
        return self._session.request(
            method, self._api_url + path, headers=self._headers, timeout=timeout,
            allow_redirects=False, **kwargs
        )

    async def start(self, url: str | dict[str, str], device: bool = False) -> dict:
        if isinstance(url, dict):
            choice_id = url.get("choiceId")
            if set(url) != {"choiceId"} or not isinstance(choice_id, str) or len(choice_id) != 32 or any(c not in "0123456789abcdef" for c in choice_id):
                raise RelayError("relay_rejected")
            body = {"choiceId": choice_id}
        elif isinstance(url, str):
            body = {"url": url}
        else:
            body = None
        if body is None:
            raise RelayError("relay_rejected")
        if device:
            return await self._call("POST", "/streams/device", {202}, _START_ERRORS, check=_device_body, json=body)
        return await self._call("POST", "/streams", {202}, _START_ERRORS, json=body)

    async def current(self) -> dict:
        return await self._call("GET", "/streams/current", {200}, _CURRENT_ERRORS)

    async def device(self) -> dict | None:
        """The stream for a browser; None when the relay is older than this route."""
        try:
            return await self._call("GET", "/streams/device", {200}, _CURRENT_ERRORS, check=_device_body)
        except RelayError as failure:
            if failure.status == 404:
                return None
            raise

    def device_media(self, stream_id: str, name: str) -> Any:
        """Its playlist or a segment, as an aiohttp context manager. The caller limits the time."""
        return self.request("GET", f"/streams/device/{stream_id}/{name}", timeout=aiohttp.ClientTimeout(total=None))

    async def stop(self, stream_id: str, device: bool = False) -> dict:
        path, check = ("/streams/device", _device_body) if device else ("/streams/current", _validate)
        return await self._call("DELETE", path, {200}, _STOP_ERRORS, check=check, params={"streamId": stream_id})

    async def get_clients(self) -> list[str] | None:
        return await self._call("GET", "/clients", {200}, dict(_AUTH), check=_clients_body)

    async def put_clients(self, clients: list[str] | None) -> None:
        await self._call("PUT", "/clients", {200}, dict(_AUTH), json={"clients": clients}, check=_clients_body)

    async def get_buffer(self) -> dict:
        return await self._call("GET", "/buffer", {200}, dict(_AUTH), check=_buffer_body)

    async def put_buffer(self, megabytes: int | None) -> dict:
        return await self._call("PUT", "/buffer", {200}, {**_AUTH, 400: "relay_rejected"},
                                json={"megabytes": megabytes}, check=_buffer_body)

    async def plugins(self) -> list[dict]:
        return await self._call("GET", "/plugins", {200}, dict(_AUTH), check=_plugins_body)

    async def reload_plugins(self) -> list[dict]:
        return await self._call("POST", "/plugins/reload", {200}, {**_AUTH, 409: "relay_busy"},
                                check=_plugins_body, timeout=aiohttp.ClientTimeout(total=30))

    async def _call(self, method: str, path: str, ok: set[int], errors: dict[int, str],
                    check: Callable[[Any], Any] = _validate, **kwargs: Any) -> Any:
        try:
            # Redirects are never followed; a 3xx is not in `ok` or `errors`, so it maps to relay_bad_response.
            async with self.request(method, path, **kwargs) as resp:
                if resp.status not in ok:
                    raise RelayError(errors.get(resp.status, "relay_bad_response"), resp.status)
                try:
                    body = await resp.json(content_type=None)
                except ValueError:
                    raise _bad_response()
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            raise RelayError("relay_unreachable")
        return check(body)
