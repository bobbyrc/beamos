"""Keeps installed plugins on disk: a change lands whole or not at all, even across a crash."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from beamos_web.files import write_private
from beamos_web.plugins import PLUGIN_NAME

log = logging.getLogger("beamos_web")


@dataclass(frozen=True)
class Record:
    repo: str
    commit: str
    installed_at: str
    private: bool


def _is_dir(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _sync(folder: Path) -> None:
    if hasattr(os, "sync"):
        os.sync()
        return
    for path in folder.rglob("*"):  # Windows has no sync for everything
        if path.is_file():
            with open(path, "r+b") as file:
                os.fsync(file.fileno())


def _records(value: Any) -> dict[str, Record]:
    try:
        if not isinstance(value, dict):
            raise ValueError
        records = {}
        for name, item in value.items():
            if not (isinstance(name, str) and PLUGIN_NAME.fullmatch(name) and isinstance(item, dict)):
                raise ValueError
            repo, commit, at, private = (item.get(k) for k in ("repo", "commit", "installedAt", "private"))
            if not (isinstance(repo, str) and isinstance(commit, str) and isinstance(at, str)):
                raise ValueError
            if not isinstance(private, bool):
                raise ValueError
            records[name] = Record(repo, commit, at, private)
        return records
    except ValueError:
        log.warning("plugins.json has damaged plugin records; ignoring them")
        return {}


def _pending(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, dict) and isinstance(value.get("name"), str) and isinstance(value.get("had"), bool):
        if PLUGIN_NAME.fullmatch(value["name"]):
            return {"name": value["name"], "had": value["had"]}
    log.warning("plugins.json has a damaged pending change; ignoring it")
    return None


def _load(path: Path) -> tuple[dict[str, Record], dict[str, Any] | None]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}, None
    try:
        data = json.loads(raw)
    except ValueError:
        log.warning("plugins.json is not valid JSON; treating it as empty")
        return {}, None
    if not isinstance(data, dict):
        log.warning("plugins.json is damaged; treating it as empty")
        return {}, None
    return _records(data.get("plugins")), _pending(data.get("pending"))


class PluginStore:
    """The plugins on disk. The relay reads installed/, so a plugin folder appears or vanishes only by rename."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.installed = root / "installed"
        self._staging = root / ".staging"
        self._previous = root / ".previous"
        root.mkdir(mode=0o700, exist_ok=True)
        for folder in (self.installed, self._staging, self._previous):
            folder.mkdir(mode=0o700, exist_ok=True)
        self.records, self._pending = _load(root / "plugins.json")
        self.recovered = self._pending is not None
        self.rollback()
        for folder in (self._staging, self._previous):
            for child in list(folder.iterdir()):
                self.discard(child)
        kept = {name: r for name, r in self.records.items() if _is_dir(self.installed / name)}
        if kept != self.records:
            self._write(kept, None)
            self.records = kept

    def names(self) -> list[str]:
        return sorted(p.name for p in self.installed.iterdir() if _is_dir(p) and PLUGIN_NAME.fullmatch(p.name))

    def new_staging(self) -> Path:
        return Path(tempfile.mkdtemp(dir=self._staging))

    def discard(self, path: Path) -> None:
        with contextlib.suppress(OSError):
            if path.parent != self._staging and os.path.lexists(path):
                # move out of sight first, so nothing half-deleted is ever visible under installed/
                holder = self.new_staging()
                os.rename(path, holder / path.name)
                path = holder
            if _is_dir(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)

    def begin(self, name: str, staged: Path | None) -> None:
        if self._pending is not None:
            raise ValueError("a plugin change is already pending")
        if not PLUGIN_NAME.fullmatch(name):
            raise ValueError(f"bad plugin name: {name!r}")
        self.discard(self._previous / name)
        if os.path.lexists(self._previous / name):
            raise OSError("can't clear the previous version")  # a stale copy must never be restored by rollback()
        if staged is not None:
            _sync(staged)  # the unpacked files must be on disk before anything points at them
        pending = {"name": name, "had": os.path.lexists(self.installed / name)}
        self._write(self.records, pending)
        self._pending = pending
        if pending["had"]:
            os.rename(self.installed / name, self._previous / name)
        if staged is not None:
            os.rename(staged, self.installed / name)

    def commit(self, record: Record | None) -> None:
        if self._pending is None:
            raise ValueError("no plugin change is pending")
        name = self._pending["name"]
        records = dict(self.records)
        if record is None:
            records.pop(name, None)
        else:
            records[name] = record
        self._write(records, None)  # the record and "nothing pending" land in one write
        self.records = records
        self._pending = None
        self.discard(self._previous / name)

    def rollback(self) -> None:
        if self._pending is None:
            return
        name = self._pending["name"]
        installed = self.installed / name
        previous = self._previous / name
        moved: Path | None = None
        if os.path.lexists(previous) or not self._pending["had"]:
            if os.path.lexists(installed):
                moved = self.new_staging()
                os.rename(installed, moved / name)
        if os.path.lexists(previous):
            os.rename(previous, installed)
        self._write(self.records, None)
        self._pending = None
        if moved is not None:
            self.discard(moved)

    def _write(self, records: dict[str, Record], pending: dict[str, Any] | None) -> None:
        data = {
            "plugins": {
                name: {"repo": r.repo, "commit": r.commit, "installedAt": r.installed_at, "private": r.private}
                for name, r in records.items()
            },
            "pending": pending,
        }
        write_private(self.root / "plugins.json", json.dumps(data, indent=2) + "\n")
