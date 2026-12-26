"""Browser API and static pages. The route table, status codes and headers are frozen in SPEC.md."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import logging
import math
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from beamos_web import devices
from beamos_web.apikeys import project_for
from beamos_web.auth import LoginLimiter, OneTimeKeys, Session, SessionStore, hash_password, verify_password
from beamos_web.cast import ACTIVE, MESSAGES, STREAM_ERRORS, CastBusy, CastConflict, CastManager, CastNotFound
from beamos_web.config import MAX_NETWORKS, Config, ConfigError, TvConfig, network_of, parse_networks
from beamos_web.device import DeviceBusy, DeviceStream, DeviceUnsupported
from beamos_web.discovery import Prober
from beamos_web.finder import Finder, NoNetworks
from beamos_web.github_login import GitHubLogin
from beamos_web.plugin_admin import CASTING, CHECK_TTL, PluginAdmin
from beamos_web.plugin_fetch import GitHub, PluginRefused
from beamos_web.plugin_store import PluginStore
from beamos_web.plugins import LivePlugins, file_in, load_plugins
from beamos_web.relay import RelayClient, RelayError
from beamos_web.settings import MAX_TVS, Pairings, SettingsError, derive_id, public_tvs
from beamos_web.state import LinkRefused, SavedState, StateUnavailable, valid_buffer, valid_url

COOKIE = "__Host-beamos"
APP_COOKIE = "beamos"  # WebKit drops a __Host- cookie on http://127.0.0.1
STATIC = Path(__file__).parent / "static"
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self'; media-src blob:; font-src 'self'; manifest-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Content-Security-Policy": CSP,
}
DEVICE_STREAM_ID = re.compile(r"[0-9a-f]{24}")
DEVICE_MEDIA_SECONDS = 60.0  # for one file, a slow viewer included
STREAM_CHANGED = "The stream changed. Check the status and try again."
STATIC_TYPES = {".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml",
                ".png": "image/png", ".webp": "image/webp", ".woff2": "font/woff2"}
STATIC_TEXT = {"text/javascript", "text/css"}
# Browser settings copy: the contract's error messages. Codes whose text differs per route are handled inline.
_SETTINGS_MESSAGES = {
    "weak_password": "Use 12 to 1024 characters.",
    "state_unavailable": "Settings can't be saved on this server.",
    "invalid_tv": "Check the TV name and address.",
    "tv_limit": "You can save up to 8 TVs. Remove one first.",
    "pairing_in_progress": "Another pairing is in progress. Finish or cancel it first.",
    "tv_unreachable": "Can't reach a TV at that address. Check that it is on.",
    "pairing_key_unavailable": ("Beamos couldn't read or save its pairing key. The problem is on the Beamos "
                                "server, not the TV. Check its state directory, then try again."),
    "bad_pin": "Enter the 4 digits shown on the TV.",
    "pairing_failed": "The TV didn't accept the pairing. Start again.",
    "pairing_not_found": "This pairing has expired. Start again.",
    "wrong_code": "That code isn't right. Check the TV and try again.",
    "code_expired": "That code is no longer valid. Enter the one the TV shows now.",
    "too_many_tries": "Too many tries. Wait a minute, then try again.",
    "pairing_not_approved": ("Nobody chose Allow on the TV in time. Start again. If the TV showed no question, first turn "
                             "ADB Debugging off and on again in Settings › My Fire TV › Developer Options."),
    "pairing_refused": "The TV refused the connection. Start again and choose Allow.",
    "tv_in_use": "That TV is in use. Stop the cast first.",
    "last_tv": "Keep at least one TV.",
    "invalid_clients": "Use up to 32 home-network addresses or ranges, such as 192.168.1.20 or 192.168.1.0/24, each once.",
    "invalid_buffer": "That size isn't available on this server. Choose another one.",
    "no_networks": "Enter the address of any device on your home network first, for example 192.168.1.20.",
    "invalid_networks": ("Use up to 4 home networks. Enter an address such as 192.168.1.20 or a range such as "
                         "192.168.1.0/24."),
}
_LINK_ERRORS = {
    "invalid_name": (400, "Use a name of 1 to 80 characters."),
    "invalid_url": (400, "Enter a full http or https link."),
    "link_exists": (409, "That link is already saved."),
    "link_limit": (409, "You can save up to 100 links. Remove one first."),
    "link_not_found": (404, "That link is no longer in the list."),
}
_MOVE_MESSAGES = {"same_tv": "It is already playing on that TV.", "not_playing": "Nothing is playing to move."}

log = logging.getLogger("beamos_web")

CONFIG = web.AppKey("config", Config)
STORE = web.AppKey("store", SessionStore)
LIMITER = web.AppKey("limiter", LoginLimiter)
RELAY = web.AppKey("relay", RelayClient)
CAST = web.AppKey("cast", CastManager)
DEVICE = web.AppKey("device", DeviceStream)
PAGE_HASH = web.AppKey("page_hash", str)
VIEWERS = web.AppKey("viewers", set)  # the connections that a file for a browser is being copied to
RELAY_STATUS = web.AppKey("relay_status", "RelayStatus")
HTTP = web.AppKey("http", aiohttp.ClientSession)
LOGIN_LOCK = web.AppKey("login_lock", asyncio.Lock)
CLIENTS_LOCK = web.AppKey("clients_lock", asyncio.Lock)
BUFFER_LOCK = web.AppKey("buffer_lock", asyncio.Lock)
STATE = web.AppKey("state", SavedState)
PAIRINGS = web.AppKey("pairings", Pairings)
FINDER = web.AppKey("finder", Finder)
PAIRING_TTL = web.AppKey("pairing_ttl", float)
TV = web.AppKey("tv", object)
PLUGINS = web.AppKey("plugins", LivePlugins)
PLUGIN_ADMIN = web.AppKey("plugin_admin", PluginAdmin)
GITHUB_LOGIN = web.AppKey("github_login", GitHubLogin)
APP_UPDATE = web.AppKey("app_update", object)  # the desktop app's side of its updates; no server has it
APP_NOTICE = web.AppKey("app_notice", object)  # a function that returns a text for the page, or None
APP_KEYS = web.AppKey("app_keys", object)  # OneTimeKeys, or None on a server
COOKIE_NAME = web.AppKey("cookie_name", str)


class _Refused(Exception):
    """Carries a finished error response out of a helper; the middleware sends it."""

    def __init__(self, response: web.Response):
        super().__init__()
        self.response = response


def err(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response({"error": {"code": code, "message": message}}, status=status, headers=headers)


@web.middleware
async def security_headers(request: web.Request, handler: Callable[..., Any]) -> web.StreamResponse:
    try:
        response = await handler(request)
    except _Refused as refused:
        response = refused.response
    except web.HTTPException as exc:
        _add_headers(request, exc.headers)
        raise
    _add_headers(request, response.headers)
    return response


def _add_headers(request: web.Request, headers: Any) -> None:
    headers.update({k: v for k, v in SECURITY_HEADERS.items() if k != "Cache-Control"})
    headers.setdefault("Cache-Control", "no-store")  # a route may set its own
    if request.app[CONFIG].origin.startswith("https://"):
        headers["Strict-Transport-Security"] = "max-age=31536000"


def current_session(request: web.Request) -> Session | None:
    return request.app[STORE].get(request.cookies.get(request.app[COOKIE_NAME]))


def require_session(request: web.Request) -> Session:
    session = current_session(request)
    if session is None:
        raise _Refused(err(401, "unauthorized", "Sign in again."))
    return session


def check_origin(request: web.Request) -> None:
    if request.headers.get("Origin") != request.app[CONFIG].origin:
        raise _Refused(err(403, "csrf_failed", "This request came from another site."))


def check_csrf(request: web.Request, session: Session) -> None:
    given = request.headers.get("X-CSRF-Token", "").encode("utf-8")
    if not hmac.compare_digest(given, session.csrf.encode("utf-8")):
        raise _Refused(err(403, "csrf_failed", "This request came from another site."))


async def read_json(request: web.Request) -> dict[str, Any]:
    # Oversized bodies raise HTTPRequestEntityTooLarge (413) from request.json(); the middleware adds headers.
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise _Refused(err(400, "bad_request", "Send a JSON body."))
    return body


def _relay_view(body: dict[str, Any]) -> dict[str, Any]:
    error = body.get("error")
    return {
        "reachable": True,
        "state": body["state"],
        "streamId": body.get("streamId"),
        "error": STREAM_ERRORS.get(error) if isinstance(error, str) else None,
    }


def _relay_down(code: str) -> dict[str, Any]:
    return {
        "reachable": False,
        "state": None,
        "streamId": None,
        "error": MESSAGES.get(code, MESSAGES["relay_unreachable"]),
    }


class RelayStatus:
    """Relay status reused for 1 s, so each browser poll does not hit the service."""

    def __init__(self, relay: RelayClient, clock: Callable[[], float]):
        self._relay = relay
        self._clock = clock
        self._value: dict[str, Any] | None = None
        self._at = 0.0

    async def get(self) -> dict[str, Any]:
        if self._value is None or self._clock() - self._at >= 1.0:
            try:
                value = _relay_view(await self._relay.current())
            except RelayError as failure:
                value = _relay_down(failure.code)
            self._value = value
            self._at = self._clock()
        return self._value

    def invalidate(self) -> None:
        self._value = None


def _raw_asset(data: bytes, content_type: str) -> Callable[[web.Request], Any]:
    async def handler(request: web.Request) -> web.Response:
        return web.Response(body=data, content_type=content_type)

    return handler


async def healthz(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


def _app_mode(request: web.Request) -> dict[str, bool]:
    return {} if request.app[APP_KEYS] is None else {"app": True}


async def app_open(request: web.Request) -> web.Response:
    """Signs the app's own window in. Only create_app(app_keys=...) adds this route."""
    if not request.app[APP_KEYS].use(request.query.get("key", "")):
        return web.Response(status=403, text="This link has been used or is too old. Open Beamos again from its menu.")
    # Not a 302: a SameSite=Strict cookie is not sent on a redirect that another program started.
    resp = web.Response(text='<!doctype html><meta http-equiv="refresh" content="0;url=/">', content_type="text/html")
    session = request.app[STORE].create()
    # Not Secure: WebKit on macOS 15 drops such a cookie on http://127.0.0.1, the only address an app has.
    resp.set_cookie(request.app[COOKIE_NAME], session.id, path="/", secure=False, httponly=True, samesite="Strict")
    log.info("app window signed in")
    return resp


async def session_info(request: web.Request) -> web.Response:
    session = current_session(request)
    if session is None:
        return web.json_response({"authenticated": False, **_app_mode(request)})
    tvs = [{"id": tv.id, "name": tv.name, "kind": tv.kind} for tv in request.app[STATE].tvs]
    return web.json_response({"authenticated": True, "csrfToken": session.csrf, "tvs": tvs, "canSave": request.app[STATE].can_save,
                              **({"allowNoTvs": True} if request.app[STATE].allow_no_tvs else {}), **_app_mode(request)})


async def login(request: web.Request) -> web.Response:
    check_origin(request)
    limiter = request.app[LIMITER]
    # Held from the limit check to the recorded outcome, so parallel guesses cannot all pass the check first.
    async with request.app[LOGIN_LOCK]:
        retry = limiter.retry_after()
        if retry > 0:
            return err(
                429, "rate_limited", "Too many attempts. Try again later.", headers={"Retry-After": str(retry)}
            )
        body = await read_json(request)
        password = body.get("password")
        if not isinstance(password, str) or len(password) > 1024:
            raise _Refused(err(400, "bad_request", "Send a password of at most 1024 characters."))

        loop = asyncio.get_running_loop()
        if not await loop.run_in_executor(None, verify_password, password, request.app[STATE].password_hash):
            limiter.record_failure()
            log.info("login failed")
            return err(401, "bad_password", "Wrong password.")
        limiter.reset()

    store = request.app[STORE]
    store.delete(request.cookies.get(request.app[COOKIE_NAME]))
    session = store.create()
    log.info("login ok")
    resp = web.Response(status=204)
    resp.set_cookie(request.app[COOKIE_NAME], session.id, path="/", secure=True, httponly=True, samesite="Strict")
    return resp


async def logout(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    request.app[STORE].delete(session.id)
    resp = web.Response(status=204)
    resp.del_cookie(request.app[COOKIE_NAME], path="/", secure=True, httponly=True, samesite="Strict")
    return resp


async def status(request: web.Request) -> web.Response:
    require_session(request)
    cast = request.app[CAST]
    relay, device = await asyncio.gather(_fresh_relay(request), request.app[DEVICE].view())
    notice = request.app[APP_NOTICE]()
    return web.json_response({"cast": cast.snapshot(), "relay": relay, "device": device, "page": request.app[PAGE_HASH], **({"notice": notice} if notice else {})})


async def _fresh_relay(request: web.Request) -> dict[str, Any]:
    cast = request.app[CAST]
    cache = request.app[RELAY_STATUS]
    # A cached reading may predate the job's stream, so a playing cast is checked against a fresh reading.
    playing = cast.snapshot()["phase"] == "playing"
    if playing:
        cache.invalidate()
    relay = await cache.get()
    if playing and relay["reachable"] and relay["streamId"] != cast.stream_id:
        cast.mark_ended()
    return relay


def _source(body: dict[str, Any]) -> str | dict[str, str]:
    """What a body asks to play: its url, or its choiceId as the relay client takes it."""
    has_url = "url" in body
    has_choice = "choiceId" in body
    url = body.get("url")
    choice_id = body.get("choiceId")
    choice = {"choiceId": choice_id} if isinstance(choice_id, str) and len(choice_id) == 32 and all(c in "0123456789abcdef" for c in choice_id) else None
    if has_url == has_choice or (has_choice and choice is None):
        raise _Refused(err(400, "invalid_url", "Enter a full http or https link."))
    if has_url and not valid_url(url):
        raise _Refused(err(400, "invalid_url", "Enter a full http or https link."))
    return choice if has_choice else url


def _remember(request: web.Request, body: dict[str, Any]) -> None:
    if "url" in body and body.get("remember") is True:  # only the page's own link form and lists send it
        request.app[STATE].remember_link(body["url"])


async def cast_start(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    body = await read_json(request)
    source = _source(body)
    tv_id = body.get("tv")
    if not isinstance(tv_id, str) or tv_id not in {tv.id for tv in request.app[STATE].tvs}:
        raise _Refused(err(400, "unknown_tv", "Choose a TV from the list."))

    cast = request.app[CAST]
    await _fresh_relay(request)  # a playing project cast that already ended must not block this cast
    try:
        snapshot = cast.start(tv_id, source)
    except CastBusy:
        return err(409, "cast_in_progress", "A cast is already in progress.")
    except KeyError:  # the TV was deleted while _fresh_relay was awaiting
        return err(400, "unknown_tv", "Choose a TV from the list.")
    _remember(request, body)
    request.app[RELAY_STATUS].invalidate()
    return web.json_response({"cast": snapshot}, status=202)


def _stream_id(value: Any) -> str:
    if not isinstance(value, str) or not DEVICE_STREAM_ID.fullmatch(value):
        raise _Refused(err(400, "bad_request", "Send the id of the stream."))
    return value


async def device_start(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    body = await read_json(request)
    source = _source(body)
    replace = None if body.get("replace") is None else _stream_id(body["replace"])
    await _apply_buffer(request.app)  # a restarted relay forgets it
    try:
        view = await request.app[DEVICE].start(source, replace)
    except DeviceUnsupported:
        return err(503, "device_unavailable", "The streaming service is an older version that can't do this. Update it.")
    except DeviceBusy:
        return err(409, "device_busy", "Something else is already playing in a browser.")
    except RelayError as failure:
        if failure.code == "stream_changed":
            return err(409, "device_busy", "Something else is already playing in a browser.")
        return _relay_failed(failure)
    _remember(request, body)
    log.info("device stream started")
    return web.json_response({"device": view}, status=202)


async def device_stop(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    stream_id = _stream_id((await read_json(request)).get("streamId"))
    try:
        view = await request.app[DEVICE].stop(stream_id)
    except RelayError as failure:
        if failure.code == "stream_changed":
            return err(409, "stream_changed", STREAM_CHANGED)
        return _relay_failed(failure)
    log.info("device stream stopped")
    return web.json_response({"device": view})


async def device_media(request: web.Request) -> web.StreamResponse:
    """Copies the relay's playlist or segment to the signed-in browser, chunk by chunk."""
    require_session(request)
    name = request.match_info["name"]
    out = web.StreamResponse()
    # Set here, not taken from the relay, which opens pages nobody vouches for.
    out.content_type = "video/mp2t" if name.endswith(".ts") else "application/vnd.apple.mpegurl"
    viewer, viewers = request.transport, request.app[VIEWERS]
    viewers.add(viewer)
    try:
        # A viewer that stops reading blocks the write, which the client's own timeout does not see.
        async with (asyncio.timeout(DEVICE_MEDIA_SECONDS),
                    request.app[RELAY].device_media(request.match_info["stream_id"], name) as media):
            if media.status == 404:
                return err(404, "stream_not_found", "That stream has ended, or no longer has this part.")
            if media.status != 200:
                return _relay_failed(RelayError("relay_bad_response"))
            out.content_length = media.content_length
            _add_headers(request, out.headers)  # the middleware comes too late for a reply that is already on its way
            await out.prepare(request)
            async for chunk in media.content.iter_any():
                await out.write(chunk)
            await out.write_eof()
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        if not out.prepared:
            return _relay_failed(RelayError("relay_unreachable"))
        if viewer is not None:
            viewer.abort()  # the rest never comes, or the viewer has left. close() would wait for one that does not read
    finally:
        viewers.discard(viewer)
    return out


async def links_get(request: web.Request) -> web.Response:
    require_session(request)
    return web.json_response(request.app[STATE].links)


def _link_change(change: Callable[[web.Request, SavedState], Any]) -> Callable[[web.Request], Any]:
    """Wraps a change to the stream links: the checks, the refusals, then both lists as they are now."""

    async def handler(request: web.Request) -> web.Response:
        session = require_session(request)
        check_origin(request)
        check_csrf(request, session)
        _require_saving(request)
        state = request.app[STATE]
        try:
            await change(request, state)
        except LinkRefused as refused:
            status, message = _LINK_ERRORS[refused.code]
            return err(status, refused.code, message)
        except OSError:
            return err(503, "state_unavailable", _SETTINGS_MESSAGES["state_unavailable"])
        return web.json_response(state.links)

    return handler


@_link_change
async def link_save(request: web.Request, state: SavedState) -> None:
    body = await read_json(request)
    state.save_link(body.get("name"), body.get("url"))


@_link_change
async def link_rename(request: web.Request, state: SavedState) -> None:
    body = await read_json(request)
    state.rename_link(request.match_info["link_id"], body.get("name"))


@_link_change
async def link_remove(request: web.Request, state: SavedState) -> None:
    state.remove_link(request.match_info["link_id"])


@_link_change
async def links_clear_recent(request: web.Request, state: SavedState) -> None:
    state.clear_recent_links()


async def stop(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    body = await read_json(request)
    stream_id = body.get("streamId")
    if "streamId" not in body or not (
        stream_id is None or (isinstance(stream_id, str) and 1 <= len(stream_id) <= 128)
    ):
        raise _Refused(err(400, "bad_request", "Send a streamId of 1 to 128 characters, or null."))

    cast = request.app[CAST]
    cache = request.app[RELAY_STATUS]
    active = cast.snapshot()["phase"] in ACTIVE

    if stream_id is None:
        if active and cast.stream_id is None:
            await cast.cancel()
            cache.invalidate()
            return web.json_response({"cast": cast.snapshot(), "relay": await cache.get()})
        if active:
            return err(409, "stream_changed", STREAM_CHANGED)
        return err(409, "nothing_to_stop", "Nothing is running.")

    if active and cast.stream_id != stream_id:
        # An active job must never stop a stream it did not start, so refuse before the relay is called.
        return err(409, "stream_changed", STREAM_CHANGED)
    if active:
        await cast.cancel()
    try:
        relay_body = await request.app[RELAY].stop(stream_id)
    except RelayError as failure:
        if failure.code == "stream_changed":
            log.info("stop streamId-scoped result=stream_changed")
            return err(409, "stream_changed", STREAM_CHANGED)
        log.info("stop streamId-scoped result=error")
        return _relay_failed(failure)
    finally:
        cache.invalidate()
    log.info("stop streamId-scoped result=ok")
    cast.release_tv(stream_id)
    return web.json_response({"cast": cast.snapshot(), "relay": _relay_view(relay_body)})


def _require_saving(request: web.Request) -> None:
    if not request.app[STATE].can_save:
        raise _Refused(err(503, "state_unavailable", _SETTINGS_MESSAGES["state_unavailable"]))


def _save_tvs(app: web.Application, tvs: list[TvConfig]) -> None:
    """Save the list and hand it to the cast manager. No await here, so no other request can interleave."""
    try:
        app[STATE].save_tvs(tuple(tvs))
    except ConfigError:
        raise _Refused(err(400, "invalid_tv", _SETTINGS_MESSAGES["invalid_tv"]))
    except (StateUnavailable, OSError):
        raise _Refused(err(503, "state_unavailable", _SETTINGS_MESSAGES["state_unavailable"]))
    app[CAST].replace_tvs(app[STATE].tvs)


def _settings_error(failure: SettingsError, protocol: str | None = None) -> web.Response:
    """protocol: the pairing's, when there is one, for the texts its kind words differently."""
    own = {} if protocol is None else devices.pairing_step(protocol)[0].messages
    return err(failure.status, failure.code, own.get(failure.code) or _SETTINGS_MESSAGES[failure.code])


def _tv_list(app: web.Application, tvs: list[TvConfig]) -> list[dict]:
    """The TV list for the browser; needsPairing may come from a TV's controller."""
    return public_tvs(tvs, needs_pairing=getattr(app[TV], "needs_pairing", lambda tv: False))


def _is_ipv4(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return True


def _is_special_ipv4(value: str) -> bool:
    """Loopback, link-local, multicast, 0.0.0.0 and broadcast can never be a TV; only called after _is_ipv4."""
    address = ipaddress.IPv4Address(value)
    return (address.is_loopback or address.is_link_local or address.is_multicast or address.is_unspecified
            or address == ipaddress.IPv4Address("255.255.255.255"))


def _desired_clients(app: web.Application) -> list[str] | None:
    """The list the relay should hold: None when restriction is off, else the saved entries plus every TV host."""
    restrict, clients = app[STATE].clients_setting
    if not restrict:
        return None
    desired = list(clients)
    for tv in app[STATE].tvs:
        if tv.host not in desired:
            desired.append(tv.host)
    return desired


async def _apply_clients(app: web.Application) -> bool:
    # Held across compute and PUT so a slower older push cannot land after a newer one.
    async with app[CLIENTS_LOCK]:
        try:
            await app[RELAY].put_clients(_desired_clients(app))
        except RelayError as failure:
            log.warning("clients apply failed code=%s", failure.code)
            return False
    return True


async def _clients_applied(app: web.Application) -> bool:
    desired = _desired_clients(app)
    try:
        current = await app[RELAY].get_clients()
    except RelayError:
        return False
    if desired is None or current is None:
        return desired is None and current is None
    return set(current) == set(desired)


async def _require_password(request: web.Request, given: str) -> None:
    """Checks the password for a sensitive change. The caller holds LOGIN_LOCK; a failure raises _Refused."""
    limiter = request.app[LIMITER]
    retry = limiter.retry_after()
    if retry > 0:
        raise _Refused(err(429, "rate_limited", "Too many attempts. Try again later.",
                           headers={"Retry-After": str(retry)}))
    if not await asyncio.get_running_loop().run_in_executor(
            None, verify_password, given, request.app[STATE].password_hash):
        limiter.record_failure()
        log.info("password change failed")
        raise _Refused(err(401, "bad_password", "Wrong password."))
    limiter.reset()


async def password(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    _require_saving(request)
    body = await read_json(request)
    current, new = body.get("current"), body.get("new")
    if not isinstance(current, str) or len(current) > 1024 or not isinstance(new, str):
        raise _Refused(err(400, "bad_request", "Send the current and new passwords."))
    if not 12 <= len(new) <= 1024:
        raise _Refused(err(400, "weak_password", _SETTINGS_MESSAGES["weak_password"]))

    state = request.app[STATE]
    # Held from the limit check to the recorded outcome, as in login.
    async with request.app[LOGIN_LOCK]:
        await _require_password(request, current)
        hashed = await asyncio.get_running_loop().run_in_executor(None, hash_password, new)
        try:
            state.save_password_hash(hashed)
        except OSError:
            log.info("password change save failed")
            return err(503, "state_unavailable", _SETTINGS_MESSAGES["state_unavailable"])
    request.app[STORE].delete_others(session.id)
    log.info("password changed")
    return web.Response(status=204)


async def settings_tvs(request: web.Request) -> web.Response:
    require_session(request)
    return web.json_response({"tvs": _tv_list(request.app, request.app[STATE].tvs)})


async def tv_add(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    _require_saving(request)
    body = await read_json(request)
    state = request.app[STATE]
    invalid = err(400, "invalid_tv", _SETTINGS_MESSAGES["invalid_tv"])
    host, kind, name = body.get("host"), body.get("kind"), body.get("name")
    device = devices.find(kind)
    if (set(body) - {"kind", "host", "name"} or device is None or device.add_timeout is None or not _is_ipv4(host) or _is_special_ipv4(host)
            or (name is not None and not isinstance(name, str)) or any(t.host == host for t in state.tvs)):
        raise _Refused(invalid)
    given = name.strip() if isinstance(name, str) else ""
    if len(given) > 40:
        raise _Refused(invalid)
    if len(state.tvs) >= MAX_TVS:
        raise _Refused(err(409, "tv_limit", _SETTINGS_MESSAGES["tv_limit"]))
    try:
        device_name = await asyncio.wait_for(request.app[TV].identify(host), device.add_timeout)
    except Exception:  # any failure to reach the device is the same answer to the page
        raise _Refused(err(502, "tv_unreachable", _SETTINGS_MESSAGES["tv_unreachable"]))
    # Another request may have saved while identify was awaited, so the checks run again.
    if any(t.host == host for t in state.tvs):
        raise _Refused(invalid)
    if len(state.tvs) >= MAX_TVS:
        raise _Refused(err(409, "tv_limit", _SETTINGS_MESSAGES["tv_limit"]))
    final = given or device_name.strip()[:40] or device.label
    if any(t.name.strip().lower() == final.lower() for t in state.tvs):
        raise _Refused(invalid)
    tv_id = derive_id(final, {t.id for t in state.tvs})
    tv = device.keyless({"id": tv_id, "name": final, "host": host})
    _save_tvs(request.app, [*state.tvs, tv])
    request.app[FINDER].learn(tv)
    log.info("tv added tv=%s kind=%s", tv_id, device.kind)
    await _apply_clients(request.app)
    return web.json_response({"tvs": _tv_list(request.app, state.tvs)}, status=201)


async def clients_get(request: web.Request) -> web.Response:
    require_session(request)
    restrict, clients = request.app[STATE].clients_setting
    return web.json_response({"restrict": restrict, "clients": list(clients),
                              "applied": await _clients_applied(request.app)})


async def clients_put(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    _require_saving(request)
    body = await read_json(request)
    restrict, clients = body.get("restrict"), body.get("clients")
    if set(body) != {"restrict", "clients"} or type(restrict) is not bool or not isinstance(clients, list):
        raise _Refused(err(400, "invalid_clients", _SETTINGS_MESSAGES["invalid_clients"]))
    state = request.app[STATE]
    try:
        state.save_clients_setting(restrict, clients)
    except ConfigError:
        raise _Refused(err(400, "invalid_clients", _SETTINGS_MESSAGES["invalid_clients"]))
    except (StateUnavailable, OSError):
        raise _Refused(err(503, "state_unavailable", _SETTINGS_MESSAGES["state_unavailable"]))
    applied = await _apply_clients(request.app)
    saved = list(state.clients_setting[1])
    log.info("clients setting saved restrict=%s count=%d applied=%s", restrict, len(saved), applied)
    return web.json_response({"restrict": restrict, "clients": saved, "applied": applied})


async def _apply_buffer(app: web.Application) -> dict | RelayError:
    """Sends the saved size; returns the relay's view of it, or why there is none."""
    # Held across read and PUT so a slower older push cannot land after a newer one.
    async with app[BUFFER_LOCK]:
        try:
            return await app[RELAY].put_buffer(app[STATE].buffer_setting)
        except RelayError as failure:
            log.info("buffer apply failed code=%s status=%s", failure.code, failure.status)
            return failure


async def _relay_buffer(app: web.Application) -> dict | RelayError:
    try:
        return await app[RELAY].get_buffer()
    except RelayError as failure:
        return failure


def _buffer_view(app: web.Application, relay: dict | RelayError) -> dict[str, Any]:
    known = None if isinstance(relay, RelayError) else relay
    saved = app[STATE].buffer_setting
    return {"megabytes": saved, "applied": known is not None and known["megabytes"] == saved, "relay": known,
            "supported": known is not None or relay.status != 404}  # a relay older than this setting has no such route


async def buffer_get(request: web.Request) -> web.Response:
    require_session(request)
    return web.json_response(_buffer_view(request.app, await _relay_buffer(request.app)))


async def buffer_put(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    _require_saving(request)
    body = await read_json(request)
    size = body.get("megabytes")
    refused = err(400, "invalid_buffer", _SETTINGS_MESSAGES["invalid_buffer"])
    if set(body) != {"megabytes"} or not valid_buffer(size):
        raise _Refused(refused)
    limits = await _relay_buffer(request.app) if size is not None else None
    if isinstance(limits, dict) and not limits["min"] <= size <= limits["max"]:
        raise _Refused(refused)
    try:
        request.app[STATE].save_buffer_setting(size)
    except (StateUnavailable, OSError):
        raise _Refused(err(503, "state_unavailable", _SETTINGS_MESSAGES["state_unavailable"]))
    view = _buffer_view(request.app, await _apply_buffer(request.app))
    log.info("buffer setting saved megabytes=%s applied=%s", size, view["applied"])
    return web.json_response(view)


async def update_get(request: web.Request) -> web.Response:
    require_session(request)
    return web.json_response(request.app[APP_UPDATE].view)


async def update_ask(request: web.Request) -> web.Response:
    """Passes on one fixed word. The app decides, and installs only after a click in its own dialog."""
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    if await read_json(request) != {}:
        raise _Refused(err(400, "bad_request", "This takes no fields."))
    await request.app[APP_UPDATE].ask(request.match_info["what"])
    return web.json_response({}, status=202)


async def update_auto(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    body = await read_json(request)
    if set(body) != {"on"} or not isinstance(body["on"], bool):
        raise _Refused(err(400, "bad_request", "Send on as true or false."))
    request.app[APP_UPDATE].set_auto(body["on"])
    return web.json_response({}, status=202)


def _pairing_entry(tv: TvConfig) -> dict[str, Any]:
    entry = {"id": tv.id, "name": tv.name, "host": tv.host}
    if tv.companion_port is not None:
        entry["companion_port"] = tv.companion_port
    return entry


def _pairing_view(app: web.Application, pairing_id: str, protocol: str) -> dict[str, Any]:
    _, step = devices.pairing_step(protocol)
    return {"id": pairing_id, "expiresIn": int(app[PAIRING_TTL] if step.ttl is None else step.ttl), "protocol": protocol}


def _not_casting(app: web.Application, tv_id: str) -> None:
    if app[CAST].tv_in_use(tv_id):
        raise _Refused(err(409, "tv_in_use", _SETTINGS_MESSAGES["tv_in_use"]))


async def pairing_start(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    _require_saving(request)
    body = await read_json(request)
    state = request.app[STATE]
    invalid = err(400, "invalid_tv", _SETTINGS_MESSAGES["invalid_tv"])
    if set(body) == {"id"}:
        saved = next((t for t in state.tvs if t.id == body["id"]), None) if isinstance(body["id"], str) else None
        if saved is None or not devices.of(saved).pairing:
            raise _Refused(invalid)
        entry = _pairing_entry(saved)
        protocol = devices.of(saved).repair(saved)
    elif set(body) == {"id", "kind"}:  # a saved TV switches to the kind that replaces its own
        saved, device = next((t for t in state.tvs if t.id == body["id"]), None), devices.find(body["kind"])
        if saved is None or device is None or device.replaces != saved.kind:
            raise _Refused(invalid)
        _not_casting(request.app, saved.id)
        entry = _pairing_entry(saved)
        protocol = device.pairing[0].protocol
    elif set(body) in ({"name", "host"}, {"kind", "name", "host"}):
        device = devices.find(body["kind"]) if "kind" in body else devices.DEFAULT
        # The default kind is only ever meant by leaving `kind` out.
        if device is None or not device.pairing or ("kind" in body and device is devices.DEFAULT):
            raise _Refused(invalid)
        name = body["name"].strip() if isinstance(body["name"], str) else ""
        host = body["host"]
        if (not 1 <= len(name) <= 40 or not _is_ipv4(host) or ("kind" in body and _is_special_ipv4(host))
                or any(t.host == host for t in state.tvs)):
            raise _Refused(invalid)
        if len(state.tvs) >= MAX_TVS:
            raise _Refused(err(409, "tv_limit", _SETTINGS_MESSAGES["tv_limit"]))
        entry = {"id": derive_id(name, {t.id for t in state.tvs}), "name": name, "host": host}
        protocol = device.pairing[0].protocol
    else:
        raise _Refused(invalid)
    try:
        pairing_id = await request.app[PAIRINGS].start(entry, protocol)
    except SettingsError as failure:
        return _settings_error(failure, protocol)
    return web.json_response({"pairing": _pairing_view(request.app, pairing_id, protocol)}, status=201)


async def pairing_pin(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    body = await read_json(request)
    state, pairings = request.app[STATE], request.app[PAIRINGS]
    protocol = pairings.protocol  # finish() closes the pairing
    saved = next((t for t in state.tvs if t.id == pairings.tv_id), None)
    if protocol is not None and saved is not None and devices.pairing_step(protocol)[0] is not devices.of(saved):
        _not_casting(request.app, saved.id)  # its cast belongs to the old kind
    try:
        entry, protocol, identifier, credentials = await pairings.finish(request.match_info["pid"], body.get("pin"))
    except SettingsError as failure:
        return _settings_error(failure, protocol)
    saved = next((t for t in state.tvs if t.id == entry["id"]), None)
    device, step = devices.pairing_step(protocol)
    tv = device.paired(entry, protocol, identifier, credentials, saved)
    if tv is None:
        return err(404, "pairing_not_found", _SETTINGS_MESSAGES["pairing_not_found"])
    current = state.tvs
    tvs = [tv if t.id == tv.id else t for t in current]
    if not any(t.id == tv.id for t in current):
        tvs.append(tv)
    _save_tvs(request.app, tvs)
    request.app[FINDER].learn(tv, fresh=True)  # a new pairing proves which device is at the address now
    await _apply_clients(request.app)
    log.info("tv paired tv=%s protocol=%s", tv.id, protocol)
    body_out: dict[str, Any] = {"tvs": _tv_list(request.app, request.app[STATE].tvs)}
    if step.next is not None:  # this step is done; the next is a second PIN on a new pairing
        try:
            pairing_id = await request.app[PAIRINGS].start(_pairing_entry(tv), step.next)
        except SettingsError:
            log.info("pairing %s_not_started tv=%s", step.next, tv.id)
        else:
            body_out["pairing"] = _pairing_view(request.app, pairing_id, step.next)
    return web.json_response(body_out)


async def pairing_approval(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    await read_json(request)
    protocol = request.app[PAIRINGS].protocol  # approve() closes the pairing
    try:
        entry = await request.app[PAIRINGS].approve(request.match_info["pid"])
    except SettingsError as failure:
        return _settings_error(failure, protocol)
    if entry is None:
        return web.json_response({"pairing": {"state": "waiting"}}, status=202)
    state = request.app[STATE]
    device, _ = devices.pairing_step(protocol)
    if any(t.id == entry["id"] and t.kind == device.kind for t in state.tvs):
        tvs = list(state.tvs)  # a re-pair of the same TV keeps the list as it is, whatever its address now
    else:
        tvs = [*state.tvs, device.keyless(entry)]
    _save_tvs(request.app, tvs)
    request.app[FINDER].learn(next(t for t in request.app[STATE].tvs if t.id == entry["id"]))
    await _apply_clients(request.app)
    log.info("tv paired tv=%s protocol=%s", entry["id"], protocol)
    return web.json_response({"tvs": _tv_list(request.app, request.app[STATE].tvs)})


async def pairing_cancel(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    await request.app[PAIRINGS].cancel(request.match_info["pid"])
    return web.Response(status=204)


async def tv_delete(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    _require_saving(request)
    await _fresh_relay(request)  # a cast that already ended at the relay must not block this delete
    tv_id = request.match_info["tv_id"]
    state = request.app[STATE]
    if not any(t.id == tv_id for t in state.tvs):
        raise _Refused(err(404, "unknown_tv", "That TV isn't in the list."))
    if request.app[CAST].tv_in_use(tv_id) or request.app[PAIRINGS].tv_id == tv_id:
        raise _Refused(err(409, "tv_in_use", _SETTINGS_MESSAGES["tv_in_use"]))
    if len(state.tvs) == 1 and not state.allow_no_tvs:
        raise _Refused(err(409, "last_tv", _SETTINGS_MESSAGES["last_tv"]))
    _save_tvs(request.app, [t for t in state.tvs if t.id != tv_id])
    await _apply_clients(request.app)
    log.info("tv removed tv=%s", tv_id)
    return web.json_response({"tvs": _tv_list(request.app, state.tvs)})


async def discovery_get(request: web.Request) -> web.Response:
    require_session(request)
    return web.json_response(request.app[FINDER].view())


async def discovery_start(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    _require_saving(request)
    await read_json(request)
    try:
        request.app[FINDER].start()
    except NoNetworks:
        return err(400, "no_networks", _SETTINGS_MESSAGES["no_networks"])
    return web.json_response(request.app[FINDER].view(), status=202)


async def networks_put(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    _require_saving(request)
    body = await read_json(request)
    invalid = err(400, "invalid_networks", _SETTINGS_MESSAGES["invalid_networks"])
    if set(body) != {"networks"}:
        raise _Refused(invalid)
    try:
        networks = list(parse_networks(body["networks"]))
    except ConfigError:
        raise _Refused(invalid)
    state = request.app[STATE]
    tv_networks = {network_of(tv.host) for tv in state.tvs} - {None}
    # The page shows only removable networks, so a saved network that holds a TV is kept although it is omitted.
    networks += [net for net in state.networks if net in tv_networks and net not in networks]
    if len(tv_networks | set(networks)) > MAX_NETWORKS:
        raise _Refused(invalid)
    try:
        state.save_networks(networks)
    except ConfigError:
        raise _Refused(invalid)
    except (StateUnavailable, OSError):
        raise _Refused(err(503, "state_unavailable", _SETTINGS_MESSAGES["state_unavailable"]))
    return web.json_response(request.app[FINDER].view())


async def cast_move(request: web.Request) -> web.Response:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)
    body = await read_json(request)
    tv_id = body.get("tv")
    if not isinstance(tv_id, str) or tv_id not in {t.id for t in request.app[STATE].tvs}:
        raise _Refused(err(400, "unknown_tv", "Choose a TV from the list."))
    await _fresh_relay(request)  # a cast whose stream already changed must read as not playing
    try:
        snapshot = request.app[CAST].move(tv_id)
    except CastConflict as conflict:
        return err(409, conflict.code, _MOVE_MESSAGES[conflict.code])
    except KeyError:  # the TV was deleted while _fresh_relay was awaiting
        return err(400, "unknown_tv", "Choose a TV from the list.")
    request.app[RELAY_STATUS].invalidate()
    return web.json_response({"cast": snapshot}, status=202)


def _file_response(directory: Path, name: str) -> web.Response:
    content_type = STATIC_TYPES.get(Path(name).suffix)
    path = file_in(directory, name)
    if content_type is None or path is None:
        raise web.HTTPNotFound()
    charset = "utf-8" if content_type in STATIC_TEXT else None
    return web.Response(body=path.read_bytes(), content_type=content_type, charset=charset)


async def static_file(request: web.Request) -> web.Response:
    return _file_response(STATIC, request.match_info["name"])


async def device_file(request: web.Request) -> web.Response:
    return _file_response(STATIC / "devices", request.match_info["name"])


def _page_hash() -> str:
    """Changes when any of our own page files does. A tab compares it to know that it runs an older page."""
    digest = hashlib.sha256()
    for path in sorted(p for p in STATIC.rglob("*") if p.is_file()):
        body = path.read_bytes()
        digest.update(f"{path.relative_to(STATIC).as_posix()} {len(body)} ".encode() + body)
    return digest.hexdigest()[:12]


async def index(request: web.Request) -> web.Response:
    return web.Response(body=request.app[PLUGINS].page, content_type="text/html", charset="utf-8")


async def plugin_file(request: web.Request) -> web.Response:
    directory = request.app[PLUGINS].static.get(request.match_info["plugin"])
    if directory is None:
        raise web.HTTPNotFound()
    return _file_response(directory, request.match_info["name"])


@web.middleware
async def plugin_routes(request: web.Request, handler: Callable[..., Any]) -> web.StreamResponse:
    if request.match_info.http_exception is None:
        return await handler(request)  # core's routes always win
    match = await request.app[PLUGINS].resolve(request)
    failure = match.http_exception
    if failure is None:
        request.match_info.update(match)
        return await match.handler(request)
    if failure.status == 405 and request.match_info.http_exception.status == 404:
        raise failure
    return await handler(request)


def _plugin_route(handler: Callable[[web.Request], Any]) -> Callable[[web.Request], Any]:
    """Sends a plugin change's refusal as the browser error shape."""

    async def wrapped(request: web.Request) -> web.Response:
        try:
            return await handler(request)
        except PluginRefused as refused:
            return err(refused.status, refused.code, refused.message)

    return wrapped


def _plugin_body_check(request: web.Request) -> None:
    session = require_session(request)
    check_origin(request)
    check_csrf(request, session)


async def _casting(request: web.Request) -> bool:
    request.app[RELAY_STATUS].invalidate()
    relay = await _fresh_relay(request)
    phase = request.app[CAST].snapshot()["phase"]
    return (phase in ACTIVE or phase == "playing" or relay["state"] not in (None, "idle", "failed")
            or await request.app[DEVICE].playing())


async def plugins_get(request: web.Request) -> web.Response:
    require_session(request)
    return web.json_response(await request.app[PLUGIN_ADMIN].view())


@_plugin_route
async def plugins_check(request: web.Request) -> web.Response:
    _plugin_body_check(request)
    body = await read_json(request)
    return web.json_response(await request.app[PLUGIN_ADMIN].check(body.get("repo")))


@_plugin_route
async def plugins_check_update(request: web.Request) -> web.Response:
    _plugin_body_check(request)
    await read_json(request)
    return web.json_response(await request.app[PLUGIN_ADMIN].check_update(request.match_info["name"]))


@_plugin_route
async def plugins_install(request: web.Request) -> web.Response:
    _plugin_body_check(request)
    body = await read_json(request)
    check_id = body.get("checkId")
    if not isinstance(check_id, str):
        raise _Refused(err(400, "bad_request", "Send a checkId."))
    if await _casting(request):
        return err(409, "casting", CASTING)
    return web.json_response(await request.app[PLUGIN_ADMIN].install(check_id))


@_plugin_route
async def plugins_remove(request: web.Request) -> web.Response:
    _plugin_body_check(request)
    name = request.match_info["name"]
    if await _casting(request):
        return err(409, "casting", CASTING)
    return web.json_response(await request.app[PLUGIN_ADMIN].remove(name))


@_plugin_route
async def github_start(request: web.Request) -> web.Response:
    _plugin_body_check(request)
    await read_json(request)
    return web.json_response(await request.app[GITHUB_LOGIN].start())


async def github_status(request: web.Request) -> web.Response:
    require_session(request)
    return web.json_response(request.app[GITHUB_LOGIN].status())


@_plugin_route
async def github_sign_out(request: web.Request) -> web.Response:
    _plugin_body_check(request)
    await request.app[GITHUB_LOGIN].sign_out()
    return web.Response(status=204)


def _relay_failed(failure: RelayError) -> web.Response:
    return err(502, failure.code, MESSAGES.get(failure.code, MESSAGES["relay_unreachable"]))


def _guarded(method: str, handler: Callable[..., Any]) -> Callable[[web.Request], Any]:
    """Wraps a plugin route: a plugin route cannot skip these checks."""

    async def guarded(request: web.Request) -> web.Response:
        session = require_session(request)
        if method != "GET":
            check_origin(request)
            check_csrf(request, session)
        return await handler(request)

    return guarded


CAST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
BEARER = "Bearer "


def require_project(request: web.Request) -> str:
    header = request.headers.get("Authorization", "")
    key = header[len(BEARER):] if header.startswith(BEARER) else None
    config = request.app[CONFIG]
    project = project_for(config.api_keys, key, config.token)
    if project is None:
        log.info("api auth failed")
        raise _Refused(err(401, "unauthorized", "Send a valid API key.", headers={"WWW-Authenticate": "Bearer"}))
    return project


def _cast_id(request: web.Request) -> str:
    cast_id = request.match_info["castId"]
    if not CAST_ID.fullmatch(cast_id):
        raise CastNotFound()
    return cast_id


def _api_log(project: str, action: str, result: str) -> None:
    log.info("api project=%s action=%s result=%s", project, action, result)


_CONFLICTS = {
    "not_playing": "This cast isn't playing.",
    "not_paused": "This cast isn't paused.",
    "cast_expired": "This cast is more than 3 hours old. Start a new one.",
    "cast_in_progress": "A cast is already in progress.",
    "stream_changed": STREAM_CHANGED,
}


def _api(action: str, status: int = 200) -> Callable[..., Any]:
    """Wrap an API handler: authenticate, then map the cast errors to responses and log one line."""

    def wrap(fn: Callable[..., Any]) -> Callable[[web.Request], Any]:
        async def handler(request: web.Request) -> web.Response:
            project = require_project(request)
            try:
                view = await fn(request, project)
            except CastNotFound:
                _api_log(project, action, "cast_not_found")
                return err(404, "cast_not_found", "No cast with that id for this key.")
            except CastConflict as conflict:
                _api_log(project, action, conflict.code)
                return err(409, conflict.code, _CONFLICTS[conflict.code])
            except CastBusy:
                _api_log(project, action, "cast_in_progress")
                return err(409, "cast_in_progress", _CONFLICTS["cast_in_progress"])
            except RelayError as failure:
                _api_log(project, action, failure.code)
                return _relay_failed(failure)
            finally:
                request.app[RELAY_STATUS].invalidate()
            _api_log(project, action, "ok")
            return web.json_response({"cast": view}, status=status)

        return handler

    return wrap


async def api_tvs(request: web.Request) -> web.Response:
    require_project(request)
    return web.json_response({"tvs": [{"id": tv.id, "name": tv.name, "kind": tv.kind} for tv in request.app[STATE].tvs]})


@_api("start", 202)
async def api_start(request: web.Request, project: str) -> dict[str, Any]:
    body = await read_json(request)
    url = body.get("url")
    if not valid_url(url):
        raise _Refused(err(400, "invalid_url", "Enter a full http or https link."))
    tv_id = body.get("tvId")
    if not isinstance(tv_id, str) or tv_id not in {tv.id for tv in request.app[STATE].tvs}:
        raise _Refused(err(400, "unknown_tv", "Use a TV id from GET /api/v1/tvs."))
    cast = request.app[CAST]
    await _fresh_relay(request)  # a playing project cast that already ended must not block this cast
    try:
        cast.start(tv_id, url, owner=project)
    except KeyError:  # the TV was deleted while _fresh_relay was awaiting
        raise _Refused(err(400, "unknown_tv", "Use a TV id from GET /api/v1/tvs."))
    return cast.view(cast.cast_id, project)


@_api("get")
async def api_get(request: web.Request, project: str) -> dict[str, Any]:
    cast_id = _cast_id(request)
    cast = request.app[CAST]
    cast.view(cast_id, project)  # ownership first: never refresh the relay for another key
    await _fresh_relay(request)
    return cast.view(cast_id, project)


@_api("stop")
async def api_stop(request: web.Request, project: str) -> dict[str, Any]:
    return await request.app[CAST].stop_cast(_cast_id(request), project)


@_api("pause")
async def api_pause(request: web.Request, project: str) -> dict[str, Any]:
    return await request.app[CAST].pause(_cast_id(request), project)


@_api("resume", 202)
async def api_resume(request: web.Request, project: str) -> dict[str, Any]:
    return request.app[CAST].resume(_cast_id(request), project)


def create_app(
    config: Config,
    tv: Any,
    relay_session: aiohttp.ClientSession | None = None,
    clock: Callable[[], float] = time.monotonic,
    ready_timeout: float = 90.0,
    poll_interval: float = 0.25,
    pairing_ttl: float = 120.0,
    health: dict[str, float] | None = None,
    prober: Prober | None = None,
    plugins_dir: Path | None = None,
    github: GitHub | None = None,
    github_login_web: str = "https://github.com",
    check_ttl: float = CHECK_TTL,
    plugin_store: Path | None = None,
    app_keys: OneTimeKeys | None = None,
    app_notice: Callable[[], str | None] = lambda: None,
    app_update: Any = None,
    lan_blocked: Callable[[], bool] | None = None,
) -> web.Application:
    state = SavedState(config.state_dir, config.password_hash, config.tvs, allow_no_tvs=config.allow_no_tvs)  # ConfigError propagates to serve()
    app = web.Application(client_max_size=16 * 1024, middlewares=[security_headers, plugin_routes])
    app[CONFIG] = config
    app[STATE] = state
    app[APP_KEYS] = app_keys
    app[APP_NOTICE] = app_notice
    app[COOKIE_NAME] = COOKIE if app_keys is None else APP_COOKIE
    app[PAIRING_TTL] = pairing_ttl
    app[TV] = tv
    app[LOGIN_LOCK] = asyncio.Lock()
    app[CLIENTS_LOCK] = asyncio.Lock()
    app[BUFFER_LOCK] = asyncio.Lock()
    def relay_call(method: str, path: str, **kwargs: Any) -> Any:
        return app[RELAY].request(method, path, **kwargs)

    builtin = load_plugins(plugins_dir, error=err, read_json=read_json, relay_failed=_relay_failed, relay=relay_call)
    owns_session = relay_session is None
    if prober is None:
        prober = Prober(dial=lambda host, port: None)  # nothing is dialled unless a test or the server gives one

    async def on_startup(app: web.Application) -> None:
        if not owns_session:
            http = relay_session
        elif config.api_socket:
            http = aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=config.api_socket))
        else:
            http = aiohttp.ClientSession()
        app[HTTP] = http
        relay = RelayClient(config.api_url, config.token, http)
        app[RELAY] = relay
        async def before_launch() -> None:
            # Put the list back before every hand-off: a restarted relay forgets it.
            if not await _apply_clients(app) and state.clients_setting[0]:
                raise RuntimeError("clients not applied")
            await _apply_buffer(app)  # a failure never stops a cast: the relay then uses its own default

        app[FINDER] = Finder(
            state, prober, in_use=lambda tv_id: app[CAST].tv_in_use(tv_id) or app[PAIRINGS].tv_id == tv_id,
            saved=lambda: app[CAST].replace_tvs(state.tvs), push=lambda: _apply_clients(app),
            blocked=lan_blocked,
        )
        app[CAST] = CastManager(
            relay, tv, state.tvs, ready_timeout=ready_timeout, poll_interval=poll_interval, clock=clock,
            before_launch=before_launch, persist=state.save_cast, finder=app[FINDER], **(health or {}),
        )
        saved = state.saved_cast
        if saved is not None:
            app[CAST].restore(*saved)
        app[PAIRINGS] = Pairings(tv, clock=clock, ttl=pairing_ttl)
        if hasattr(tv, "use_relay"):  # a TV whose player page reports to the relay is read from here
            tv.use_relay(relay.current)
        app[RELAY_STATUS] = RelayStatus(relay, clock)
        app[DEVICE] = DeviceStream(relay, clock)
        app[VIEWERS] = set()
        # An app has no password to sign in with again, so its sessions last until it quits.
        app[STORE] = SessionStore(clock=clock) if app_keys is None else SessionStore(ttl=math.inf, clock=clock)
        app[LIMITER] = LoginLimiter(clock=clock)
        await app[PLUGIN_ADMIN].start()

    async def on_shutdown(app: web.Application) -> None:
        for viewer in list(app[VIEWERS]):  # else one that does not read holds up the cleanup
            if viewer is not None:
                viewer.abort()

    async def on_cleanup(app: web.Application) -> None:
        await app[PLUGIN_ADMIN].close()
        await app[GITHUB_LOGIN].close()
        await app[PAIRINGS].close()
        await app[FINDER].close()
        await app[CAST].close()
        await prober.close()
        close = getattr(tv, "close", None)  # ends the AirPlay sessions; the saved cast stays for the next start
        if close is not None:
            await close()
        if owns_session:
            await app[HTTP].close()

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(on_cleanup)

    app.router.add_get("/", index)
    app.router.add_get("/favicon.ico", _raw_asset((STATIC / "favicon.ico").read_bytes(), "image/x-icon"))
    app.router.add_get("/static/manifest.webmanifest",
                       _raw_asset((STATIC / "manifest.webmanifest").read_bytes(), "application/manifest+json"))
    app.router.add_get("/static/{name}", static_file)
    app.router.add_get("/static/devices/{name}", device_file)
    app.router.add_get("/plugins/{plugin}/{name}", plugin_file)
    # Before the {name} routes below, so "github" is never read as a plugin name.
    app.router.add_get("/api/plugins", plugins_get)
    app.router.add_post("/api/plugins/check", plugins_check)
    app.router.add_post("/api/plugins/install", plugins_install)
    app.router.add_post("/api/plugins/github", github_start)
    app.router.add_get("/api/plugins/github", github_status)
    app.router.add_delete("/api/plugins/github", github_sign_out)
    app.router.add_post("/api/plugins/{name}/check", plugins_check_update)
    app.router.add_delete("/api/plugins/{name}", plugins_remove)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/api/session", session_info)
    if app_keys is None:
        app.router.add_post("/api/login", login)
        app.router.add_post("/api/password", password)
    else:
        app.router.add_get("/app/open", app_open, allow_head=False)
    if app_update is not None:
        app[APP_UPDATE] = app_update
        app.router.add_get("/api/app/update", update_get)
        app.router.add_post("/api/app/update/{what:check|install|cancel}", update_ask)
        app.router.add_put("/api/app/update/auto", update_auto)
    app.router.add_post("/api/logout", logout)
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/tvs", settings_tvs)
    app.router.add_post("/api/pairing", pairing_start)
    app.router.add_post("/api/pairing/{pid}/pin", pairing_pin)
    app.router.add_post("/api/pairing/{pid}/approval", pairing_approval)
    app.router.add_delete("/api/pairing/{pid}", pairing_cancel)
    app.router.add_post("/api/tvs", tv_add)
    app.router.add_delete("/api/tvs/{tv_id}", tv_delete)
    app.router.add_get("/api/settings/clients", clients_get)
    app.router.add_put("/api/settings/clients", clients_put)
    app.router.add_get("/api/settings/buffer", buffer_get)
    app.router.add_put("/api/settings/buffer", buffer_put)
    app.router.add_get("/api/discovery", discovery_get)
    app.router.add_post("/api/discovery", discovery_start)
    app.router.add_put("/api/settings/networks", networks_put)
    app.router.add_get("/api/links", links_get)
    app.router.add_post("/api/links", link_save)
    app.router.add_delete("/api/links/recent", links_clear_recent)  # before {link_id}
    app.router.add_put("/api/links/{link_id}", link_rename)
    app.router.add_delete("/api/links/{link_id}", link_remove)
    app.router.add_post("/api/cast", cast_start)
    app.router.add_post("/api/cast/move", cast_move)
    app.router.add_post("/api/stop", stop)
    app.router.add_post("/api/device", device_start)
    app.router.add_post("/api/device/stop", device_stop)
    app.router.add_get(r"/api/device/{stream_id:[0-9a-f]{24}}/{name:live\.m3u8|[0-9]{1,12}\.ts}", device_media, allow_head=False)
    app.router.add_get("/api/v1/tvs", api_tvs)
    app.router.add_post("/api/v1/casts", api_start)
    app.router.add_get("/api/v1/casts/{castId}", api_get)
    app.router.add_delete("/api/v1/casts/{castId}", api_stop)
    app.router.add_post("/api/v1/casts/{castId}/pause", api_pause)
    app.router.add_post("/api/v1/casts/{castId}/resume", api_resume)
    # Plugin routes live in their own router, replaced whole on each change; core's routes are the clash check.
    app[PAGE_HASH] = _page_hash()
    page = (STATIC / "index.html").read_text(encoding="utf-8").replace("<html ", f'<html data-page="{app[PAGE_HASH]}" ', 1)
    app[PLUGINS] = LivePlugins(app.router, _guarded, page, builtin)
    store = None
    if plugin_store is not None:
        try:
            store = PluginStore(plugin_store)
        except OSError:
            log.warning("plugin store unavailable")
    github = github or GitHub()
    sign_in = GitHubLogin(config.github_client_id, config.github_app_slug, state, github, web=github_login_web)
    app[GITHUB_LOGIN] = sign_in
    app[PLUGIN_ADMIN] = PluginAdmin(
        store=store, live=app[PLUGINS], builtin_dir=plugins_dir, helpers=dict(
            error=err, read_json=read_json, relay_failed=_relay_failed, relay=relay_call),
        relay=lambda: app[RELAY], github=github, login=sign_in,
        secrets=(config.token, state.password_hash), check_ttl=check_ttl,
    )
    return app
