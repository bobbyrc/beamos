"""Checks a GitHub link, downloads a plugin's commit and unpacks it safely (PLUGINS.md)."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import gzip
import json
import os
import re
import stat
import tarfile
import unicodedata
import zlib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import BinaryIO
from urllib.parse import quote

import aiohttp
from yarl import URL

from beamos_web.plugins import API_VERSION, PLUGIN_NAME

MAX_DOWNLOAD = 20 * 1024 * 1024
MAX_UNPACKED = 50 * 1024 * 1024
MAX_FILES = 2000
MAX_FOLDERS = 2000
MAX_MANIFEST = 64 * 1024
CHUNK = 64 * 1024
MANIFEST = "beamos-plugin.json"

LINK_HELP = "Enter a GitHub link such as https://github.com/owner/repository."
NAME_REFUSED = "The plugin contains a file name that isn't allowed."
LINK_REFUSED = "The plugin contains a link or special file, so it wasn't unpacked."
READ_FAILED = "Couldn't read the download from GitHub. Try again."
TWICE = "The plugin contains the same file twice."
TOO_MANY = "The plugin has more than 2000 files or folders."
NO_MANIFEST = "That repository has no beamos-plugin.json, so it isn't a Beamos plugin."
NOT_PLUGIN = "That repository has a plugin description but no plugin code (relay.cjs or web/plugin.py)."

_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", re.ASCII)
_REPO = re.compile(r"[A-Za-z0-9._-]{1,100}", re.ASCII)
_REF = re.compile(r"[A-Za-z0-9._/+-]{1,200}", re.ASCII)
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}", re.ASCII)
_PREFIX = "https://github.com/"
_WINDOWS = os.name == "nt"
# Windows lacks the first two, and without the last it changes line ends.
_NO_LINK = getattr(os, "O_NOFOLLOW", 0)
_NO_WAIT = getattr(os, "O_NONBLOCK", 0)
_BINARY = getattr(os, "O_BINARY", 0)


class PluginRefused(Exception):
    """Every refusal the browser sees; the message is one plain sentence or two."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Link:
    """A checked GitHub link: a repository, and optionally a branch, tag or commit."""

    owner: str
    repo: str
    ref: str | None = None

    @property
    def url(self) -> str:
        base = f"{_PREFIX}{self.owner}/{self.repo}"
        return base if self.ref is None else f"{base}/tree/{self.ref}"


def parse_link(value: object) -> Link:
    refused = PluginRefused(400, "bad_link", LINK_HELP)
    if not isinstance(value, str):
        raise refused
    text = value.strip()
    if len(text) > 400 or not text.startswith(_PREFIX):
        raise refused
    if text.endswith("/"):
        text = text[:-1]
    parts = text[len(_PREFIX):].split("/")
    if len(parts) == 2:
        owner, repo, ref = parts[0], parts[1], None
    elif len(parts) >= 4 and parts[2] == "tree":
        owner, repo, ref = parts[0], parts[1], "/".join(parts[3:])
    else:
        raise refused
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not _OWNER.fullmatch(owner) or not _REPO.fullmatch(repo) or repo in (".", ".."):
        raise refused
    if ref is not None and (not _REF.fullmatch(ref) or ".." in ref or ref.startswith("-") or any(
            not part or part.startswith(".") or part.endswith(".lock") for part in ref.split("/"))):
        raise refused
    return Link(owner, repo, ref)


@dataclass(frozen=True)
class Manifest:
    name: str
    title: str
    description: str


def _bad_manifest(text: str) -> PluginRefused:
    return PluginRefused(422, "bad_manifest", text)


def _hidden(text: str) -> bool:
    return any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") or "\u202a" <= c <= "\u202e"
               or "\u2066" <= c <= "\u2069" for c in text)


def read_manifest(directory: Path) -> Manifest:
    try:
        if _WINDOWS and not stat.S_ISREG(os.lstat(directory / MANIFEST).st_mode):
            raise _bad_manifest("beamos-plugin.json: must be a plain file, not a link.")
        fd = os.open(directory / MANIFEST, os.O_RDONLY | _NO_LINK | _NO_WAIT | _BINARY)
    except FileNotFoundError:
        raise PluginRefused(422, "no_manifest", NO_MANIFEST) from None
    except OSError:
        raise _bad_manifest("beamos-plugin.json: must be a plain file, not a link.") from None
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise _bad_manifest("beamos-plugin.json: must be a plain file.")
        data = file.read(MAX_MANIFEST + 1)
    if len(data) > MAX_MANIFEST:
        raise _bad_manifest("beamos-plugin.json: must be at most 64 KB.")
    try:
        meta = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise _bad_manifest("beamos-plugin.json: isn't valid JSON.") from None
    if not isinstance(meta, dict):
        raise _bad_manifest("beamos-plugin.json: must be a JSON object.")

    name = meta.get("name")
    if not isinstance(name, str) or not PLUGIN_NAME.fullmatch(name):
        raise _bad_manifest("beamos-plugin.json: name must be lowercase letters, digits and hyphens, "
                            "starting with a letter, at most 32 characters.")
    version = meta.get("apiVersion")
    if type(version) is not int:
        raise _bad_manifest(f"beamos-plugin.json: apiVersion must be the whole number {API_VERSION}.")
    if version != API_VERSION:
        raise _bad_manifest(f"This plugin needs plugin API version {version}, this server has {API_VERSION}.")
    title = meta.get("title")
    if not isinstance(title, str) or not title.strip() or len(title) > 40:
        raise _bad_manifest("beamos-plugin.json: title must be 1 to 40 characters.")
    description = meta.get("description", "")
    if not isinstance(description, str) or len(description) > 200:
        raise _bad_manifest("beamos-plugin.json: description must be text of at most 200 characters.")
    for field, text in (("title", title), ("description", description)):
        if _hidden(text):
            raise _bad_manifest(f"beamos-plugin.json: {field} has a control or hidden formatting character.")
    return Manifest(name, title, description)


class _Limited:
    """Passes the decompressed bytes on and refuses once more than the limit has come through."""

    def __init__(self, source: BinaryIO, limit: int):
        self._source = source
        self._left = limit

    def read(self, size: int) -> bytes:
        data = self._source.read(size)
        self._left -= len(data)
        if self._left < 0:
            raise PluginRefused(422, "too_large", "The plugin is larger than 50 MB when unpacked.")
        return data


def _bad_on_windows(part: str) -> bool:
    """A name that Windows would read as another file, a stream of a file, or a device."""
    return part[-1] in ". " or any(c in '<>:"|?*' for c in part) or PureWindowsPath(part).is_reserved()


def _parts(name: str) -> list[str]:
    if name.endswith("/"):
        name = name[:-1]
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise PluginRefused(422, "bad_archive", NAME_REFUSED) from None
    if "\\" in name or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise PluginRefused(422, "bad_archive", NAME_REFUSED)
    parts = name.split("/")
    if any(part in ("", ".", "..") or _WINDOWS and _bad_on_windows(part) for part in parts):
        raise PluginRefused(422, "bad_archive", NAME_REFUSED)
    return parts


class _Tree:
    """Creates the folders and files under `into`; a name that clashes ignoring case is refused."""

    def __init__(self, into: Path):
        self.into = into
        self.entries: dict[str, tuple[str, bool]] = {}  # casefolded path -> (path, is a folder)
        self.files = 0
        self.folders = 0

    def folder(self, parts: list[str]) -> None:
        for depth in range(1, len(parts) + 1):
            path = "/".join(parts[:depth])
            key = path.casefold()
            known = self.entries.get(key)
            if known is not None:
                if known != (path, True):
                    raise PluginRefused(422, "bad_archive", TWICE)
                continue
            self.folders += 1
            if self.folders > MAX_FOLDERS:
                raise PluginRefused(422, "too_large", TOO_MANY)
            os.mkdir(self.into / path, 0o700)
            self.entries[key] = (path, True)

    def file(self, parts: list[str]) -> Path:
        path = "/".join(parts)
        key = path.casefold()
        if key in self.entries:
            raise PluginRefused(422, "bad_archive", TWICE)
        self.files += 1
        if self.files > MAX_FILES:
            raise PluginRefused(422, "too_large", TOO_MANY)
        self.entries[key] = (path, False)
        return self.into / path


def unpack(archive: Path, into: Path) -> Manifest:
    """Unpacks the GitHub archive into `into` (which must not exist), dropping its top folder."""
    os.mkdir(into, 0o700)
    tree = _Tree(into)
    top: str | None = None
    try:
        with gzip.open(archive, "rb") as gz:
            reader = _Limited(gz, MAX_UNPACKED)
            with tarfile.open(fileobj=reader, mode="r|") as tar:
                for member in tar:
                    if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE) or member.sparse is not None:
                        raise PluginRefused(422, "bad_archive", LINK_REFUSED)
                    parts = _parts(member.name)
                    if top is None:
                        top = parts[0]
                    elif parts[0] != top:
                        raise PluginRefused(422, "bad_archive", "The plugin archive has more than one top folder.")
                    rest = parts[1:]
                    if not rest:
                        if member.isdir():
                            continue
                        raise PluginRefused(422, "bad_archive", NAME_REFUSED)
                    if member.isdir():
                        tree.folder(rest)
                        continue
                    tree.folder(rest[:-1])
                    target = tree.file(rest)
                    source = tar.extractfile(member)
                    if source is None:
                        raise PluginRefused(422, "bad_archive", LINK_REFUSED)
                    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NO_LINK | _BINARY, 0o600)
                    with os.fdopen(fd, "wb") as out:
                        while chunk := source.read(CHUNK):
                            out.write(chunk)
            # Read to the end so the gzip checksum and the size limit cover the whole file.
            while reader.read(CHUNK):
                pass
    except (tarfile.TarError, EOFError, gzip.BadGzipFile, zlib.error, ValueError, RecursionError):
        raise PluginRefused(422, "bad_archive", READ_FAILED) from None
    except OSError as error:
        # Windows says "not found" for a path that is too long.
        if error.errno == errno.ENAMETOOLONG or _WINDOWS and error.errno == errno.ENOENT:
            raise PluginRefused(422, "bad_archive", NAME_REFUSED) from None
        raise

    manifest = read_manifest(into)
    if not (into / "relay.cjs").is_file() and not (into / "web" / "plugin.py").is_file():
        raise PluginRefused(422, "not_a_plugin", NOT_PLUGIN)
    return manifest


def _refusal(status: int, headers: Mapping[str, str]) -> PluginRefused:
    if status == 401:
        return PluginRefused(502, "github_unauthorized", "GitHub refused the sign-in.")
    if status in (404, 422):
        return PluginRefused(404, "repo_not_found", "GitHub has no such repository or branch.")
    if status == 409:
        return PluginRefused(422, "empty_repo", "That repository is empty.")
    if status in (301, 302, 307, 308):
        return PluginRefused(422, "repo_moved", "That repository has moved. Use its new link.")
    if status == 429 or (status == 403 and ("Retry-After" in headers or headers.get("X-RateLimit-Remaining") == "0")):
        return PluginRefused(503, "github_rate_limited",
                             "GitHub is limiting requests from this server. Try again in an hour.")
    if status == 403:
        return PluginRefused(502, "github_error", "GitHub refused the request. Try again later.")
    return PluginRefused(502, "github_error", "GitHub gave an unexpected answer. Try again later.")


class _DiskError(Exception):
    """Wraps a failed write to the download so the network mapping leaves it alone."""

    def __init__(self, error: OSError):
        super().__init__(str(error))
        self.error = error


@contextlib.contextmanager
def _network() -> Iterator[None]:
    try:
        yield
    except _DiskError as error:
        raise error.error from None
    except asyncio.TimeoutError:
        raise PluginRefused(504, "github_timeout", "GitHub took too long to answer. Try again.") from None
    except (aiohttp.ClientError, OSError):
        raise PluginRefused(502, "github_unreachable",
                            "Couldn't reach GitHub. Check this server's internet connection.") from None


def _headers(token: str | None, accept: str) -> dict[str, str]:
    headers = {"Accept": accept}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _ref(link: Link) -> str:
    return "HEAD" if link.ref is None else quote(link.ref, safe="")


def _login_of(data: object) -> str:
    login = data.get("login") if isinstance(data, dict) else None
    if not isinstance(login, str) or not _OWNER.fullmatch(login):
        raise PluginRefused(502, "github_error", "GitHub gave an unexpected answer. Try again later.")
    return login


class GitHub:
    """Talks to GitHub with a fresh session per call; the token goes only to the API host."""

    def __init__(self, api: str = "https://api.github.com", download: str = "https://codeload.github.com",
                 timeout: float = 120):
        self._api = api
        self._download = download
        self._timeout = timeout

    def _session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=self._timeout, sock_connect=10, sock_read=30),
            headers={"User-Agent": "beamos"},
        )

    async def commit(self, link: Link, token: str | None) -> str:
        url = f"{self._api}/repos/{link.owner}/{link.repo}/commits/{_ref(link)}"
        async with self._session() as session:
            with _network():
                async with session.get(URL(url, encoded=True), headers=_headers(token, "application/vnd.github.sha"),
                                       allow_redirects=False) as resp:
                    if resp.status != 200:
                        raise _refusal(resp.status, resp.headers)
                    body = bytearray()
                    async for part in resp.content.iter_any():
                        body += part
                        if len(body) > 200:
                            break
                    text = bytes(body[:200]).decode("ascii", "replace").strip()
        if len(body) > 200 or not _COMMIT.fullmatch(text):
            raise PluginRefused(502, "github_error", "GitHub gave an unexpected answer. Try again later.")
        return text

    async def download(self, link: Link, commit: str, token: str | None, to: Path) -> None:
        url = f"{self._api}/repos/{link.owner}/{link.repo}/tarball/{commit}"
        # Opened outside _network so a failure to create the file is not reported as "unreachable".
        with os.fdopen(os.open(to, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY, 0o600), "wb") as out:
            async with self._session() as session:
                with _network():
                    async with session.get(URL(url, encoded=True),
                                           headers=_headers(token, "application/vnd.github+json"),
                                           allow_redirects=False) as resp:
                        if resp.status != 302:
                            raise _refusal(resp.status, resp.headers)
                        try:
                            target = URL(resp.headers.get("Location", ""))
                            allowed = (target.is_absolute() and target.origin() == URL(self._download).origin()
                                       and target.user is None and target.password is None)
                        except ValueError:
                            allowed = False
                        if not allowed:
                            raise PluginRefused(502, "github_error",
                                                "GitHub gave an unexpected answer. Try again later.")
                    async with session.get(target, allow_redirects=False) as file:
                        if file.status != 200:
                            raise _refusal(file.status, file.headers)
                        if file.content_length is not None and file.content_length > MAX_DOWNLOAD:
                            raise PluginRefused(422, "too_large", "The plugin is larger than 20 MB.")
                        received = 0
                        async for chunk in file.content.iter_chunked(CHUNK):
                            received += len(chunk)
                            if received > MAX_DOWNLOAD:
                                raise PluginRefused(422, "too_large", "The plugin is larger than 20 MB.")
                            try:
                                out.write(chunk)
                            except OSError as error:
                                raise _DiskError(error) from None

    async def login(self, token: str) -> str:
        async with self._session() as session:
            with _network():
                async with session.get(URL(f"{self._api}/user", encoded=True),
                                       headers=_headers(token, "application/vnd.github+json"),
                                       allow_redirects=False) as resp:
                    if resp.status != 200:
                        raise _refusal(resp.status, resp.headers)
                    try:
                        data = await resp.json(content_type=None)
                    except ValueError:
                        data = None
        return _login_of(data)
