"""Read-only TV diagnostic: connects, reads power and state, sends no commands."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping
from typing import Any

from beamos_web import devices


async def run(tv: Any, wait: float, controller_factory: Any = None, state_dir: str | None = None) -> int:
    print(f"tv: {tv.id} ({tv.name})")
    print(f"kind: {tv.kind}")
    return await devices.of(tv).diagnose(tv, wait, controller_factory, state_dir)


def main(argv: list[str], env: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(prog="beamos_web diagnose")
    parser.add_argument("--tv", required=True)
    parser.add_argument("--wait", type=float, default=10.0)
    args = parser.parse_args(argv)

    from beamos_web.config import ConfigError, load_config
    from beamos_web.state import SavedState

    try:
        config = load_config(env)
        saved = SavedState(config.state_dir, config.password_hash, config.tvs)
    except ConfigError as exc:
        print(exc)
        return 2
    tvs = {tv.id: tv for tv in saved.tvs}
    tv = tvs.get(args.tv)
    if tv is None:
        print(f"Unknown TV {args.tv!r}. Valid ids: {', '.join(tvs) or 'none'}")
        return 2
    return asyncio.run(run(tv, args.wait, state_dir=config.state_dir))
