"""Installs, updates and removes plugins from GitHub links, and keeps the running set in step with the disk.

Every change goes to the disk first, then to the relay and this program. If any step fails, the old state is put back.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import secrets
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from beamos_web.github_login import GitHubLogin
from beamos_web.plugin_fetch import GitHub, Link, Manifest, PluginRefused, parse_link, read_manifest, unpack
from beamos_web.plugin_store import PluginStore, Record
from beamos_web.plugins import LivePlugins, PluginApi, PluginError, load_plugin
from beamos_web.relay import RelayClient, RelayError

CHECK_TTL = 600.0
RELAY_DOWN = "The streaming service didn't answer, so this plugin's stream part couldn't be checked."
CASTING = "Something is playing. Stop it first, then try again."
STORE_UNAVAILABLE = "Couldn't save the plugin on this server. Check its free space."
RESTART = " Restart Beamos to finish putting the old state back."
_QUOTED_PATH = re.compile(r"""(['"])/(?!api/)[^'"]*\1""")  # a quoted path is masked whole, spaces and all
_FILE_URL = re.compile(r"file://\S*")
_ABSOLUTE_PATH = re.compile(r"(?<![\w/])/(?!api/)[\w.@+-]+(?:/[\w.@+-]+)*/?")  # http(s) URLs stay readable
RELOAD_RETRY = 30.0

log = logging.getLogger("beamos_web")


@dataclass
class _Check:
    id: str
    name: str
    manifest: Manifest
    link: Link
    commit: str
    private: bool
    folder: Path  # the staging folder; the unpacked plugin is folder/"plugin"
    timer: asyncio.TimerHandle | None = None


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


class PluginAdmin:
    def __init__(self, *, store: PluginStore | None, live: LivePlugins, builtin_dir: Path | None, helpers: dict,
                 relay: Callable[[], RelayClient], github: GitHub, login: GitHubLogin, secrets: tuple[str, ...],
                 check_ttl: float = CHECK_TTL, reload_retry: float = RELOAD_RETRY):
        self._store = store
        self._live = live
        self._builtin_dir = builtin_dir
        self._helpers = helpers
        self._relay = relay
        self._github = github
        self._login = login
        self._secrets = secrets
        self._check_ttl = check_ttl
        self._reload_retry = reload_retry
        self._lock = asyncio.Lock()
        self._errors: dict[str, str] = {}
        self._pending: _Check | None = None
        self._task: asyncio.Task | None = None
        for name in store.names() if store is not None else []:
            self._load_installed(name)

    def _load_installed(self, name: str) -> None:
        if any(api.name == name for api in self._live.builtin):
            self._errors[name] = "This server has a built-in plugin with the same name, so this one isn't loaded."
            log.warning("plugin not loaded name=%s", name)
            return
        try:
            api = load_plugin(self._store.installed, name, self._helpers)
            if api is not None:
                self._live.show({**self._live.installed, name: api})
        except PluginError as exc:
            self._errors[name] = self._public(name, str(exc))
            log.warning("plugin not loaded name=%s", name)
            self._live.show(self._live.installed)  # sys.modules may hold the failed module

    def _public(self, name: str, text: str) -> str:
        # Error text reaches the browser: keep it one line, without server paths or secrets.
        text = " ".join(text.split())
        if self._store is not None:
            folder = self._store.installed / name
            for prefix in (str(folder) + "/", str(folder.resolve()) + "/"):
                text = text.replace(prefix, "")
        for pattern in (_QUOTED_PATH, _FILE_URL, _ABSOLUTE_PATH):
            text = pattern.sub("a file on the server", text)
        for secret in self._secrets:
            if secret:
                text = text.replace(secret, "[hidden]")
        return text[:300]

    async def start(self) -> None:
        if self._store is not None and self._store.recovered:
            self._ensure_reload()  # a restarted relay may still run the version that was undone

    def _ensure_reload(self) -> None:
        # At most one reload task; a finished one may be replaced. Waiting holds no lock.
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._reload_until_done())

    async def _reload_until_done(self) -> None:
        while True:
            try:
                await self._relay().reload_plugins()
                return
            except RelayError:
                await asyncio.sleep(self._reload_retry)

    async def close(self) -> None:
        if self._pending is not None:
            self._drop_pending()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def view(self) -> dict[str, Any]:
        try:
            relay_entries: list[dict] | None = await self._relay().plugins()
        except RelayError:
            relay_entries = None

        def relay_entry(name: str, source: str) -> dict | None:
            for entry in relay_entries or []:
                if entry["name"] == name and entry["source"] == source:
                    return entry
            return None

        plugins: list[dict[str, Any]] = []
        builtin_names = {api.name for api in self._live.builtin}
        builtin_names |= {entry["name"] for entry in relay_entries or [] if entry["source"] == "built-in"}
        for name in sorted(builtin_names):
            entry = relay_entry(name, "built-in")
            title, description = self._builtin_manifest(name)
            plugins.append({
                "name": name, "title": title, "description": description, "source": "built-in",
                "repo": None, "commit": None, "installedAt": None, "private": False,
                "loaded": entry["loaded"] if entry else True, "error": entry["error"] if entry else None,
            })
        for name in self._store.names() if self._store is not None else []:
            record = self._store.records.get(name)
            errors = [self._errors[name]] if name in self._errors else []
            if (self._store.installed / name / "relay.cjs").is_file():
                entry = relay_entry(name, "installed")
                if relay_entries is None:
                    errors.append(RELAY_DOWN)
                elif entry is None:
                    errors.append("The streaming service hasn't loaded this plugin. Restart it.")
                elif not entry["loaded"]:
                    errors.append(self._public(name, entry["error"] or "The stream part didn't load."))
            title, description = self._installed_manifest(name)
            plugins.append({
                "name": name, "title": title, "description": description, "source": "installed",
                "repo": record.repo if record else None, "commit": record.commit if record else None,
                "installedAt": record.installed_at if record else None,
                "private": record.private if record else False,
                "loaded": not errors, "error": " ".join(errors) or None,
            })
        plugins.sort(key=lambda p: (p["name"], p["source"] != "built-in"))
        return {"canInstall": self._store is not None, "plugins": plugins, "github": self._login.summary()}

    def _builtin_manifest(self, name: str) -> tuple[str, str]:
        if self._builtin_dir is None:
            return name, ""
        try:
            manifest = read_manifest(self._builtin_dir / name)
        except (PluginRefused, OSError):
            return name, ""
        return manifest.title, manifest.description

    def _installed_manifest(self, name: str) -> tuple[str, str]:
        try:
            manifest = read_manifest(self._store.installed / name)
        except (PluginRefused, OSError):
            return name, ""
        return manifest.title, manifest.description

    @contextlib.asynccontextmanager
    async def _exclusive(self) -> AsyncIterator[None]:
        # Checked and taken without an await in between, so a second request is refused at once, not queued.
        if self._store is None:
            raise PluginRefused(503, "plugins_unavailable", "Installing plugins isn't set up on this server.")
        if self._lock.locked():
            raise PluginRefused(409, "plugins_busy", "Another plugin change is running. Wait for it to finish.")
        async with self._lock:
            yield

    async def check(self, repo: Any) -> dict[str, Any]:
        link = parse_link(repo)
        async with self._exclusive():
            commit, token, private = await self._commit(link)
            return await self._fetch(link, commit, token, private, expect=None)

    async def check_update(self, name: str) -> dict[str, Any]:
        async with self._exclusive():
            if name not in self._store.names():
                raise PluginRefused(404, "unknown_plugin", "That plugin isn't installed.")
            record = self._store.records.get(name)
            if record is None:
                raise PluginRefused(409, "no_link", "Beamos doesn't know where this plugin came from. "
                                                    "Add it again with its link.")
            link = parse_link(record.repo)
            commit, token, private = await self._commit(link)
            if commit == record.commit:
                return {"upToDate": True}
            return await self._fetch(link, commit, token, private, expect=name)

    async def _commit(self, link: Link) -> tuple[str, str | None, bool]:
        """The commit, the token needed to read it (None when none was used), and whether it is private."""
        try:
            return await self._github.commit(link, None), None, False
        except PluginRefused as failure:
            if failure.code not in ("repo_not_found", "github_rate_limited"):
                raise
            anonymous = failure
        if not self._login.signed_in:
            if anonymous.code == "github_rate_limited":
                raise anonymous
            if self._login.available:
                message = ("GitHub has no public repository or branch at that address. "
                           "If it is private, sign in to GitHub first.")
            else:
                message = ("GitHub has no public repository or branch at that address. It may be private, "
                           "and signing in to GitHub isn't set up on this server.")
            raise PluginRefused(404, "repo_not_found", message)
        # Signed in: the token has its own rate limit, so a rate-limited anonymous lookup is retried with it too.
        try:
            commit, token = await self._login.using(lambda t: self._github.commit(link, t))
        except PluginRefused as failure:
            if failure.code != "repo_not_found":
                raise
            raise PluginRefused(404, "repo_not_found", "Beamos can't see that repository or branch. "
                                                       "If it is private, choose it for Beamos on GitHub.")
        return commit, token, anonymous.code == "repo_not_found"

    async def _fetch(self, link: Link, commit: str, token: str | None, private: bool,
                     expect: str | None) -> dict[str, Any]:
        self._drop_pending()
        try:
            folder = self._store.new_staging()
        except OSError:
            raise PluginRefused(503, "store_unavailable", STORE_UNAVAILABLE) from None
        try:
            archive = folder / "archive.tar.gz"
            await self._github.download(link, commit, token, archive)
            manifest = await asyncio.to_thread(unpack, archive, folder / "plugin")
            archive.unlink()
            if expect is not None and manifest.name != expect:
                raise PluginRefused(409, "name_changed", f"The new version calls itself {manifest.name}, "
                                                         f"so it can't replace {expect}.")
            if manifest.name == "github":
                raise PluginRefused(409, "name_taken", "The name github is reserved. The plugin needs another name.")
            if manifest.name in await self._builtin_names():
                raise PluginRefused(409, "name_taken", f"This server already has a built-in plugin called "
                                                       f"{manifest.name}.")
        except BaseException as failure:
            self._store.discard(folder)
            if isinstance(failure, OSError):
                raise PluginRefused(503, "store_unavailable", STORE_UNAVAILABLE) from None
            raise

        check = _Check(id=secrets.token_urlsafe(16), name=manifest.name, manifest=manifest, link=link,
                       commit=commit, private=private, folder=folder)
        self._pending = check
        check.timer = asyncio.get_running_loop().call_later(self._check_ttl, self._expire, check.id)
        record = self._store.records.get(manifest.name)
        replaces = {"commit": record.commit if record else None} if manifest.name in self._store.names() else None
        return {
            "checkId": check.id, "name": manifest.name, "title": manifest.title,
            "description": manifest.description, "repo": link.url, "commit": commit, "replaces": replaces,
        }

    async def _builtin_names(self) -> set[str]:
        names = {api.name for api in self._live.builtin}
        try:
            names |= {entry["name"] for entry in await self._relay().plugins() if entry["source"] == "built-in"}
        except RelayError:
            pass
        return names

    def _drop_pending(self) -> None:
        check = self._pending
        if check is None:
            return
        self._pending = None
        if check.timer is not None:
            check.timer.cancel()
        self._store.discard(check.folder)

    def _expire(self, check_id: str) -> None:
        if self._pending is not None and self._pending.id == check_id:
            self._drop_pending()

    async def install(self, check_id: Any) -> dict[str, Any]:
        async with self._exclusive():
            check = self._pending
            if not isinstance(check_id, str) or check is None or check.id != check_id:
                raise PluginRefused(410, "check_expired", "That check has expired. Check the link again.")
            self._pending = None
            if check.timer is not None:
                check.timer.cancel()
            try:
                record = Record(repo=check.link.url, commit=check.commit, installed_at=_now(), private=check.private)
                await self._change(check.name, check.manifest.title, check.folder / "plugin", record)
            finally:
                self._store.discard(check.folder)
            log.info("plugin installed name=%s commit=%s", check.name, check.commit)
        return await self.view()

    async def remove(self, name: str) -> dict[str, Any]:
        async with self._exclusive():
            if name not in self._store.names():
                raise PluginRefused(404, "unknown_plugin", "That plugin isn't installed.")
            await self._change(name, name, None, None)
            log.info("plugin removed name=%s", name)
        return await self.view()

    async def _change(self, name: str, title: str, staged: Path | None, record: Record | None) -> None:
        before, errors = dict(self._live.installed), dict(self._errors)
        rest = {n: api for n, api in before.items() if n != name}
        updating = name in self._store.names()
        try:
            await asyncio.to_thread(self._store.begin, name, staged)
            entries = await self._relay().reload_plugins()
            if staged is not None:
                self._check_relay_half(name, entries)
                api = load_plugin(self._store.installed, name, self._helpers)
                if api is not None:
                    rest[name] = api  # last, so a clash names the new plugin
            self._live.show(rest)
            self._errors.pop(name, None)
            await asyncio.to_thread(self._store.commit, record)
        except Exception as failure:
            raise await self._undo(name, title, before, errors, failure, staged is not None, updating) from None

    def _check_relay_half(self, name: str, entries: list[dict]) -> None:
        if not (self._store.installed / name / "relay.cjs").is_file():
            return
        entry = next((e for e in entries if e["name"] == name and e["source"] == "installed"), None)
        if entry is None:
            raise PluginError("The streaming service hasn't loaded this plugin. Restart it.")
        if not entry["loaded"]:
            raise PluginError(entry["error"] or "The stream part didn't load.")

    async def _undo(self, name: str, title: str, before: dict[str, PluginApi], errors: dict[str, str],
                    failure: Exception, installing: bool, updating: bool) -> PluginRefused:
        self._live.show(before)
        self._errors.clear()
        self._errors.update(errors)
        rolled_back = True
        try:
            await asyncio.to_thread(self._store.rollback)
        except OSError:
            rolled_back = False
        relay_busy = isinstance(failure, RelayError) and failure.code == "relay_busy"
        reload_failed = False
        if not relay_busy:  # a busy relay changed nothing, so there is nothing to reload
            try:
                await self._relay().reload_plugins()
            except RelayError:
                reload_failed = True
        suffix = ""
        if not rolled_back:
            suffix = RESTART  # the disk may hold the new version, so nothing is retried
        elif reload_failed:
            self._ensure_reload()
            if isinstance(failure, RelayError):
                suffix = " If this keeps happening, restart the streaming service."
            else:
                suffix = (" The streaming service may still run the rejected version. "
                          "Beamos keeps trying to put the old one back.")

        if relay_busy:
            refused = PluginRefused(409, "casting", CASTING)
        elif isinstance(failure, RelayError):
            refused = PluginRefused(502, failure.code,
                                    "The streaming service didn't answer, so nothing was changed.")
        elif isinstance(failure, OSError):
            refused = PluginRefused(503, "store_unavailable", STORE_UNAVAILABLE)
        elif isinstance(failure, PluginError):
            reason = self._public(name, str(failure))
            if not installing:
                message = "Something went wrong, so nothing was changed."
                refused = PluginRefused(500, "internal", message)
            elif updating:
                message = f"The new version of {title} didn't start, so the old one is back. {reason}"
                refused = PluginRefused(422, "plugin_failed", message)
            else:
                message = f"{title} didn't start, so it wasn't installed. {reason}"
                refused = PluginRefused(422, "plugin_failed", message)
        else:
            log.warning("plugin change crashed name=%s error=%s", name, type(failure).__name__)
            refused = PluginRefused(500, "internal", "Something went wrong, so nothing was changed.")
        log.info("plugin change failed name=%s code=%s", name, refused.code)
        if suffix:
            refused = PluginRefused(refused.status, refused.code, refused.message + suffix)
        return refused
