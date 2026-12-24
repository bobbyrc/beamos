"""How long a cast takes to start: the real cast job and relay, a scripted TV and synthetic pages (bench/relay.cjs).

From web/: python ../bench/start.py [runs per scenario]. Prints median (min-max) seconds since the cast was asked for."""

import asyncio, json, logging, os, re, secrets, statistics, sys, time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "web"))
import aiohttp
from beamos_web.cast import ACTIVE, CastManager
from beamos_web.relay import RelayClient
from beamos_web.tv import TvState
from tests.fakes import FakeTv

RUNS = int(sys.argv[1]) if len(sys.argv) > 1 else 6
CHECK, WAKE, LAUNCH = 1.0, 6.0, 1.0
SEGMENT = 6.0  # relay.cjs SEGMENT_S: runs start at even steps through a segment, since luck there decides the wait
SCENARIOS = {"direct link": ("live/index.m3u8", False), "page, one candidate": ("one", False),
             "page, master playlist": ("master", False), "page, several candidates": ("several", False),
             "page, one candidate, TV asleep": ("one", True)}


class SlowTv(FakeTv):
    async def check(self, tv):
        await asyncio.sleep(CHECK)
        return await super().check(tv)

    async def wake(self, tv):
        await asyncio.sleep(WAKE)
        await super().wake(tv)

    async def launch_if_idle(self, tv, playlist):
        await asyncio.sleep(LAUNCH)
        return await super().launch_if_idle(tv, playlist)


class Times(logging.Handler):
    def emit(self, record):
        text = record.getMessage()
        if "start_times" in text:
            tv, result = re.search(r"tv=(\S+) start_times result=(\S+)", text).groups()
            self.last[tv] = {"result": result, **{k: float(v) for k, v in re.findall(r"(\w+)=([\d.]+)(?= |$)", text)}}

    last: dict = {}


async def scenario(name, path, asleep, slots, http):
    async with slots:
        token = secrets.token_hex(20)
        node = await asyncio.create_subprocess_exec("node", str(Path(__file__).with_name("relay.cjs")),
                                                    stdout=asyncio.subprocess.PIPE, env={**os.environ, "BENCH_TOKEN": token})
        rows = []
        try:
            port = json.loads(await node.stdout.readline())["port"]
            relay = RelayClient(f"http://127.0.0.1:{port}", token, http)
            tv_id = re.sub(r"\W+", "-", name)
            tv = SimpleNamespace(id=tv_id, name=name, kind="appletv", airplay_credentials="x")
            for run in range(RUNS):
                states = [TvState.ASLEEP, TvState.IDLE] if asleep else [TvState.IDLE]
                manager = CastManager(relay, SlowTv(states), (tv,))
                await asyncio.sleep((run * SEGMENT / RUNS - time.time()) % SEGMENT)
                manager.start(tv_id, f"https://site.example/{path}")
                while manager.snapshot()["phase"] in ACTIVE:
                    await asyncio.sleep(0.05)
                row = {f"cast {k}": v for k, v in Times.last[tv_id].items()}
                while (line := json.loads(await node.stdout.readline()))["event"] != "start_timing":
                    pass
                row.update({f"relay {k}": v / 1000 for k, v in line["ms"].items()})
                rows.append(row)
                await manager.close()
                await relay.stop(manager.stream_id)
        finally:
            node.terminate()
            await node.wait()
        return name, rows


async def main():
    logger = logging.getLogger("beamos_web")
    logger.setLevel(logging.INFO)
    logger.addHandler(Times())
    logger.propagate = False
    slots = asyncio.Semaphore(3)  # three browsers at once at most
    async with aiohttp.ClientSession() as http:
        for name, rows in await asyncio.gather(*(scenario(n, *s, slots, http) for n, s in SCENARIOS.items())):
            print(f"\n{name}: {len(rows)} runs, results {sorted({r.pop('cast result') for r in rows})}")
            for key in dict.fromkeys(k for r in rows for k in r):
                at = [r[key] for r in rows if key in r]
                print(f"  {key:20} {statistics.median(at):5.1f}  ({min(at):.1f}-{max(at):.1f})")


asyncio.run(main())
