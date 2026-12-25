import asyncio
import io
import json
import os
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, mock

from aiohttp import web
from aiohttp.test_utils import TestServer

from beamos_web import plugin_fetch as pf
from beamos_web.plugin_fetch import GitHub, Link, Manifest, PluginRefused, parse_link, read_manifest, unpack
from tests.fake_github import SHA_A, SHA_B, FakeGitHub, hello_files, make_archive
from tests.fakes import is_private

TOKEN = "ghu_fake_access_1"


def entry(name: str, data: bytes = b"", kind: bytes = tarfile.REGTYPE, mode: int = 0o644, linkname: str = ""):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.mode = mode
    info.linkname = linkname
    if kind != tarfile.REGTYPE:
        return info, None
    info.size = len(data)
    return info, data


def gz_tar(*members: tuple[tarfile.TarInfo, bytes | None]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        for info, data in members:
            tar.addfile(info, None if data is None else io.BytesIO(data))
    return buffer.getvalue()


def top(*members: tuple[tarfile.TarInfo, bytes | None]) -> bytes:
    return gz_tar(entry("top/", kind=tarfile.DIRTYPE, mode=0o775), *members)


class ParseLinkTests(unittest.TestCase):
    def test_good_links(self):
        cases = {
            "https://github.com/octo/hello": Link("octo", "hello"),
            "  https://github.com/octo/hello/  ": Link("octo", "hello"),
            "https://github.com/octo/hello.git": Link("octo", "hello"),
            "https://github.com/octo/hello/tree/main": Link("octo", "hello", "main"),
            "https://github.com/octo/hello/tree/feature/x/": Link("octo", "hello", "feature/x"),
            "https://github.com/a/b.c_d-e": Link("a", "b.c_d-e"),
            "https://github.com/o-1/r.v1.2": Link("o-1", "r.v1.2"),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_link(text), expected)

    def test_bad_links(self):
        bad = [
            "", 5, None, "http://github.com/octo/hello", "https://www.github.com/octo/hello",
            "https://github.com/octo", "https://github.com/octo/hello?tab=1", "https://github.com/octo/hello#x",
            "https://github.com/octo/hello/tree", "https://github.com/octo/hello/tree/",
            "https://github.com/octo/hello/extra", "https://github.com/-octo/hello",
            "https://github.com/" + "o" * 65 + "/hello", "https://github.com/octo/" + "r" * 101,
            "https://github.com/octo/.", "https://github.com/octo/..", "https://github.com/octo/.git",
            "https://github.com/octo/hello/tree/a..b", "https://github.com/octo/hello/tree/a//b",
            "https://github.com/octo/hello/tree/.hidden", "https://github.com/octo/hello/tree/x.lock",
            "https://github.com/octo/hello/tree/-x", "https://github.com/octo/hello/tree/a%2Fb",
            "https://user@github.com/octo/hello", "https://github.com:443/octo/hello",
            "https://github.com/octo/hello/tree/" + "a" * 400,
        ]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(PluginRefused) as caught:
                    parse_link(value)
                self.assertEqual((caught.exception.status, caught.exception.code), (400, "bad_link"))

    def test_link_url(self):
        self.assertEqual(Link("octo", "hello").url, "https://github.com/octo/hello")
        self.assertEqual(Link("octo", "hello", "a/b").url, "https://github.com/octo/hello/tree/a/b")


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def manifest(self, text: str) -> Manifest:
        (self.dir / "beamos-plugin.json").write_text(text, encoding="utf-8")
        return read_manifest(self.dir)

    def refused(self, text: str) -> PluginRefused:
        with self.assertRaises(PluginRefused) as caught:
            self.manifest(text)
        self.assertEqual(caught.exception.code, "bad_manifest")
        return caught.exception

    def test_valid_manifest_and_defaults(self):
        self.assertEqual(self.manifest('{"name": "hello", "title": "Hello", "apiVersion": 1, "x": 1}'),
                         Manifest("hello", "Hello", ""))

    def test_bad_manifests_name_the_field(self):
        base = {"name": "hello", "title": "Hello", "apiVersion": 1}
        cases = {
            "name must be": {**base, "name": "Hello"},
            "name must be": {**base, "name": "1abc"},
            "name must be": {**base, "name": "a" * 33},
            "needs plugin API version 2, this server has 1": {**base, "apiVersion": 2},
            "apiVersion must be": {**base, "apiVersion": True},
            "apiVersion must be": {**base, "apiVersion": "1"},
            "title must be 1 to 40": {**base, "title": ""},
            "title must be 1 to 40": {**base, "title": "   "},
            "title must be 1 to 40": {**base, "title": "x" * 41},
            "description must be": {**base, "description": "x" * 201},
            "title has a control": {**base, "title": "Hi\u202eyo"},
            "description has a control": {**base, "description": "bell\x07"},
            "description has a control": {**base, "description": "\ud800"},
        }
        for needle, meta in cases.items():
            with self.subTest(meta=meta):
                self.assertIn(needle, self.refused(json.dumps(meta)).message)

    def test_json_problems(self):
        self.assertIn("isn't valid JSON", self.refused("{").message)
        self.assertIn("isn't valid JSON", self.refused("[" * 50000).message)
        self.assertIn("must be a JSON object", self.refused("[]").message)

    def test_missing_manifest(self):
        with self.assertRaises(PluginRefused) as caught:
            read_manifest(self.dir)
        self.assertEqual((caught.exception.status, caught.exception.code), (422, "no_manifest"))

    def test_symlink_and_special_file_are_refused(self):
        target = self.dir / "real.json"
        target.write_text('{"name": "hello", "title": "Hello", "apiVersion": 1}', encoding="utf-8")
        os.symlink(target, self.dir / "beamos-plugin.json")
        self.assertIn("plain file", self.refused_dir().message)
        (self.dir / "beamos-plugin.json").unlink()
        os.mkdir(self.dir / "beamos-plugin.json") if os.name == "nt" else os.mkfifo(self.dir / "beamos-plugin.json")
        self.assertIn("plain file", self.refused_dir().message)

    def test_too_big(self):
        self.assertIn("at most 64 KB", self.refused(" " * (64 * 1024 + 1)).message)

    def refused_dir(self) -> PluginRefused:
        with self.assertRaises(PluginRefused) as caught:
            read_manifest(self.dir)
        return caught.exception


class UnpackTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def unpack_bytes(self, data: bytes) -> Manifest:
        archive = self.root / "archive.tgz"
        archive.write_bytes(data)
        shutil.rmtree(self.root / "into", ignore_errors=True)
        return unpack(archive, self.root / "into")

    def refused(self, data: bytes) -> PluginRefused:
        with self.assertRaises(PluginRefused) as caught:
            self.unpack_bytes(data)
        return caught.exception

    def assert_only_into(self):
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["archive.tgz", "into"])

    def test_plugin_is_unpacked_without_top_folder(self):
        manifest = self.unpack_bytes(make_archive(hello_files("two"), top="octo-hello-aaaaaaa"))
        self.assertEqual(manifest.name, "hello")
        into = self.root / "into"
        self.assertTrue((into / "relay.cjs").is_file())
        self.assertTrue((into / "web" / "static" / "hello.js").is_file())
        self.assertTrue(is_private(into / "web" / "plugin.py"))
        self.assertTrue(is_private(into / "web", 0o700))

    def test_modes_ignore_the_archive(self):
        self.unpack_bytes(top(entry("top/web/", kind=tarfile.DIRTYPE, mode=0o777),
                              entry("top/beamos-plugin.json", b'{"name":"hello","title":"H","apiVersion":1}',
                                    mode=0o4777),
                              entry("top/relay.cjs", b"x", mode=0o777)))
        into = self.root / "into"
        self.assertTrue(is_private(into / "relay.cjs"))
        self.assertTrue(is_private(into / "web", 0o700))

    def test_hostile_names(self):
        for name in ["top/../x", "../x", "/etc/x", "top/a/../../x", "top/a\\b", "top/a\x01b", "top//x", "top/./x"]:
            with self.subTest(name=name):
                self.assertEqual(self.refused(top(entry(name, b"x"))).code, "bad_archive")
                self.assert_only_into()

    def test_names_that_mean_something_else_on_windows(self):
        names = ["c:x", "a:stream", "nul", "NUL.txt", "com1.js", "x.", "x ", "a?", "a*", 'a"', "a<b", "a>b", "a|b"]
        for name in names:
            for path in (f"top/{name}", f"top/{name}/x"):
                with self.subTest(path=path), mock.patch.object(pf, "_WINDOWS", True):
                    self.assertEqual(self.refused(top(entry(path, b"x"))).code, "bad_archive")
                    self.assertEqual(list((self.root / "into").iterdir()), [])
        for name in ["null.js", "com.js", ".hidden", "a.b.c", "a b", "é.js"]:
            with self.subTest(name=name):
                self.assertFalse(pf._bad_on_windows(name))

    @unittest.skipIf(os.name == "nt", "Windows refuses these")
    def test_those_names_stay_allowed_elsewhere(self):
        files = [entry(f"top/{name}", b"x") for name in ("a:b", "nul", "x.", "a?")]
        manifest = b'{"name":"hello","title":"H","apiVersion":1}'
        self.unpack_bytes(top(entry("top/beamos-plugin.json", manifest), entry("top/relay.cjs", b"x"), *files))
        self.assertTrue((self.root / "into" / "a:b").is_file())

    def test_bytes_arrive_unchanged(self):
        manifest = b'{"name":"hello","title":"H","apiVersion":1}'
        data = b"one\ntwo\r\n\x1athree"
        self.unpack_bytes(top(entry("top/beamos-plugin.json", manifest), entry("top/relay.cjs", data)))
        self.assertEqual((self.root / "into" / "relay.cjs").read_bytes(), data)

    def test_special_files_are_refused(self):
        cases = [
            entry("top/l", kind=tarfile.SYMTYPE, linkname="/etc/passwd"),
            entry("top/h", kind=tarfile.LNKTYPE, linkname="top/relay.cjs"),
            entry("top/f", kind=tarfile.FIFOTYPE),
            entry("top/c", kind=tarfile.CHRTYPE),
            entry("top/s", kind=b"S"),
        ]
        for member in cases:
            with self.subTest(name=member[0].name, kind=member[0].type):
                self.assertIn("link or special file", self.refused(top(member)).message)

    def test_duplicates_and_second_top_folder(self):
        cases = {
            "twice": top(entry("top/a", b"1"), entry("top/a", b"2")),
            "twice (case)": top(entry("top/A", b"1"), entry("top/a", b"2")),
            "twice (file then folder)": top(entry("top/a", b"1"), entry("top/a/b", b"2")),
            "second top folder": gz_tar(entry("top/a", b"1"), entry("other/b", b"2")),
            "top-level file": gz_tar(entry("top", b"1")),
        }
        for label, data in cases.items():
            with self.subTest(label=label):
                self.assertEqual(self.refused(data).code, "bad_archive")
                self.assert_only_into()

    def test_too_many_files_and_folders(self):
        files = top(*[entry(f"top/f{i:04d}", b"") for i in range(2001)])
        self.assertEqual(self.refused(files).code, "too_large")
        folders = top(*[entry(f"top/d{i:04d}/", kind=tarfile.DIRTYPE) for i in range(2001)])
        self.assertEqual(self.refused(folders).code, "too_large")

    def test_bomb_is_refused(self):
        refusal = self.refused(top(entry("top/big", bytes(51 * 1024 * 1024))))
        self.assertEqual((refusal.status, refusal.code), (422, "too_large"))
        self.assert_only_into()

    def test_many_global_headers_are_refused(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
            for i in range(3000):
                info = tarfile.TarInfo("pax_global_header")
                info.type = tarfile.XGLTYPE
                info.pax_headers = {"comment": f"c{i}"}
                tar.addfile(info)
        refusal = self.refused(buffer.getvalue())
        self.assertEqual((refusal.status, refusal.code), (422, "bad_archive"))
        self.assert_only_into()

    def test_broken_archives(self):
        good = top(entry("top/a", b"x" * 5000))
        for label, data in {"truncated": good[:-40], "not gzip": b"not gzip at all"}.items():
            with self.subTest(label=label):
                refusal = self.refused(data)
                self.assertEqual(refusal.code, "bad_archive")
                self.assertIn("Couldn't read the download", refusal.message)

    def test_not_a_plugin_and_no_manifest(self):
        self.assertEqual(self.refused(top(entry("top/readme", b"x"))).code, "no_manifest")
        manifest = b'{"name":"hello","title":"H","apiVersion":1}'
        self.assertEqual(self.refused(top(entry("top/beamos-plugin.json", manifest))).code, "not_a_plugin")


class GitHubTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeGitHub()
        await self.fake.start()
        self.addAsyncCleanup(self.fake.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.github = GitHub(api=self.fake.api, download=self.fake.download, timeout=5)
        self.fake.commits[("octo/hello", "HEAD")] = SHA_A
        self.fake.archives[SHA_A] = make_archive(hello_files())
        self.fake.users[TOKEN] = "octo"

    async def expect(self, code: str, call) -> None:
        with self.assertRaises(PluginRefused) as caught:
            await call
        self.assertEqual(caught.exception.code, code)

    async def test_commit_head_and_sixty_four_hex(self):
        link = Link("octo", "hello")
        self.assertEqual(await self.github.commit(link, None), SHA_A)
        self.fake.commits[("octo/hello", "HEAD")] = "c" * 64
        self.assertEqual(await self.github.commit(link, None), "c" * 64)

    async def test_ref_with_slash_is_escaped(self):
        self.fake.commits[("octo/hello", "x/status")] = SHA_B
        self.assertEqual(await self.github.commit(Link("octo", "hello", "x/status"), None), SHA_B)
        self.assertIn("/repos/octo/hello/commits/x%2Fstatus", self.fake.seen[-1][1])

    async def test_token_only_goes_to_api_host(self):
        await self.github.commit(Link("octo", "hello"), TOKEN)
        api_headers = self.fake.seen[-1][2]
        self.assertEqual(api_headers["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(api_headers["User-Agent"], "beamos")
        await self.github.commit(Link("octo", "hello"), None)
        self.assertNotIn("Authorization", self.fake.seen[-1][2])
        target = self.root / "archive.tgz"
        await self.github.download(Link("octo", "hello"), SHA_A, TOKEN, target)
        download = [entry for entry in self.fake.seen if entry[0] == "download"]
        self.assertEqual(len(download), 1)
        self.assertNotIn("Authorization", download[0][2])

    async def test_private_repo_needs_its_token(self):
        self.fake.private["octo/hello"] = TOKEN
        await self.expect("repo_not_found", self.github.commit(Link("octo", "hello"), None))
        self.assertEqual(await self.github.commit(Link("octo", "hello"), TOKEN), SHA_A)

    async def test_unknown_token_is_unauthorized(self):
        await self.expect("github_unauthorized", self.github.commit(Link("octo", "hello"), "nope"))

    async def test_status_mapping(self):
        cases = [
            (401, {}, "github_unauthorized"),
            (404, {}, "repo_not_found"),
            (422, {}, "repo_not_found"),
            (409, {}, "empty_repo"),
            (301, {"Location": "https://github.com/octo/new"}, "repo_moved"),
            (307, {"Location": "https://github.com/octo/new"}, "repo_moved"),
            (429, {}, "github_rate_limited"),
            (403, {"Retry-After": "60"}, "github_rate_limited"),
            (403, {"X-RateLimit-Remaining": "0"}, "github_rate_limited"),
            (403, {}, "github_error"),
            (500, {}, "github_error"),
            (200, {}, "github_error"),
        ]
        for status, headers, code in cases:
            with self.subTest(status=status, headers=headers):
                self.fake.fail = (status, headers, "not a commit")
                await self.expect(code, self.github.commit(Link("octo", "hello"), None))
        self.fake.fail = None

    async def test_timeout_and_unreachable(self):
        async def slow(request):
            await asyncio.sleep(1)
            return web.Response(text=SHA_A)

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", slow)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        self.addAsyncCleanup(server.close)
        slow_github = GitHub(api=f"http://127.0.0.1:{server.port}", timeout=0.1)
        await self.expect("github_timeout", slow_github.commit(Link("octo", "hello"), None))
        closed = GitHub(api="http://127.0.0.1:1")
        await self.expect("github_unreachable", closed.commit(Link("octo", "hello"), None))

    async def test_login(self):
        self.assertEqual(await self.github.login(TOKEN), "octo")
        await self.expect("github_unauthorized", self.github.login("nope"))

    async def test_download_is_unpacked_with_0600(self):
        target = self.root / "archive.tgz"
        await self.github.download(Link("octo", "hello"), SHA_A, None, target)
        self.assertTrue(is_private(target))
        self.assertEqual(target.read_bytes(), self.fake.archives[SHA_A])
        with self.assertRaises(OSError):
            await self.github.download(Link("octo", "hello"), SHA_A, None, target)

    async def test_download_redirect_must_stay_on_download_host(self):
        other = GitHub(api=self.fake.api, download="http://127.0.0.1:1", timeout=5)
        await self.expect("github_error", other.download(Link("octo", "hello"), SHA_A, None, self.root / "a"))
        self.assertFalse([entry for entry in self.fake.seen if entry[0] == "download"])
        locations = ["https://codeload.github.com:bad/x", "/relative", "file:///etc/passwd", "",
                     "https://user:pw@127.0.0.1/x"]
        for index, location in enumerate(locations):
            with self.subTest(location=location):
                self.fake.fail = (302, {"Location": location}, "")
                await self.expect("github_error", self.github.download(Link("octo", "hello"), SHA_A, None,
                                                                       self.root / f"c{index}"))
        self.fake.fail = None

    async def test_commit_id_split_across_chunks(self):
        async def split(request):
            response = web.StreamResponse()
            await response.prepare(request)
            await response.write(SHA_B[:20].encode())
            await asyncio.sleep(0.1)
            await response.write(SHA_B[20:].encode())
            await response.write_eof()
            return response

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", split)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        self.addAsyncCleanup(server.close)
        split_github = GitHub(api=f"http://127.0.0.1:{server.port}", timeout=5)
        self.assertEqual(await split_github.commit(Link("octo", "hello"), None), SHA_B)

    async def test_commit_body_over_200_bytes_is_refused(self):
        self.fake.fail = (200, {}, "a" * 300)
        await self.expect("github_error", self.github.commit(Link("octo", "hello"), None))
        self.fake.fail = None

    async def test_download_size_limit(self):
        self.fake.archives[SHA_A] = make_archive({"junk.bin": os.urandom(5000)})
        with mock.patch.object(pf, "MAX_DOWNLOAD", 1000):
            await self.expect("too_large", self.github.download(Link("octo", "hello"), SHA_A, None, self.root / "a"))
            self.fake.chunked = True
            await self.expect("too_large", self.github.download(Link("octo", "hello"), SHA_A, None, self.root / "b"))


if __name__ == "__main__":
    unittest.main()
