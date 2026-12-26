"""Runs the relay and the web controller as one app on this computer.

    python3 desktop/starter.py STATE_FOLDER

The window that starts this reads one JSON object per line from stdout: {"event": "open", "url": ...} is an address that signs
the window in, once. It writes `open` to stdin to get another one, and closes stdin to stop everything. About updates, which are the
window's work, the page's wishes go out as `update-check`, `update-install`, `update-cancel` and `update-auto`, and `playing` says what an install would end;
`update {...}` on stdin is what the page shows. Logs go to stderr, and
never hold such an address: do not put it in one, nor in the arguments of a program, where every user of the computer can see it.

Environment: BEAMOS_NODE (default `node`)."""

import asyncio
import errno
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "web"))
WINDOWS = sys.platform == "win32"

from aiohttp import ClientSession, web

if WINDOWS:
    sys.path.insert(0, str(ROOT / "desktop"))  # the app runs Python with -I, which leaves it out
    import windows

from beamos_web import auth
from beamos_web.app import CAST, DEVICE, FINDER, STATE, create_app
from beamos_web.cast import ACTIVE
from beamos_web.config import load_config, network_of
from beamos_web.device import LIVE
from beamos_web.devices import RoutingController, controllers
from beamos_web.discovery import Prober

RELAY_PORT = 18763  # the usual one, when nothing else on this computer has it
LOOPBACK = "127.0.0.1"
CAFFEINATE = "/usr/bin/caffeinate"
NODE = os.environ.get("BEAMOS_NODE", "node")
KEPT_ENV = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "SYSTEMROOT", "TEMP", "USERPROFILE", "LOCALAPPDATA") if k in os.environ}  # all that the relay gets of the user's environment
log = logging.getLogger("beamos_desktop")


def lan_address() -> str:
    """This computer's address on the network that holds the default route; loopback when that is not a home network.
    shortcut: with a VPN that takes the default route the TVs cannot reach it; choose an interface when somebody needs that."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))  # sends nothing
        except OSError:
            return LOOPBACK
        host = s.getsockname()[0]
    return host if network_of(host) else LOOPBACK


def lan_blocked() -> bool:
    """macOS refuses the whole local network until its user allows it, and the first try makes it ask.
    One address proves nothing: an allowed program can get the same error for one that nobody uses."""
    host = lan_address()
    if host == LOOPBACK:
        return False
    for other in ipaddress.ip_network(network_of(host)).hosts():
        with socket.socket() as s:
            s.setblocking(False)
            if str(other) != host and s.connect_ex((str(other), 9)) != errno.EHOSTUNREACH:
                return False
    return True


def free_port(host: str) -> int:
    """Another program can still take it before the relay does; the relay then ends and is started again."""
    with socket.socket() as s:  # only bound: listening would make the Windows firewall ask about Python as well
        if not WINDOWS:  # there it would share a port that is in use
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, RELAY_PORT))
        except OSError:
            s.bind((host, 0))
        return s.getsockname()[1]


class Relay:
    """Keeps one relay running, at this computer's current address."""

    def __init__(self, host: str, env: dict[str, str], pipe: "windows.OwnPipe | None" = None) -> None:
        self.host = host
        self._pipe = pipe
        self._env = {**KEPT_ENV, **env}
        self._process: asyncio.subprocess.Process | None = None

    async def run(self) -> None:
        wait = 1
        try:
            while True:
                began = time.monotonic()
                try:
                    port = free_port(self.host)
                    api = {} if self._pipe is None else {"BEAMOS_API_SOCKET": self._pipe.renew()}
                    self._process = await asyncio.create_subprocess_exec(
                        NODE, "-r", str(ROOT / "desktop" / "parent.cjs"), str(ROOT / "service.cjs"),
                        stdin=asyncio.subprocess.PIPE, stdout=sys.stderr, cwd=ROOT,
                        env={**self._env, **api, "BEAMOS_HOST": self.host, "BEAMOS_PORT": str(port), "BEAMOS_BASE_URL": f"http://{self.host}:{port}"})
                    log.warning("relay ended code=%s", await self._process.wait())
                except OSError as exc:
                    log.error("relay did not start: %s", exc.strerror)
                wait = 1 if time.monotonic() - began > 60 else min(wait * 2, 30)
                await asyncio.sleep(wait)
        finally:
            await self.stop()

    async def move(self, host: str) -> None:
        if host != self.host:
            log.info("this computer's address changed")
            self.host = host
            await self.stop()  # run() starts the next one there

    async def stop(self) -> None:
        process = self._process
        if process is None or process.returncode is not None:
            return
        process.stdin.close()  # parent.cjs then ends it the way SIGTERM does
        try:
            await asyncio.wait_for(process.wait(), 12)
        except TimeoutError:
            process.kill()
            await process.wait()


class Browser:
    """Downloads the relay's browser when the version this app needs is not in the folder, and removes an older one. Firefox only once a page needs it."""
    # Earlier apps had Chromium's headless shell. The relay uses it until the complete one is there, so a failed download takes nothing away.

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self.wanted = folder / "wanted-firefox"  # the relay makes this file when a page needs Firefox; it stays, so a later version of the app gets it too
        self.notice: str | None = None  # what the page says until it is there
        self.playing = None  # the function of Updates.playing

    async def run(self, wait: float = 5) -> None:
        # Chromium first: its install removes the Firefox of an older app.
        await self._get(wait, "the browser that opens web pages for a cast", "--no-shell", "chromium")
        await asyncio.gather(self._remove_shell(), self._second(wait))

    async def _second(self, wait: float) -> None:
        while not self.wanted.exists():
            await asyncio.sleep(1)
        await self._get(wait, "a second browser, which some web pages need", "firefox")

    async def _get(self, wait: float, what: str, *names: str) -> None:
        while not await self._install(what, *names):
            log.warning("no %s yet, trying again in %s s", names[-1], wait)
            self.notice = f"Beamos could not download {what.replace('a second', 'the second')}. It will try again by itself."
            await asyncio.sleep(wait)
            wait = min(wait * 2, 300)
        self.notice = None

    async def _remove_shell(self) -> None:
        if old := list(self._folder.glob("chromium_headless_shell-*")):
            while any((await self.playing()).values()):  # a cast that started before may still use it
                await asyncio.sleep(5)
            for folder in old:
                await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)  # what is left goes at the next start

    async def _install(self, what: str, *names: str) -> bool:
        process, percent = None, 0
        try:
            process = await asyncio.create_subprocess_exec(
                NODE, str(ROOT / "node_modules" / "playwright" / "cli.js"), "install", *names,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=sys.stderr,
                env={**KEPT_ENV, "PLAYWRIGHT_BROWSERS_PATH": str(self._folder)})
            async for line in process.stdout:
                if progress := re.search(rb"(\d+)% of", line):
                    percent = max(percent, int(progress[1]))  # a small second download starts again at 0
                    self.notice = f"Beamos is downloading {what}: {percent}%."
            return await process.wait() == 0
        except OSError as exc:
            log.error("the browser download did not start: %s", exc.strerror)
            return False
        finally:
            if process is not None and process.returncode is None:
                process.terminate()
                await process.wait()


def say(event: str, **fields) -> None:
    print(json.dumps({"event": event, **fields}), flush=True)


class Updates:
    """Carries the page's wishes to the window, and what the window answers to the page."""

    def __init__(self) -> None:
        self.view: dict = {}
        self.playing = None  # an async function: {"tv": the name of the TV that plays or None, "device": whether this device plays}

    async def ask(self, what: str) -> None:
        if what == "install":
            say("playing", **await self.playing())  # the window's dialog says what would end
        say(f"update-{what}")

    def set_auto(self, on: bool) -> None:
        say("update-auto", on=on)

    @property
    def notice(self) -> str | None:
        found = self.view.get("phase") == "available" and self.view.get("version")
        return f"Beamos {found} is available. See Updates in Settings." if found else None

    async def run(self) -> None:
        while True:
            if self.view.get("phase") in ("asking", "waiting"):
                say("playing", **await self.playing())
            await asyncio.sleep(1)


async def stay_awake(casting, every: float = 5) -> None:
    """Holds off idle sleep during a cast. caffeinate watches our process id, so a crash cannot leave it on."""
    awake = None
    while True:
        if awake is not None and awake.returncode is not None:
            awake = None
        if casting() and awake is None:
            try:
                awake = await asyncio.create_subprocess_exec(CAFFEINATE, "-i", "-w", str(os.getpid()), stdin=asyncio.subprocess.DEVNULL)
            except OSError as exc:
                log.error("cannot hold off sleep: %s", exc.strerror)
        elif awake is not None and not casting():
            awake.terminate()
            await awake.wait()
        await asyncio.sleep(every)


def suggest_network(app: web.Application, host: str) -> None:
    """The TV search needs a network to look in; start with this computer's own."""
    network = network_of(host)
    if network and not app[FINDER].networks():
        app[STATE].save_networks([network])


async def follow_address(app: web.Application, relay: Relay) -> None:
    while True:
        await asyncio.sleep(5)
        host = lan_address()
        if host not in (relay.host, LOOPBACK):  # no network at the moment: keep the old address
            await relay.move(host)
            suggest_network(app, host)


async def main(state: Path, run: Path) -> None:
    for folder in (state, state / "web", state / "plugins"):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    tvs = run / "tvs.json"  # the first TVs of a server come from a file; an app starts with none
    tvs.write_text("[]")
    pipe = windows.OwnPipe() if WINDOWS else None
    api, token = pipe.path if pipe else str(run / "api.sock"), secrets.token_hex(32)
    listener = socket.create_server((LOOPBACK, 0))
    origin = f"http://{LOOPBACK}:{listener.getsockname()[1]}"
    config = load_config({
        "BEAMOS_API_SOCKET": api, "BEAMOS_TOKEN": token, "BEAMOS_WEB_ORIGIN": origin, "BEAMOS_TVS_FILE": str(tvs),
        "BEAMOS_ALLOW_NO_TVS": "1", "BEAMOS_WEB_STATE_DIR": str(state / "web"),
        "BEAMOS_WEB_PASSWORD_HASH": auth.hash_password(secrets.token_urlsafe(24)),  # nobody can use it: an app has no login
    })
    keys = auth.OneTimeKeys()
    browser, updates = Browser(state / "browser"), Updates()
    controller = RoutingController(**controllers(config.state_dir))
    session = ClientSession(connector=pipe) if pipe else None
    app = create_app(config, controller, relay_session=session, prober=Prober(serial=controller.serial),
                     plugins_dir=ROOT / "web" / "plugins", plugin_store=state / "plugins", app_keys=keys, app_notice=lambda: browser.notice or updates.notice, app_update=updates,
                     lan_blocked=lan_blocked if sys.platform == "darwin" else None)
    relay = Relay(lan_address(), {
        "BEAMOS_TOKEN": token, "BEAMOS_API_SOCKET": api, "BEAMOS_PLUGIN_STORE": str(state / "plugins"),
        "PLAYWRIGHT_BROWSERS_PATH": str(state / "browser"), "BEAMOS_BROWSER_WANTED": str(browser.wanted),
        "BEAMOS_BROWSER_CHANNEL": "chromium", "BEAMOS_BROWSER_FILTER": "1", "BEAMOS_PUBLIC_HTTPS": "1", "BEAMOS_TCP_VIDEO_ONLY": "1"}, pipe)
    stop = asyncio.Event()

    def say_open() -> None:
        say("open", url=f"{origin}/app/open?key={keys.create()}")

    async def listen_to_window() -> None:
        reader = asyncio.StreamReader(limit=1 << 20)  # release notes come in one line
        if WINDOWS:
            windows.feed_stdin(reader)
        else:
            await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        while line := await reader.readline():
            if line.strip() == b"open":
                say_open()
            elif line.startswith(b"update "):
                updates.view = json.loads(line[7:])
        stop.set()

    def casting() -> bool:
        return app[CAST].snapshot()["phase"] in ACTIVE | {"playing", "paused"}

    async def playing() -> dict:
        device = await app[DEVICE].view()
        # A state of None means that the relay did not answer just now, not that nothing plays.
        return {"tv": app[CAST].snapshot()["tv"]["name"] if casting() else None,
                "device": device is not None and device["state"] in LIVE | {None}}

    browser.playing = updates.playing = playing

    if not WINDOWS:  # there the end of stdin is the only way to ask us to stop
        for sig in (signal.SIGINT, signal.SIGTERM):
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    async with asyncio.TaskGroup() as group:  # one job that fails ends them all, so the window sees us end instead of waiting
        jobs = [group.create_task(relay.run()), group.create_task(browser.run())]
        runner = web.AppRunner(app, access_log=None)  # an access log would hold the sign-in address
        try:
            await runner.setup()
            await web.SockSite(runner, listener).start()
            suggest_network(app, relay.host)
            jobs += [group.create_task(job) for job in (listen_to_window(), follow_address(app, relay), updates.run())]
            if sys.platform == "darwin":
                jobs.append(group.create_task(stay_awake(casting)))
            elif WINDOWS:
                jobs.append(group.create_task(windows.stay_awake(casting)))
            say_open()
            await stop.wait()
        finally:
            await runner.cleanup()  # before the relay ends, or a cast that plays would be recorded as failed and not resumed
            if session:
                await session.close()
        for job in jobs:
            job.cancel()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: starter.py STATE_FOLDER")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for name in ("pyatv", "pychromecast", "aiohttp.access"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if WINDOWS:
        windows.end_children_with_us()
    # Not in the state folder: a socket path may have at most 100 bytes.
    with tempfile.TemporaryDirectory(prefix="beamos-") as run:
        asyncio.run(main(Path(sys.argv[1]).resolve(), Path(run)))
