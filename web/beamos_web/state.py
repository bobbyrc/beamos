"""Settings saved by the web UI (password hash and TV list) in the state directory."""

from __future__ import annotations

import contextlib
import json
import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path

from beamos_web.config import (
    ConfigError,
    TvConfig,
    check_password_hash,
    parse_clients,
    parse_networks,
    parse_tvs,
    tvs_to_json,
)
from beamos_web.files import write_private

PASSWORD_FILE = "password-hash"
TVS_FILE = "tvs.json"
CLIENTS_FILE = "clients.json"
CAST_FILE = "cast.json"
NETWORKS_FILE = "networks.json"
GITHUB_FILE = "github.json"
TV_IDS_FILE = "tv-ids.json"
log = logging.getLogger("beamos_web")


def _parse_cast_file(text: str) -> tuple[str, str] | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or set(data) != {"tvId", "streamId"}:
        return None
    tv_id, stream_id = data["tvId"], data["streamId"]
    if not isinstance(tv_id, str) or not tv_id or not isinstance(stream_id, str) or not stream_id:
        return None
    return tv_id, stream_id


def _parse_clients_file(text: str) -> tuple[bool, tuple[str, ...]]:
    try:
        data = json.loads(text)
    except ValueError:
        raise ConfigError("not valid JSON") from None
    if not isinstance(data, dict) or set(data) != {"restrict", "clients"}:
        raise ConfigError("must be an object with restrict and clients")
    if not isinstance(data["restrict"], bool):
        raise ConfigError("restrict must be true or false")
    return data["restrict"], parse_clients(data["clients"])


def _parse_networks_file(text: str) -> tuple[str, ...]:
    data = json.loads(text)
    if not isinstance(data, dict) or set(data) != {"networks"}:
        raise ConfigError("must be an object with networks")
    return parse_networks(data["networks"])


def _parse_github_file(text: str) -> dict:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ConfigError("must be an object")
    return data


def _parse_device_ids(text: str) -> dict[str, tuple[str, str]]:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ConfigError("must be an object")
    ids = {}
    for tv_id, entry in data.items():
        if not isinstance(entry, dict):
            continue
        host, device_id = entry.get("host"), entry.get("id")
        if (isinstance(host, str) and host and isinstance(device_id, str)
                and 0 < len(device_id) <= 80):
            ids[tv_id] = (host, device_id)
    if len(ids) != len(data):
        log.warning("%s has damaged entries, dropping them", TV_IDS_FILE)
    return ids


class StateUnavailable(Exception):
    """No state directory is configured, so nothing can be saved."""


class SavedState:
    def __init__(self, directory: str | None, password_hash: str, tvs: tuple[TvConfig, ...]):
        self._dir = None if directory is None else Path(directory)
        self._password_hash = password_hash
        self._tvs = tuple(tvs)
        self._clients: tuple[bool, tuple[str, ...]] = (False, ())
        self._cast: tuple[str, str] | None = None
        self._networks: tuple[str, ...] = ()
        self._device_ids: dict[str, tuple[str, str]] = {}
        self._github: dict | None = None
        if self._dir is None:
            return
        if not self._dir.is_dir():
            raise ConfigError("BEAMOS_WEB_STATE_DIR is not a directory")

        password_path = self._dir / PASSWORD_FILE
        if not password_path.exists():
            self._seed(password_path, password_hash + "\n")
        self._password_hash = check_password_hash(
            self._read(PASSWORD_FILE).strip(), "password-hash in BEAMOS_WEB_STATE_DIR")

        tvs_path = self._dir / TVS_FILE
        if not tvs_path.exists():
            self._seed(tvs_path, tvs_to_json(self._tvs))
        try:
            self._tvs = parse_tvs(self._read(TVS_FILE))
        except ConfigError as exc:
            raise ConfigError(f"tvs.json in BEAMOS_WEB_STATE_DIR: {exc}") from None

        # Not seeded: a missing file means restrict is off and the list is empty.
        if (self._dir / CLIENTS_FILE).exists():
            text = self._read(CLIENTS_FILE)
            try:
                self._clients = _parse_clients_file(text)
            except ConfigError as exc:
                raise ConfigError(f"clients.json in BEAMOS_WEB_STATE_DIR: {exc}") from None

        self._networks = self._load_optional(NETWORKS_FILE, _parse_networks_file, ())
        self._device_ids = self._load_optional(TV_IDS_FILE, _parse_device_ids, {})
        self._github = self._load_optional(GITHUB_FILE, _parse_github_file, None)

        # A bad or unreadable cast file only loses the resume; it never stops startup.
        cast_path = self._dir / CAST_FILE
        if cast_path.exists():
            try:
                self._cast = _parse_cast_file(cast_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                self._cast = None

    def _load_optional(self, name, parse, empty):
        """A missing, unreadable or damaged file counts as empty and never stops startup."""
        path = self._dir / name
        if not path.exists():
            return empty
        try:
            return parse(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, ConfigError, RecursionError):
            log.warning("%s is unreadable or damaged, ignoring it", name)
            return empty

    def _read(self, name: str) -> str:
        try:
            return (self._dir / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise ConfigError(f"Can't read {name} in BEAMOS_WEB_STATE_DIR") from None

    def _seed(self, path: Path, text: str) -> None:
        try:
            write_private(path, text)
        except OSError:
            raise ConfigError(f"Can't write {path.name} in BEAMOS_WEB_STATE_DIR") from None

    @property
    def can_save(self) -> bool:
        return self._dir is not None

    @property
    def password_hash(self) -> str:
        return self._password_hash

    @property
    def tvs(self) -> tuple[TvConfig, ...]:
        return self._tvs

    @property
    def clients_setting(self) -> tuple[bool, tuple[str, ...]]:
        return self._clients

    @property
    def networks(self) -> tuple[str, ...]:
        return self._networks

    @property
    def github(self) -> dict | None:
        return self._github

    def save_github(self, value: dict | None) -> None:
        """Saves the GitHub sign-in (or forgets it on None)."""
        path = self._require_dir() / GITHUB_FILE
        if value is None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
        else:
            write_private(path, json.dumps(value) + "\n")
        self._github = value

    @property
    def saved_cast(self) -> tuple[str, str] | None:
        """(tv_id, stream_id) of the cast to resume after a restart, if one was saved."""
        return self._cast

    def _require_dir(self) -> Path:
        if self._dir is None:
            raise StateUnavailable()
        return self._dir

    def save_password_hash(self, value: str) -> None:
        directory = self._require_dir()
        check_password_hash(value, "password hash")
        write_private(directory / PASSWORD_FILE, value + "\n")
        self._password_hash = value

    def save_tvs(self, tvs: tuple[TvConfig, ...]) -> None:
        self._store_tvs(tuple(tvs), {})

    def move_tvs(self, hosts: Mapping[str, str]) -> None:
        """Moves TVs to new addresses (tv id -> host) and keeps their device ids."""
        self._store_tvs(tuple(replace(tv, host=hosts[tv.id]) if tv.id in hosts else tv
                              for tv in self._tvs), hosts)

    def _store_tvs(self, tvs: tuple[TvConfig, ...], hosts: Mapping[str, str]) -> None:
        """Writes tvs.json, then keeps only the device ids still counting at each new host."""
        path = self._require_dir() / TVS_FILE
        text = tvs_to_json(tvs)
        parse_tvs(text)  # same rules as startup; raises ConfigError before anything is written
        write_private(path, text)
        new = {tv.id: tv for tv in tvs}
        ids = {}
        for old in self._tvs:
            device_id = self.device_id(old)
            if (device_id is not None and old.id in new
                    and new[old.id].host == hosts.get(old.id, old.host)):
                ids[old.id] = (new[old.id].host, device_id)
        self._tvs = tuple(tvs)
        if ids != self._device_ids:
            self._write_device_ids(ids)

    def save_networks(self, networks: Sequence[str]) -> None:
        directory = self._require_dir()
        normalised = parse_networks(list(networks))  # raises ConfigError before anything is written
        write_private(directory / NETWORKS_FILE, json.dumps({"networks": list(normalised)}) + "\n")
        self._networks = normalised

    def device_id(self, tv: TvConfig) -> str | None:
        """The device id learned for this TV, only while it is still at the saved address."""
        entry = self._device_ids.get(tv.id)
        return entry[1] if entry and entry[0] == tv.host else None

    def set_device_id(self, tv_id: str, host: str, device_id: str) -> None:
        """Remembers a TV's device id. Failures are logged, not raised."""
        if self._dir is None or self._device_ids.get(tv_id) == (host, device_id):
            return
        if not any(tv.id == tv_id and tv.host == host for tv in self._tvs):
            return
        if any(tv.id != tv_id and self.device_id(tv) == device_id for tv in self._tvs):
            return
        self._write_device_ids({**self._device_ids, tv_id: (host, device_id)})

    def _write_device_ids(self, ids: dict[str, tuple[str, str]]) -> None:
        self._device_ids = ids  # kept in memory even if the write fails
        text = json.dumps({tv_id: {"host": host, "id": device_id}
                           for tv_id, (host, device_id) in ids.items()}, indent=2) + "\n"
        try:
            write_private(self._dir / TV_IDS_FILE, text)
        except OSError:
            log.warning("tv ids not saved")

    def save_clients_setting(self, restrict: bool, clients: Sequence[str]) -> None:
        directory = self._require_dir()
        if type(restrict) is not bool:
            raise ConfigError("restrict must be true or false")
        normalised = parse_clients(list(clients))  # raises ConfigError before anything is written
        text = json.dumps({"restrict": restrict, "clients": list(normalised)}) + "\n"
        write_private(directory / CLIENTS_FILE, text)
        self._clients = (restrict, normalised)

    def save_cast(self, cast: tuple[str, str] | None) -> None:
        """Remembers the playing cast (or forgets it on None). Failures are logged, not raised."""
        if self._dir is None or cast == self._cast:
            return
        path = self._dir / CAST_FILE
        try:
            if cast is None:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(path)
            else:
                tv_id, stream_id = cast
                write_private(path, json.dumps({"tvId": tv_id, "streamId": stream_id}) + "\n")
        except OSError:
            log.warning("cast state not saved")
            return
        self._cast = cast
