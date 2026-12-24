"""A fake GitHub for the plugin download tests: an API host and a download host, both on 127.0.0.1."""

from __future__ import annotations

import io
import json
import tarfile
from urllib.parse import unquote

from aiohttp import web
from aiohttp.test_utils import TestServer

SHA_A = "a" * 40
SHA_B = "b" * 40


def make_archive(files: dict[str, str | bytes], top: str = "octo-hello-aaaaaaa") -> bytes:
    """A .tar.gz shaped like GitHub's: a global pax header, one top folder, then the files."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT,
                      pax_headers={"comment": "fake archive"}) as tar:
        folder = tarfile.TarInfo(top)
        folder.type = tarfile.DIRTYPE
        folder.mode = 0o775
        tar.addfile(folder)
        for name, content in files.items():
            data = content.encode() if isinstance(content, str) else content
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            info.mode = 0o664
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def hello_files(version: str = "one", *, relay: bool = True, web: bool = True, **manifest: object) -> dict[str, str]:
    """A valid plugin named hello; `version` shows up in its relay comment and its web answer."""
    meta = {"name": "hello", "title": "Hello", "description": "Says hello.", "apiVersion": 1, **manifest}
    files = {"beamos-plugin.json": json.dumps(meta)}
    if relay:
        files["relay.cjs"] = (f"// version {version}\n"
                              "module.exports = { apiVersion: 1, create() { return {}; } };\n")
    if web:
        files["web/plugin.py"] = (
            "from aiohttp import web\n\nAPI_VERSION = 1\nVERSION = " + json.dumps(version) + "\n\n\n"
            "def setup(api):\n"
            "    async def hello(request):\n"
            "        return web.json_response({\"version\": VERSION})\n\n"
            "    api.add_route(\"GET\", \"/api/hello\", hello)\n"
            "    api.add_js(\"hello.js\")\n")
        files["web/static/hello.js"] = "window.helloVersion = " + json.dumps(version) + ";\n"
    return files


def _missing() -> web.Response:
    return web.Response(status=404, text='{"message": "Not Found"}', content_type="application/json")


class FakeGitHub:
    """Two servers: the API (`api`) and the download host (`download`). Set the fields, then use the URLs."""

    def __init__(self) -> None:
        self.api = ""
        self.download = ""
        self.commits: dict[tuple[str, str], str] = {}
        self.archives: dict[str, bytes] = {}
        self.private: dict[str, str] = {}
        self.users: dict[str, str] = {}
        self.fail: tuple[int, dict, str] | None = None
        self.chunked = False  # send archives without Content-Length
        self.seen: list[tuple[str, str, dict]] = []
        self._servers: list[TestServer] = []

    async def start(self) -> None:
        api_app = web.Application()
        api_app.router.add_route("*", "/{tail:.*}", self._api_request)
        download_app = web.Application()
        download_app.router.add_route("*", "/{tail:.*}", self._download_request)
        for app, host_name in ((api_app, "api"), (download_app, "download")):
            server = TestServer(app, host="127.0.0.1")
            await server.start_server()
            self._servers.append(server)
            setattr(self, host_name, f"http://127.0.0.1:{server.port}")

    async def stop(self) -> None:
        for server in self._servers:
            await server.close()
        self._servers = []

    def _may_read(self, repo: str, token: str | None) -> bool:
        return repo not in self.private or self.private[repo] == token

    async def _api_request(self, request: web.Request) -> web.StreamResponse:
        self.seen.append(("api", request.raw_path, dict(request.headers)))
        if self.fail is not None:
            status, headers, body = self.fail
            return web.Response(status=status, headers=headers, text=body)
        auth = request.headers.get("Authorization")
        token = auth.removeprefix("Bearer ") if auth else None
        if token is not None and token not in self.users:
            return web.Response(status=401, text='{"message": "Bad credentials"}', content_type="application/json")
        # The raw path keeps %2F, so a ref with a slash is not split into more segments.
        parts = request.raw_path.split("?", 1)[0].split("/")
        if parts[1:2] == ["user"] and len(parts) == 2:
            if token is None:
                return web.Response(status=401, text='{"message": "Requires authentication"}',
                                    content_type="application/json")
            return web.json_response({"login": self.users[token]})
        if len(parts) == 6 and parts[1] == "repos" and parts[4] in ("commits", "tarball"):
            repo = f"{parts[2]}/{parts[3]}"
            value = unquote(parts[5])
            if not self._may_read(repo, token):
                return _missing()
            if parts[4] == "commits":
                commit = self.commits.get((repo, value))
                return web.Response(text=commit) if commit is not None else _missing()
            if value not in self.archives:
                return _missing()
            return web.Response(status=302, headers={"Location": f"{self.download}/{repo}/legacy.tar.gz/{value}?token=x"})
        return _missing()

    async def _download_request(self, request: web.Request) -> web.StreamResponse:
        # The download host never checks authorization; it only records what it was sent.
        self.seen.append(("download", request.raw_path, dict(request.headers)))
        parts = request.raw_path.split("?", 1)[0].split("/")
        if len(parts) != 5 or parts[3] != "legacy.tar.gz" or parts[4] not in self.archives:
            return _missing()
        body = self.archives[parts[4]]
        response = web.StreamResponse()
        if self.chunked:
            response.enable_chunked_encoding()
        else:
            response.content_length = len(body)
        response.content_type = "application/x-gzip"
        await response.prepare(request)
        await response.write(body)
        await response.write_eof()
        return response
