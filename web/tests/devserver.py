"""Dev harness, not shipped: the browser app on loopback with a synthetic relay and a fake TV.

Run from web/: python -m tests.devserver [--port 18764] [--scenario NAME] [--plugins ../plugins]
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import importlib.util
import json
import logging
import shutil
import sys
import tempfile
from pathlib import Path

import aiohttp
from aiohttp import web

from beamos_web import auth
from beamos_web.app import FINDER, create_app
from beamos_web.config import Config, TvConfig
from beamos_web.discovery import Prober
from beamos_web.plugin_fetch import GitHub
from beamos_web.tv import TvState, TvUnreachable, TvWakeRefused
from tests.fake_devices import FakeHome
from tests.fake_github import FakeGitHub, hello_files, make_archive
from tests.fake_login import FakeLogin
from tests.fakes import TOKEN, FakeTv, SyntheticRelay, unused_origin

PASSWORD = "beamos-dev-password"
TVS = (
    TvConfig("living-room", "Living Room", "192.0.2.10", "id-lr", "cred-lr", airplay_credentials="ap-lr"),
    TvConfig("office", "Alex’s Office", "192.0.2.11", "id-of", "cred-of"),
    TvConfig("bedroom", "Bedroom", "192.0.2.12", "", "", kind="chromecast"),
    TvConfig("den", "Den", "192.0.2.13", "", "", kind="firetv"),
    TvConfig("basement", "Basement", "192.0.2.14", "", "", kind="roku", airplay_credentials="ap-ba"),
)
# The same Roku without AirPlay credentials: it needs pairing again.
ROKU_NO_AIRPLAY = TvConfig("basement", "Basement", "192.0.2.14", "", "", kind="roku")
# The fake TV answers as a Chromecast only at this address, so adding one from the page needs this host.
CAST_NAMES = {"192.0.2.40": "Kitchen Chromecast"}
PLUGIN_SCENARIOS = ("plugins", "plugins_off")
SCENARIOS = (
    "success", "slow", "failed", "stale_failed", "tv_busy", "tv_unknown", "tv_unreachable", "asleep", "relay_offline",
    "elsewhere", "move_fails", "pair_unreachable", "clients_unapplied", "drops",
    "fire_timeout", "fire_refused", "fire_once", "fire_waiting", "fire_needs_pairing", "roku_asleep",
    "roku_needs_pairing", "roku_stop",
    "find", "find_none", "find_first", "find_slow", "find_partial", "find_moved", "find_lost",
    *PLUGIN_SCENARIOS,
)
# The find scenarios: saved TVs on 192.168.1.x (find_first keeps the 192.0.2.x list, so no network is known).
FIND_TVS = (
    TvConfig("living-room", "Living Room", "192.168.1.10", "id-lr", "cred-lr", airplay_credentials="ap-lr"),
    TvConfig("office", "Alex’s Office", "192.168.1.11", "id-of", "cred-of"),
    TvConfig("bedroom", "Bedroom", "192.168.1.12", "", "", kind="chromecast"),
    TvConfig("den", "Den", "192.168.1.13", "", "", kind="firetv"),
    TvConfig("basement", "Basement", "192.168.1.14", "", "", kind="roku", airplay_credentials="ap-ba"),
)
GUEST_ROOM = "Guest Room Chromecast Upstairs by Window"  # 40 characters
# The plugins scenarios: octo/hello (public) changes version when the state dir's `head` file says so.
HELLO_HEADS = {"a": "a" * 40, "b": "b" * 40, "broken-relay": "c" * 40, "broken-web": "d" * 40}
HELLO_FILES = {
    "a": hello_files("one"),
    "b": hello_files("two"),
    "broken-relay": {**hello_files("broken-relay"), "relay.cjs": "// THROW\n"},
    "broken-web": {**hello_files("broken-web"),
                   "web/plugin.py": "API_VERSION = 1\n\n\ndef setup(api):\n    raise RuntimeError(\"hello can't start\")\n"},
}
QUIET_COMMIT = "e" * 40  # a private repository, readable only with the fake access token
ACCESS_TOKEN = "ghu_fake_access_1"
QUIET_FILES = {
    "beamos-plugin.json": json.dumps({"name": "quiet", "title": "Quiet", "description": "Says nothing.",
                                      "apiVersion": 1}),
    "relay.cjs": "module.exports = { apiVersion: 1, create() { return {}; } };\n",
    "web/plugin.py": ("from aiohttp import web\n\nAPI_VERSION = 1\n\n\ndef setup(api):\n"
                      "    async def quiet(request):\n        return web.json_response({\"quiet\": True})\n\n"
                      "    api.add_route(\"GET\", \"/api/quiet\", quiet)\n"),
}
FIND_CAST_NAMES = {"192.168.1.21": GUEST_ROOM, "192.168.1.23": "Hall Chromecast"}
LIVING_ROOM_HOST = "192.168.1.10"
LIVING_ROOM_ID = "aa:bb:cc:00:00:01"  # lower-case, as discovery reads ids
LIVING_ROOM_MOVED_TO = "192.168.1.30"
FIND_SCENARIOS = ("find", "find_none", "find_first", "find_slow", "find_partial", "find_moved", "find_lost")
class RokuAsleepTv(FakeTv):
    """A Roku that is asleep at the first check and refuses to wake, so a cast to it cannot start."""

    async def launch_if_idle(self, tv, playlist):
        if tv.kind == "roku":
            raise TvWakeRefused("The Roku is asleep and refused the wake.")
        return await super().launch_if_idle(tv, playlist)


class RokuStopTv(FakeTv):
    """A Roku that keeps its AirPlay screen after a Stop: its end reports that the TV was left open."""

    async def end(self, tv):
        await super().end(tv)
        return True if tv.kind == "roku" else None


class SilentTv(FakeTv):
    """Does not answer at one saved address: each command there waits `silence` seconds, then fails as unreachable."""

    def __init__(self, host: str, silence: float, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._silent_host = host
        self._silence = silence

    async def _silent(self, tv) -> None:
        if tv.host == self._silent_host:
            await asyncio.sleep(self._silence)
            raise TvUnreachable("unreachable")

    async def check(self, tv):
        await self._silent(tv)
        return await super().check(tv)

    async def wake(self, tv):
        await self._silent(tv)
        return await super().wake(tv)

    async def launch_if_idle(self, tv, playlist):
        await self._silent(tv)
        return await super().launch_if_idle(tv, playlist)

    async def playback(self, tv, playlist):
        await self._silent(tv)
        return await super().playback(tv, playlist)

    async def replay(self, tv, playlist):
        await self._silent(tv)
        return await super().replay(tv, playlist)

    async def home(self, tv):
        await self._silent(tv)
        return await super().home(tv)

    async def end(self, tv):
        await self._silent(tv)
        return await super().end(tv)


async def _find_devices(home: FakeHome, scenario: str) -> None:
    """The devices on 192.168.1.x. Living Room is not among them: find_moved and find_lost keep it off its address."""
    if scenario == "find_none":
        return
    await home.apple("192.168.1.20", name="Kitchen", device_id="AA:BB:CC:00:00:20",
                     delay=1.0 if scenario == "find_slow" else 0.0)
    await home.cast("192.168.1.21", name=GUEST_ROOM, udn="cast-guest",
                    delay=2.5 if scenario in ("find_slow", "find_partial") else 0.0)
    await home.open_port("192.168.1.22")  # a possible Fire TV
    await home.cast("192.168.1.23", name="Hall Chromecast", tls=False)  # a possible Chromecast
    await home.cast("192.168.1.12", name="Bedroom", udn="cast-bedroom")  # the saved Chromecast, found
    await home.cast("192.168.1.24", name="Garage Speaker", display=False, udn="cast-speaker")  # not listed
    await home.apple("192.168.1.25", name="Studio", model="Mac14,2", device_id="AA:BB:CC:00:00:25")  # not listed
    await home.roku("192.168.1.26", name="65in TCL Roku TV", device_id="AA:BB:CC:00:00:26")
    if scenario == "find_lost":
        await home.serve("192.168.1.31", 7000, None)  # accepts and never answers, so the search waits out its read


async def _appear_later(home: FakeHome) -> None:
    await asyncio.sleep(2)
    # Slower than the search's probes would hold up for long, but under their 3 s read timeout.
    await home.apple(LIVING_ROOM_MOVED_TO, name="Living Room", device_id=LIVING_ROOM_ID, delay=2.5)


def _saved_tvs(home: FakeHome | None, scenario: str) -> tuple[TvConfig, ...]:
    tvs = TVS if home is None or scenario == "find_first" else FIND_TVS
    if scenario == "roku_needs_pairing":
        tvs = tuple(ROKU_NO_AIRPLAY if tv.kind == "roku" else tv for tv in tvs)
    return tvs


def dev_hooks(directory: Path | None) -> list:
    """Each plugin's web/tests/dev.py, sorted by plugin name: extra relay methods and scenarios for the harness."""
    if directory is None:
        return []
    hooks = []
    for path in sorted(directory.glob("*/web/tests/dev.py")):
        spec = importlib.util.spec_from_file_location("dev_" + path.parents[2].name.replace("-", "_"), path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        hooks.append(module)
    return hooks


async def _follow_head(github: FakeGitHub, head: Path) -> None:
    while True:
        word = head.read_text(encoding="utf-8").strip() if head.is_file() else ""
        if word in HELLO_HEADS:
            github.commits[("octo/hello", "HEAD")] = HELLO_HEADS[word]
        await asyncio.sleep(0.5)


async def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="tests.devserver")
    parser.add_argument("--port", type=int, default=18764)
    parser.add_argument("--scenario", default="success")
    parser.add_argument("--plugins", type=Path, default=None, help="a plugins directory, for example ../plugins")
    args = parser.parse_args(argv)
    hooks = dev_hooks(args.plugins)
    if args.scenario not in SCENARIOS + tuple(name for hook in hooks for name in hook.SCENARIOS):
        parser.error(f"unknown scenario {args.scenario!r}")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    relay = type("DevRelay", (*(hook.RelayMixin for hook in hooks), SyntheticRelay), {})()
    store_root = Path(tempfile.mkdtemp(prefix="beamos-dev-plugins-")) if args.scenario in PLUGIN_SCENARIOS else None
    if args.scenario == "plugins_off":
        store_root = None  # the store is the thing this scenario leaves out
    relay.plugin_store = store_root
    github = login = None
    if args.scenario == "plugins":
        github = FakeGitHub()
        await github.start()
        github.commits[("octo/hello", "HEAD")] = HELLO_HEADS["a"]
        for word, commit in HELLO_HEADS.items():
            github.archives[commit] = make_archive(HELLO_FILES[word])
        github.private["octo/secret-hello"] = ACCESS_TOKEN
        github.users[ACCESS_TOKEN] = "octo-tester"
        github.commits[("octo/secret-hello", "HEAD")] = QUIET_COMMIT
        github.archives[QUIET_COMMIT] = make_archive(QUIET_FILES)
        login = FakeLogin()
        login.device["interval"] = 1
        login.answers = [{"error": "authorization_pending"}] * 3 + [{"access_token": ACCESS_TOKEN}]
        await login.start()
    tv = FakeTv([TvState.IDLE], cast_names=CAST_NAMES)
    api_url = None
    if args.scenario == "success":
        relay.ready_after = 8
        tv = FakeTv([TvState.IDLE], delay=1.5, pair_pin="1234", cast_names=CAST_NAMES)
    elif args.scenario == "slow":
        relay.ready_after = 100000
    elif args.scenario == "failed":
        relay.fail_with = "no_stream_found"
    elif args.scenario == "stale_failed":
        relay.fail_with = "no_stream_found"
    elif args.scenario == "tv_busy":
        tv = FakeTv([TvState.BUSY], cast_names=CAST_NAMES)
    elif args.scenario == "tv_unknown":
        tv = FakeTv([TvState.UNKNOWN], cast_names=CAST_NAMES)
    elif args.scenario == "tv_unreachable":
        tv = FakeTv([TvState.IDLE], unreachable=True, cast_names=CAST_NAMES)
    elif args.scenario == "asleep":
        tv = FakeTv([TvState.ASLEEP, TvState.IDLE, TvState.IDLE], delay=1.5, cast_names=CAST_NAMES)
    elif args.scenario == "relay_offline":
        api_url = unused_origin()
    elif args.scenario == "elsewhere":
        relay.ready_after = 8
    elif args.scenario == "move_fails":
        relay.ready_after = 3
        tv = FakeTv([TvState.IDLE], busy_tvs={"office"}, cast_names=CAST_NAMES)
    elif args.scenario == "pair_unreachable":
        tv = FakeTv([TvState.IDLE], pair_unreachable=True, cast_names=CAST_NAMES)
    elif args.scenario == "clients_unapplied":
        relay.clients_status = 503  # the relay refuses the allowed-devices list, so applied is false
    elif args.scenario == "fire_timeout":
        tv = FakeTv([TvState.IDLE], cast_names=CAST_NAMES, approval_error="pairing_not_approved")
    elif args.scenario == "fire_refused":
        tv = FakeTv([TvState.IDLE], cast_names=CAST_NAMES, approval_error="pairing_refused")
    elif args.scenario == "fire_once":
        tv = FakeTv([TvState.IDLE], cast_names=CAST_NAMES, approval_error="pairing_not_remembered")
    elif args.scenario == "fire_waiting":
        tv = FakeTv([TvState.IDLE], cast_names=CAST_NAMES, approve_after=None)
    elif args.scenario == "fire_needs_pairing":
        tv = FakeTv([TvState.IDLE], cast_names=CAST_NAMES, needs_pairing_ids={"den"})
    elif args.scenario in FIND_SCENARIOS:
        tv = FakeTv([TvState.IDLE], cast_names=FIND_CAST_NAMES)
        if args.scenario == "find_moved":
            tv = SilentTv(LIVING_ROOM_HOST, 4.0, [TvState.IDLE], cast_names=FIND_CAST_NAMES)
        elif args.scenario == "find_lost":
            tv = SilentTv(LIVING_ROOM_HOST, 6.0, [TvState.IDLE], cast_names=FIND_CAST_NAMES)
    elif args.scenario == "roku_stop":
        tv = RokuStopTv([TvState.IDLE], cast_names=CAST_NAMES)
    elif args.scenario == "roku_asleep":
        tv = RokuAsleepTv([TvState.ASLEEP, TvState.IDLE], cast_names=CAST_NAMES)
    elif args.scenario == "drops":
        # The cast plays, then the TV's session drops; reconnect attempts fail a few times before it plays again.
        tv = FakeTv([TvState.IDLE], cast_names=CAST_NAMES, drop_after=8.0, recover_fails=3)

    for hook in hooks:
        hook.prepare(relay, args.scenario)

    runner = web.AppRunner(relay.app(), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    relay_port = runner.addresses[0][1]
    relay_url = f"http://127.0.0.1:{relay_port}"

    if args.scenario == "elsewhere":
        # A stream started by someone else is already running on the relay.
        async with aiohttp.ClientSession() as session:
            async with session.post(
                relay_url + "/streams",
                json={"url": "https://example.com/elsewhere"},
                headers={"Authorization": f"Bearer {TOKEN}"},
            ) as resp:
                print(f"started a stream elsewhere: relay answered {resp.status}")

    if args.scenario == "stale_failed":
        # The relay still holds a stream that failed; the web app restarts and finds it.
        async with aiohttp.ClientSession() as session:
            async with session.post(
                relay_url + "/streams",
                json={"url": "https://example.com/stale"},
                headers={"Authorization": f"Bearer {TOKEN}"},
            ) as resp:
                print(f"started a stream before restart: relay answered {resp.status}")
            async with session.get(
                relay_url + "/streams/current",
                headers={"Authorization": f"Bearer {TOKEN}"},
            ) as resp:
                print(f"relay stream state before restart: {(await resp.json()).get('state')}")

    origin = f"http://127.0.0.1:{args.port}"
    state_dir = tempfile.mkdtemp(prefix="beamos-dev-state-")
    home = None
    if args.scenario in FIND_SCENARIOS:
        home = FakeHome()
        await home.start()
        await _find_devices(home, args.scenario)
    if args.scenario in ("find_moved", "find_lost"):
        # The Living Room's device id is known from an earlier search, so a cast can look for it.
        Path(state_dir, "tv-ids.json").write_text(
            json.dumps({"living-room": {"host": LIVING_ROOM_HOST, "id": LIVING_ROOM_ID}}), encoding="utf-8")
    moved = asyncio.create_task(_appear_later(home)) if args.scenario == "find_moved" else None
    config = Config(
        api_url=api_url or relay_url,
        token=TOKEN,
        origin=origin,
        password_hash=auth.hash_password(PASSWORD),
        tvs=_saved_tvs(home, args.scenario),
        host="127.0.0.1",
        port=args.port,
        state_dir=state_dir,
    )
    prober = None if home is None else Prober(dial=home.dial, serial=home.serial)
    if github is not None:
        config = dataclasses.replace(config, github_client_id="Iv-test", github_app_slug="beamos-test")
    app = create_app(
        config, tv, ready_timeout=90, poll_interval=1, prober=prober, plugins_dir=args.plugins,
        github=None if github is None else GitHub(api=github.api, download=github.download),
        github_login_web=login.web if login is not None else "https://github.com",
        plugin_store=store_root,
    )
    head = None
    if github is not None:
        Path(state_dir, "head").write_text("a", encoding="utf-8")
        head = asyncio.create_task(_follow_head(github, Path(state_dir, "head")))
    app_runner = web.AppRunner(app, access_log=None)
    try:
        await app_runner.setup()
        if args.scenario == "find_partial":
            app[FINDER]._search_timeout = 1.0  # the Guest Room TV answers after 2.5 s, so the search runs out
        await web.TCPSite(app_runner, "127.0.0.1", args.port).start()
        print(f"scenario: {args.scenario}")
        print(f"open: {origin}/")
        print(f"password: {PASSWORD}")
        print(f"pairing PIN: {tv.pair_pin} (any other PIN is refused)")
        print(f"AirPlay PIN (second step): {tv.airplay_pin}")
        print(f"a Roku's PIN is the AirPlay PIN (one step): {tv.airplay_pin}")
        print(f"state dir: {state_dir}")
        if home is None:
            print("add a Chromecast: 192.0.2.40 answers, any other address does not")
        else:
            print("search networks: 192.168.1.0/24 (find_first: enter it first); add a Chromecast: "
                  "192.168.1.21 or 192.168.1.23 answers")
        print("add a Fire TV: any address answers; approval follows the scenario (Den is saved)")
        if store_root is not None:
            print(f"plugin store: {store_root}")
        if github is not None:
            print(f"plugins: octo/hello HEAD follows {Path(state_dir, 'head')} (a, b, broken-relay, broken-web); "
                  "octo/secret-hello is private: sign-in code ABCD-1234")
        sys.stdout.flush()
        await asyncio.Event().wait()
    finally:
        if moved is not None:
            moved.cancel()
        if head is not None:
            head.cancel()
        if login is not None:
            await login.stop()
        if github is not None:
            await github.stop()
        if store_root is not None:
            shutil.rmtree(store_root, ignore_errors=True)
        await app_runner.cleanup()
        await runner.cleanup()
        if home is not None:
            await home.stop()
        shutil.rmtree(state_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main(sys.argv[1:])))
    except KeyboardInterrupt:
        sys.exit(0)
