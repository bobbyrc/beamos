"""Environment and TVs-file configuration. Error messages name fields, never values."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from beamos_web import devices
from beamos_web.tv import TvConfig

DEFAULT_TVS_FILE = "/run/secrets/beamos-tvs"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 18764
GITHUB_CLIENT_ID = "Iv23liOLQC0a8JbV8CCz"  # Beamos's own GitHub App, for private plugins; public, not a secret
GITHUB_APP_SLUG = "beamos-plugins"

_TV_ID = re.compile(r"[a-z0-9-]{1,32}")
_GITHUB_CLIENT_ID = re.compile(r"[A-Za-z0-9._-]{1,100}")
_GITHUB_APP_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,99}")
MAX_CLIENTS = 32
_CLIENT_FORBIDDEN = tuple(
    ipaddress.IPv4Network(net) for net in ("127.0.0.0/8", "169.254.0.0/16", "224.0.0.0/4"))
_LOCAL_HOSTS = ("localhost", "127.0.0.1")
# Only used to build request URLs on the socket; the Host header is ignored there.
SOCKET_API_URL = "http://beamos"


class ConfigError(Exception):
    pass


def needs_airplay(tv: TvConfig) -> bool:
    """This TV plays with a saved credential (so far always AirPlay) and has none yet."""
    credential = devices.of(tv).credential
    return credential is not None and not getattr(tv, credential)


@dataclass(frozen=True)
class Config:
    api_url: str
    token: str = field(repr=False)
    origin: str
    password_hash: str = field(repr=False)
    tvs: tuple[TvConfig, ...]
    host: str
    port: int
    api_socket: str | None = None
    api_keys: Mapping[str, str] | None = field(default=None, repr=False)
    state_dir: str | None = None
    github_client_id: str = ""
    github_app_slug: str = ""
    allow_no_tvs: bool = False


def _airplay_credentials(item: dict, where: str) -> str | None:
    """AirPlay credentials: optional, but a non-empty string when present."""
    airplay = item.get("airplay_credentials")
    if "airplay_credentials" in item and (not isinstance(airplay, str) or not airplay.strip()):
        raise ConfigError(f"{where}: airplay_credentials must be a non-empty string")
    return airplay


def _parse_tv(index: int, item: object) -> TvConfig:
    where = f"TV {index}"
    if not isinstance(item, dict):
        raise ConfigError(f"{where}: must be an object")
    device = devices.find(item.get("kind", TvConfig.kind))
    if device is None:
        kinds = devices.KINDS
        raise ConfigError(f"{where}: kind must be {', '.join(kinds[:-1])} or {kinds[-1]}")
    required, optional = device.required, device.optional
    for key in required:
        if key not in item:
            raise ConfigError(f"{where}: missing field {key}")
    if set(item) - set(required) - set(optional):
        allowed = ", ".join(required)
        if optional:
            allowed += f" and optionally {', '.join(optional)}"
        raise ConfigError(f"{where}: fields must be {allowed}")

    tv_id = item["id"]
    if not isinstance(tv_id, str) or not _TV_ID.fullmatch(tv_id):
        raise ConfigError(f"{where}: id must be 1-32 lowercase letters, digits or hyphens")

    name = item["name"]
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40:
        raise ConfigError(f"{where}: name must be 1-40 characters")

    host = item["host"]
    if not isinstance(host, str):
        raise ConfigError(f"{where}: host must be an IPv4 address")
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        raise ConfigError(f"{where}: host must be an IPv4 address") from None

    identifier = item.get("identifier", "")
    if "identifier" in required and (not isinstance(identifier, str) or not identifier.strip()):
        raise ConfigError(f"{where}: identifier must be a non-empty string")

    credentials = item.get("credentials", "")
    if "credentials" in required and (not isinstance(credentials, str) or not credentials.strip()):
        raise ConfigError(f"{where}: credentials must be a non-empty string")

    airplay = _airplay_credentials(item, where)

    port = item.get("companion_port")
    if port is not None and (type(port) is not int or not 1 <= port <= 65535):
        raise ConfigError(f"{where}: companion_port must be an integer from 1 to 65535")

    return TvConfig(
        id=tv_id,
        name=name.strip(),
        host=host,
        identifier=identifier,
        credentials=credentials,
        companion_port=port,
        kind=device.kind,
        airplay_credentials=airplay,
    )


def parse_tvs(text: str, *, allow_none: bool = False) -> tuple[TvConfig, ...]:
    try:
        data = json.loads(text)
    except ValueError:
        raise ConfigError("TVs file is not valid JSON") from None
    if not isinstance(data, list):
        raise ConfigError("TVs file must be a JSON array")
    if len(data) > 8 or not (data or allow_none):
        raise ConfigError("TVs file must list 1 to 8 TVs")

    tvs = tuple(_parse_tv(i, item) for i, item in enumerate(data, start=1))
    seen_ids: set[str] = set()
    seen_hosts: set[str] = set()
    for i, tv in enumerate(tvs, start=1):
        if tv.id in seen_ids:
            raise ConfigError(f"TV {i}: id is already used by an earlier TV")
        seen_ids.add(tv.id)
        if tv.host in seen_hosts:
            raise ConfigError(f"TV {i}: host must be unique")
        seen_hosts.add(tv.host)
    return tvs


def tvs_to_json(tvs: Sequence[TvConfig]) -> str:
    entries = []
    for tv in tvs:
        device = devices.of(tv)
        entry = {key: getattr(tv, key) for key in device.required}
        for key in device.optional:
            if key != "kind" and getattr(tv, key) is not None:
                entry[key] = getattr(tv, key)
        entries.append(entry)
    return json.dumps(entries, indent=2, ensure_ascii=False) + "\n"


def _parse_client(item: object) -> str:
    bad = ConfigError("clients must be IPv4 addresses or CIDR ranges")
    if not isinstance(item, str):
        raise bad
    try:
        if "/" in item:
            network = ipaddress.IPv4Network(item, strict=True)
        else:
            network = ipaddress.IPv4Network(ipaddress.IPv4Address(item))
    except ValueError:
        raise bad from None
    if any(network.overlaps(net) for net in _CLIENT_FORBIDDEN):
        raise bad
    return str(network) if "/" in item else str(network.network_address)


def parse_clients(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_CLIENTS:
        raise ConfigError(f"clients must be a list of at most {MAX_CLIENTS} entries")
    clients = tuple(_parse_client(item) for item in value)
    if len(set(clients)) != len(clients):
        raise ConfigError("clients must not repeat an address or range")
    return clients


MAX_NETWORKS = 4
_PRIVATE_RANGES = tuple(
    ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def _parse_network(item: object) -> str:
    bad = ConfigError("networks must be private IPv4 addresses or /24 ranges")
    if not isinstance(item, str):
        raise bad
    try:
        if "/" in item:
            network = ipaddress.IPv4Network(item, strict=True)
            if network.prefixlen != 24:
                raise bad
        else:
            network = ipaddress.IPv4Network(f"{ipaddress.IPv4Address(item)}/24", strict=False)
    except ValueError:
        raise bad from None
    if not any(network.subnet_of(net) for net in _PRIVATE_RANGES):
        raise bad
    return str(network)


def parse_networks(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_NETWORKS:
        raise ConfigError("networks must be private IPv4 addresses or /24 ranges")
    return tuple(dict.fromkeys(_parse_network(item) for item in value))


def network_of(host: str) -> str | None:
    """The /24 that a private IPv4 address belongs to, or None."""
    if "/" in host:
        return None
    try:
        return _parse_network(host)
    except ConfigError:
        return None


def check_password_hash(value: str, where: str) -> str:
    if not value.startswith("scrypt$") or len(value.split("$")) != 6:
        raise ConfigError(f"{where} must be an scrypt hash from hash-password")
    return value


def _require(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    if not value:
        raise ConfigError(f"{name} is required")
    return value


def _split_url(name: str, value: str, schemes: tuple[str, ...]) -> urllib.parse.SplitResult:
    """Checks the shape shared by both URL variables: scheme, host, no userinfo, no path."""
    try:
        parts = urllib.parse.urlsplit(value)
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise ConfigError(f"{name} must be a valid URL") from None
    if parts.scheme not in schemes:
        raise ConfigError(f"{name} must use {' or '.join(schemes)}")
    if not parts.hostname:
        raise ConfigError(f"{name} must include a host name")
    if parts.username is not None or parts.password is not None:
        raise ConfigError(f"{name} must not include a username or password")
    if parts.path != "":
        raise ConfigError(f"{name} must not have a path or trailing slash")
    if parts.query or parts.fragment or "?" in value or "#" in value:
        raise ConfigError(f"{name} must not have a query or fragment")
    return parts


def _parse_api_url(value: str) -> str:
    _split_url("BEAMOS_API_URL", value, ("http", "https"))
    return value


def _parse_origin(value: str) -> str:
    parts = _split_url("BEAMOS_WEB_ORIGIN", value, ("http", "https"))
    if parts.scheme == "http" and parts.hostname not in _LOCAL_HOSTS:
        raise ConfigError("BEAMOS_WEB_ORIGIN must use https (http is allowed only for localhost)")
    return value


def _parse_port(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 65535:
        raise ConfigError("BEAMOS_WEB_PORT must be a number from 1 to 65535")
    return int(value)


def _parse_api_socket(value: str) -> str:
    if not os.path.isabs(value) or len(value) > 100 or "\0" in value:
        raise ConfigError("BEAMOS_API_SOCKET must be an absolute path of at most 100 characters")
    return value


def _parse_state_dir(value: str | None) -> str | None:
    if value is None:
        return None
    if not os.path.isabs(value) or "\0" in value:
        raise ConfigError("BEAMOS_WEB_STATE_DIR must be an absolute path")
    return value


def _service_address(env: Mapping[str, str]) -> tuple[str | None, str | None]:
    """Returns (api_socket, api_url) with exactly one set."""
    socket_path = env.get("BEAMOS_API_SOCKET") or None
    api_url = env.get("BEAMOS_API_URL") or None
    if socket_path and api_url:
        raise ConfigError("Set only one of BEAMOS_API_SOCKET and BEAMOS_API_URL")
    if socket_path:
        return _parse_api_socket(socket_path), None
    if api_url:
        return None, _parse_api_url(api_url)
    raise ConfigError("Set BEAMOS_API_SOCKET (or BEAMOS_API_URL for development)")


def _github_app(env: Mapping[str, str]) -> tuple[str, str]:
    """The GitHub App's client ID and slug: Beamos's own, or both from the environment; both empty turns sign-in off."""
    client_id, slug = env.get("BEAMOS_GITHUB_CLIENT_ID"), env.get("BEAMOS_GITHUB_APP_SLUG")
    if client_id is None and slug is None:
        return GITHUB_CLIENT_ID, GITHUB_APP_SLUG
    if client_id == slug == "":
        return "", ""
    if not client_id or not slug:  # one app's ID must never be paired with the other app's slug
        raise ConfigError("Set both BEAMOS_GITHUB_CLIENT_ID and BEAMOS_GITHUB_APP_SLUG, or neither. "
                          "Set both to empty to turn GitHub sign-in off")
    for name, value, pattern in (("BEAMOS_GITHUB_CLIENT_ID", client_id, _GITHUB_CLIENT_ID),
                                 ("BEAMOS_GITHUB_APP_SLUG", slug, _GITHUB_APP_SLUG)):
        if not pattern.fullmatch(value):
            raise ConfigError(f"{name} has characters that aren't allowed")
    return client_id, slug


def load_config(env: Mapping[str, str]) -> Config:
    from beamos_web.apikeys import DEFAULT_KEYS_FILE, load_keys  # local: apikeys imports ConfigError

    api_socket, api_url = _service_address(env)
    if api_socket is not None:
        api_url = SOCKET_API_URL
    token = _require(env, "BEAMOS_TOKEN")
    origin = _parse_origin(_require(env, "BEAMOS_WEB_ORIGIN"))
    password_hash = check_password_hash(
        _require(env, "BEAMOS_WEB_PASSWORD_HASH"), "BEAMOS_WEB_PASSWORD_HASH")

    allow_no_tvs = env.get("BEAMOS_ALLOW_NO_TVS") == "1"
    tvs_path = env.get("BEAMOS_TVS_FILE") or DEFAULT_TVS_FILE
    try:
        with open(tvs_path, encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError):
        raise ConfigError("Can't read the TVs file named by BEAMOS_TVS_FILE") from None

    github_client_id, github_app_slug = _github_app(env)
    return Config(
        api_url=api_url,
        token=token,
        origin=origin,
        password_hash=password_hash,
        tvs=parse_tvs(text, allow_none=allow_no_tvs),
        host=env.get("BEAMOS_WEB_HOST") or DEFAULT_HOST,
        port=_parse_port(env.get("BEAMOS_WEB_PORT") or str(DEFAULT_PORT)),
        api_socket=api_socket,
        api_keys=load_keys(env.get("BEAMOS_API_KEYS_FILE") or DEFAULT_KEYS_FILE),
        state_dir=_parse_state_dir(env.get("BEAMOS_WEB_STATE_DIR") or None),
        github_client_id=github_client_id,
        github_app_slug=github_app_slug,
        allow_no_tvs=allow_no_tvs,
    )
