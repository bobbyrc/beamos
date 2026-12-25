"""Runs starter.py with a stand-in for the relay. No network, no TV and no browser."""

import asyncio
import contextlib
import errno
import http.cookiejar
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import starter

HERE = Path(__file__).resolve().parent
# Notes each start, then runs until its stdin closes, as the relay does.
FAKE_NODE = f"""#!{sys.executable}
import json, os, sys
if "install" in sys.argv:
    sys.exit()
with open(os.path.join(os.path.dirname(__file__), "starts"), "a") as f:
    f.write(json.dumps({{"pid": os.getpid(), "args": sys.argv[1:], "env": dict(os.environ)}}) + "\\n")
sys.stdin.read()
"""


def until(check, seconds=20):
    end = time.monotonic() + seconds
    while not (result := check()):
        if time.monotonic() > end:
            raise AssertionError("it did not happen in time")
        time.sleep(0.05)
    return result


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def executable(path, text):
    path.write_text(text)
    path.chmod(0o700)


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.node, self.tmp, self.state = self.dir / "node", self.dir / "tmp", self.dir / "state"
        self.tmp.mkdir()

    def starts(self):
        path = self.dir / "starts"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class Starter(Case):
    def start(self):
        self.log = open(self.dir / "log", "w+")
        self.addCleanup(self.log.close)
        process = subprocess.Popen(
            [sys.executable, str(HERE / "starter.py"), str(self.state)], text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log,
            env={"PATH": os.environ["PATH"], "TMPDIR": str(self.tmp), "BEAMOS_NODE": str(self.node), "UNRELATED": "x"})
        self.addCleanup(process.stdin.close)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def link(self, process):
        message = json.loads(process.stdout.readline())
        self.assertEqual(message["event"], "open")
        return message["url"]

    def opener(self):
        return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar(
            http.cookiejar.DefaultCookiePolicy(secure_protocols=("http", "https")))))  # as browsers treat 127.0.0.1

    def signed_in(self, url):
        opener = self.opener()
        try:
            opener.open(url, timeout=10).read()
        except urllib.error.HTTPError as error:
            error.close()
        with opener.open(url.split("/app/")[0] + "/api/session", timeout=10) as reply:
            session = json.load(reply)
        self.assertIs(session["app"], True)
        return session["authenticated"]

    def test_signs_the_window_in_and_leaves_nothing_behind(self):
        executable(self.node, FAKE_NODE)
        process = self.start()
        first = self.link(process)
        relay = until(self.starts)[0]
        arguments = subprocess.run(["ps", "-Aww", "-o", "args="], capture_output=True, text=True, check=True).stdout
        self.assertIn(str(self.state), arguments)
        self.assertNotIn(first.split("key=")[1], arguments)
        self.assertTrue(self.signed_in(first))
        self.assertFalse(self.signed_in(first), "a link works once")
        process.stdin.write("open\n")
        process.stdin.flush()
        second = self.link(process)
        opener = self.opener()
        opener.open(second, timeout=10).read()
        view = {"phase": "available", "version": "1.1.0", "notes": "long " * 20_000}
        process.stdin.write(f"update {json.dumps(view)}\n")
        process.stdin.flush()
        read = lambda path: json.load(opener.open(second.split("/app/")[0] + path, timeout=10))
        until(lambda: read("/api/app/update") == view)
        self.assertIn("1.1.0 is available", read("/api/status")["notice"])

        self.assertEqual(relay["env"]["BEAMOS_BROWSER_FILTER"], "1")
        self.assertEqual(relay["env"]["BEAMOS_TCP_VIDEO_ONLY"], "1")
        self.assertNotIn("UNRELATED", relay["env"])
        self.assertEqual((self.state.stat().st_mode & 0o777), 0o700)

        process.stdin.close()
        self.assertEqual(process.wait(20), 0)
        self.assertFalse(alive(relay["pid"]))
        self.assertEqual(list(self.tmp.iterdir()), [])
        self.log.seek(0)
        log = self.log.read()
        self.assertNotIn("key=", log)
        self.assertNotIn(relay["env"]["BEAMOS_TOKEN"], log)

    def test_a_relay_that_ends_is_started_again(self):
        executable(self.node, FAKE_NODE)
        self.start()
        os.kill(until(self.starts)[0]["pid"], signal.SIGKILL)
        until(lambda: len(self.starts()) == 2)

    def test_a_relay_that_cannot_start_is_tried_again(self):
        process = self.start()
        self.link(process)
        executable(self.node, FAKE_NODE)
        until(self.starts)

    def test_a_failed_start_ends_and_leaves_nothing_behind(self):
        executable(self.node, FAKE_NODE)
        (self.state / "web").mkdir(parents=True)
        (self.state / "web" / "tvs.json").write_text("broken")
        process = self.start()
        self.assertNotEqual(process.wait(20), 0)
        self.assertEqual(process.stdout.read(), "")
        self.assertEqual(list(self.tmp.iterdir()), [])


class Parts(Case):
    def test_the_relay_follows_the_address(self):
        executable(self.node, FAKE_NODE)

        async def scenario():
            relay = starter.Relay("127.0.0.1", {})
            job = asyncio.create_task(relay.run())
            await asyncio.to_thread(until, self.starts)
            await relay.move("localhost")
            await asyncio.to_thread(until, lambda: len(self.starts()) == 2)
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

        with mock.patch.object(starter, "NODE", str(self.node)):
            asyncio.run(scenario())
        for start, host in zip(self.starts(), ("127.0.0.1", "localhost")):
            self.assertEqual(start["env"]["BEAMOS_BASE_URL"], f"http://{host}:{start['env']['BEAMOS_PORT']}")
        self.assertFalse(any(alive(s["pid"]) for s in self.starts()))

    def test_the_relay_gets_another_port_when_its_own_is_taken(self):
        with socket.create_server(("127.0.0.1", 0)) as taken, mock.patch.object(starter, "RELAY_PORT", taken.getsockname()[1]):
            self.assertNotEqual(starter.free_port("127.0.0.1"), starter.RELAY_PORT)

    def test_the_browser_download_shows_its_progress_and_is_tried_again(self):
        executable(self.node, f"""#!{sys.executable}
import os, sys, time
assert sys.argv[2:] == ["install", "--only-shell", "chromium"] and os.environ["PLAYWRIGHT_BROWSERS_PATH"].endswith("/browser")
here = os.path.dirname(__file__)
print("|■■■        |  30% of 102.6 MiB", flush=True)
while not os.path.exists(here + "/go"):
    time.sleep(0.02)
os.unlink(here + "/go")
sys.exit(0 if os.path.exists(here + "/works") else 1)
""")
        browser = starter.Browser(self.dir / "browser")

        async def scenario():
            job = asyncio.create_task(browser.run(wait=0.5))
            await asyncio.to_thread(until, lambda: "30%" in (browser.notice or ""))
            (self.dir / "go").touch()
            await asyncio.to_thread(until, lambda: "try again" in browser.notice)
            await asyncio.to_thread(until, lambda: "30%" in browser.notice)
            (self.dir / "works").touch()
            (self.dir / "go").touch()
            await job

        with mock.patch.object(starter, "NODE", str(self.node)):
            asyncio.run(scenario())
        self.assertIsNone(browser.notice)

    def test_the_window_hears_what_plays_before_it_is_asked_to_install_and_while_it_waits(self):
        updates = starter.Updates()
        updates.playing = mock.AsyncMock(return_value={"tv": "Den", "device": True})
        said = io.StringIO()

        async def scenario():
            await updates.ask("check")
            await updates.ask("install")
            updates.set_auto(False)
            for phase in ("available", "waiting"):
                updates.view = {"phase": phase}
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(updates.run(), 0.1)

        with contextlib.redirect_stdout(said):
            asyncio.run(scenario())
        self.assertEqual([json.loads(line) for line in said.getvalue().splitlines()], [
            {"event": "update-check"}, {"event": "playing", "tv": "Den", "device": True}, {"event": "update-install"}, {"event": "update-auto", "on": False},
            {"event": "playing", "tv": "Den", "device": True}])

    def test_an_update_must_carry_its_version_in_the_signature(self):
        updater = json.loads((HERE / "app" / "tauri.conf.json").read_text())["plugins"]["updater"]
        self.assertIs(updater["requireSignedVersion"], True)
        self.assertNotIn("dangerousInsecureTransportProtocol", updater)

    def test_the_local_network_is_blocked_only_when_every_address_says_so(self):
        def blocked(answer, host="192.168.1.5"):
            tried = []
            with mock.patch.object(starter, "lan_address", return_value=host), mock.patch.object(starter.socket, "socket") as made:
                connect = made.return_value.__enter__.return_value.connect_ex
                connect.side_effect = lambda to: tried.append(to[0]) or answer(to[0])
                return starter.lan_blocked(), tried

        no_route = errno.EHOSTUNREACH
        said, tried = blocked(lambda host: no_route)
        self.assertEqual((said, len(tried)), (True, 253))
        self.assertNotIn("192.168.1.5", tried)  # its own address always answers
        # An allowed program gets the same error for an address that nobody uses.
        self.assertEqual(blocked(lambda host: errno.EINPROGRESS if host == "192.168.1.2" else no_route), (False, ["192.168.1.1", "192.168.1.2"]))
        self.assertEqual(blocked(lambda host: no_route, host=starter.LOOPBACK), (False, []))

    def test_stays_awake_only_during_a_cast(self):
        executable(self.dir / "caffeinate", FAKE_NODE.replace("sys.stdin.read()", "import time; time.sleep(60)"))
        casting = False

        async def scenario():
            nonlocal casting
            job = asyncio.create_task(starter.stay_awake(lambda: casting, every=0.05))
            await asyncio.sleep(0.3)
            self.assertEqual(self.starts(), [])
            casting = True
            await asyncio.to_thread(until, self.starts)
            os.kill(self.starts()[0]["pid"], signal.SIGKILL)  # it is started again when it dies
            await asyncio.to_thread(until, lambda: len(self.starts()) == 2)
            casting = False
            await asyncio.to_thread(until, lambda: not alive(self.starts()[1]["pid"]))
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

        with mock.patch.object(starter, "CAFFEINATE", str(self.dir / "caffeinate")):
            asyncio.run(scenario())
        self.assertEqual(len(self.starts()), 2)

    def test_node_stops_when_its_parent_goes_away(self):
        script = "process.once('SIGTERM', () => { console.log('stopped'); process.exit(0); }); setInterval(() => {}, 1000);"
        done = subprocess.run(["node", "-r", str(HERE / "parent.cjs"), "-e", script], input="", capture_output=True, text=True, timeout=20)
        self.assertEqual((done.returncode, done.stdout), (0, "stopped\n"))


if __name__ == "__main__":
    unittest.main()
