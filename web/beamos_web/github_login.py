"""Signs this server in to GitHub with a GitHub App's device flow (no client secret).

The user opens a GitHub page and types a short code; this server polls GitHub until the
sign-in is approved, then keeps the token pair in the saved state for later downloads.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, NoReturn, TypeVar

import aiohttp

from beamos_web.plugin_fetch import GitHub, PluginRefused
from beamos_web.state import SavedState, StateUnavailable

log = logging.getLogger("beamos_web")
T = TypeVar("T")
VERIFY_URL = "https://github.com/login/device"
DEVICE_PATH = "/login/device/code"
TOKEN_PATH = "/login/oauth/access_token"
GRANT = "urn:ietf:params:oauth:grant-type:device_code"
UNAUTHORIZED = "github_unauthorized"
REFRESH_MARGIN = 300  # refresh the access token this many seconds before it expires
PRINTABLE = re.compile(r"[\x21-\x7e]+")
USER_CODE = re.compile(r"[A-Z0-9-]{4,20}")

NOT_SET_UP = "Signing in to GitHub isn't set up on this server."
UNREACHABLE = "Couldn't reach GitHub. Check this server's internet connection."
START_FAILED = "GitHub didn't start the sign-in. Check the GitHub App settings of this server."
REFUSED = "GitHub refused the sign-in. Check the GitHub App settings of this server."
EXPIRED = "The code expired. Start again."
DENIED = "You cancelled the sign-in on GitHub."
SAVE_FAILED = "Couldn't save the sign-in on this server."
SAVE_REFRESH_FAILED = "Couldn't save the GitHub sign-in on this server."
REJECTED = "GitHub no longer accepts this sign-in. Sign in again."
NOT_SIGNED_IN = "Sign in to GitHub first."
DELETE_FAILED = "Couldn't delete the sign-in from this server. Try again."


class _Temporary(Exception):
    """GitHub could not be reached or gave no usable answer; worth trying again."""


def _printable(value: object, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit and PRINTABLE.fullmatch(value) is not None


def _int_in(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high  # type() so that True is not 1


def _saved_pair(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict) or set(value) != {"access", "refresh", "expiresAt", "login"}:
        return None
    refresh, expires, login = value["refresh"], value["expiresAt"], value["login"]
    if not _printable(value["access"], 1000):
        return None
    if refresh is not None and not _printable(refresh, 1000):
        return None
    if expires is not None and type(expires) not in (int, float):
        return None
    if login is not None and not isinstance(login, str):
        return None
    return dict(value)


def _pair_from(answer: dict[str, Any], clock: Callable[[], float]) -> dict[str, Any] | None:
    access, refresh, expires_in = answer.get("access_token"), answer.get("refresh_token"), answer.get("expires_in")
    if "error" in answer or not _printable(access, 1000):
        return None
    if refresh is not None and not _printable(refresh, 1000):
        return None
    if expires_in is not None and type(expires_in) is not int:
        return None
    expires_at = None if expires_in is None else clock() + expires_in
    return {"access": access, "refresh": refresh, "expiresAt": expires_at, "login": None}


def _device_fields(answer: dict[str, Any]) -> tuple[str, str, int, int] | None:
    device_code, user_code = answer.get("device_code"), answer.get("user_code")
    expires_in, interval = answer.get("expires_in"), answer.get("interval", 5)
    if "error" in answer or answer.get("verification_uri") != VERIFY_URL:
        return None
    if not isinstance(user_code, str) or USER_CODE.fullmatch(user_code) is None:
        return None
    if not _printable(device_code, 200) or not _int_in(expires_in, 1, 3600) or not _int_in(interval, 1, 60):
        return None
    return device_code, user_code, expires_in, interval


class GitHubLogin:
    def __init__(
        self,
        client_id: str,
        slug: str,
        state: SavedState,
        github: GitHub,
        web: str = "https://github.com",
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self._client_id = client_id
        self._slug = slug
        self._saved = state
        self._github = github
        self._web = web
        self._clock = clock
        self._sleep = sleep
        self._pair = _saved_pair(state.github)
        self._unsaved = False  # a refreshed pair that is in memory but not yet on disk
        self._state = "none"
        self._error: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._start_lock = asyncio.Lock()
        self._pair_lock = asyncio.Lock()

    @property
    def available(self) -> bool:
        return bool(self._client_id and self._slug) and self._saved.can_save

    @property
    def signed_in(self) -> bool:
        return self.available and self._pair is not None

    def summary(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "signedIn": self.signed_in,
            "login": self._pair["login"] if self.signed_in and self._pair else None,
            "chooseReposUrl": f"https://github.com/apps/{self._slug}/installations/new" if self.available else None,
        }

    def status(self) -> dict[str, Any]:
        if self.signed_in and not self._polling():
            return {"state": "signed_in", "error": None}
        return {"state": self._state, "error": self._error}

    async def start(self) -> dict[str, Any]:
        if not self.available:
            raise PluginRefused(409, "github_not_set_up", NOT_SET_UP)
        async with self._start_lock:  # a second start waits, then replaces this one
            await self._cancel_task()
            self._state, self._error = "none", None
            try:
                answer = await self._post(DEVICE_PATH, {"client_id": self._client_id})
            except _Temporary:
                raise PluginRefused(502, "github_unreachable", UNREACHABLE) from None
            fields = _device_fields(answer)
            if fields is None:
                raise PluginRefused(502, "github_error", START_FAILED)
            device_code, user_code, expires_in, interval = fields
            self._state = "pending"
            self._task = asyncio.create_task(self._poll(device_code, interval, self._clock() + expires_in))
            return {"userCode": user_code, "verificationUri": VERIFY_URL, "expiresIn": expires_in}

    async def sign_out(self) -> None:
        async with self._start_lock:  # a start() still on its way must not start polling after this
            await self._cancel_task()  # a sign-in that is still polling must not finish after this
            self._state, self._error = "none", None
            async with self._pair_lock:
                try:
                    self._saved.save_github(None)
                except (OSError, StateUnavailable):
                    raise PluginRefused(503, "state_unavailable", DELETE_FAILED) from None
                self._pair, self._unsaved = None, False

    async def using(self, call: Callable[[str], Awaitable[T]]) -> tuple[T, str]:
        token = await self._usable_token(None)
        try:
            return await call(token), token
        except PluginRefused as err:
            if err.code != UNAUTHORIZED:
                raise
        token = await self._usable_token(token)
        try:
            return await call(token), token
        except PluginRefused as err:
            if err.code != UNAUTHORIZED:
                raise
        async with self._pair_lock:
            if self._pair is not None and self._pair["access"] == token:  # not a sign-in made meanwhile
                self._reject_locked()
        raise PluginRefused(409, "github_signed_out", REJECTED)

    async def close(self) -> None:
        async with self._start_lock:
            await self._cancel_task()

    def _polling(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _cancel_task(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def _finish(self, state: str, error: str | None) -> None:
        self._state, self._error = state, error
        log.info("github sign-in result=%s", state)

    async def _poll(self, device_code: str, interval: int, deadline: float) -> None:
        try:
            await self._wait_for_grant(device_code, interval, deadline)
        except Exception:  # never a silently dead task; the message carries no detail
            self._finish("failed", REFUSED)

    async def _wait_for_grant(self, device_code: str, interval: int, deadline: float) -> None:
        while True:
            await self._sleep(interval)
            if self._clock() >= deadline:
                self._finish("expired", EXPIRED)
                return
            try:
                answer = await self._post(
                    TOKEN_PATH, {"client_id": self._client_id, "device_code": device_code, "grant_type": GRANT})
            except _Temporary:
                continue
            error = answer.get("error")
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                new_interval = answer.get("interval")
                interval = new_interval if _int_in(new_interval, 1, 60) else interval + 5
                continue
            if error == "expired_token":
                self._finish("expired", EXPIRED)
                return
            if error == "access_denied":
                self._finish("denied", DENIED)
                return
            if error is not None:
                self._finish("failed", REFUSED)
                return
            pair = _pair_from(answer, self._clock)
            if pair is None:
                self._finish("failed", REFUSED)
                return
            await self._sign_in_done(pair)
            return

    async def _sign_in_done(self, pair: dict[str, Any]) -> None:
        pair["login"] = await self._login_name(pair["access"])
        async with self._pair_lock:
            try:
                self._saved.save_github(pair)
            except (OSError, StateUnavailable):
                self._finish("failed", SAVE_FAILED)
                return
            self._pair = pair
        self._finish("signed_in", None)

    async def _login_name(self, token: str) -> str | None:
        try:
            return await self._github.login(token)
        except PluginRefused:
            return None

    async def _usable_token(self, rejected: str | None) -> str:
        async with self._pair_lock:
            if not self.signed_in or self._pair is None:
                raise PluginRefused(409, "github_signed_out", NOT_SIGNED_IN)
            if self._unsaved:
                self._save_locked()
            pair = self._pair
            expires = pair["expiresAt"]
            if pair["access"] == rejected or (expires is not None and self._clock() > expires - REFRESH_MARGIN):
                return await self._refresh_locked()
            return pair["access"]

    async def _refresh_locked(self) -> str:
        pair = self._pair
        if pair is None or pair["refresh"] is None:
            self._reject_locked()
        try:
            answer = await self._post(TOKEN_PATH, {
                "client_id": self._client_id, "grant_type": "refresh_token", "refresh_token": pair["refresh"]})
        except _Temporary:
            raise PluginRefused(502, "github_unreachable", UNREACHABLE) from None
        if isinstance(answer.get("error"), str):
            self._reject_locked()
        new = _pair_from(answer, self._clock)
        if new is None:  # no error and no token, e.g. a rate-limit answer: try again later
            raise PluginRefused(502, "github_unreachable", UNREACHABLE)
        new["login"] = pair["login"]
        self._pair, self._unsaved = new, True  # in memory first, so the new token is never lost
        self._save_locked()
        return new["access"]

    def _save_locked(self) -> None:
        try:
            self._saved.save_github(self._pair)
        except (OSError, StateUnavailable):
            raise PluginRefused(503, "state_unavailable", SAVE_REFRESH_FAILED) from None
        self._unsaved = False

    def _reject_locked(self) -> NoReturn:
        self._pair, self._unsaved = None, False
        self._state, self._error = "none", REJECTED
        with contextlib.suppress(OSError, StateUnavailable):  # a leftover file is rejected again, then removed
            self._saved.save_github(None)
        raise PluginRefused(409, "github_signed_out", REJECTED)

    async def _post(self, path: str, form: dict[str, str]) -> dict[str, Any]:
        timeout = aiohttp.ClientTimeout(total=20)
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar(), timeout=timeout) as session:
                async with session.post(
                        self._web + path, data=form, allow_redirects=False,
                        headers={"Accept": "application/json", "User-Agent": "beamos"}) as resp:
                    if resp.status >= 500 or resp.status == 429:
                        raise _Temporary()
                    body = bytearray()
                    async for chunk in resp.content.iter_chunked(8192):
                        body += chunk
                        if len(body) > 64 * 1024:
                            raise _Temporary()
        except (TimeoutError, aiohttp.ClientError, OSError):
            raise _Temporary() from None
        try:
            data = json.loads(body)
        except ValueError:
            raise _Temporary() from None
        if not isinstance(data, dict):
            raise _Temporary()
        return data
