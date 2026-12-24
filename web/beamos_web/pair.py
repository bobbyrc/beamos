"""Pair one Apple TV (Companion, then AirPlay) and save its credentials straight into the TVs file.

The PIN is read without echo and the credentials are never printed or logged. The file is
replaced atomically (private temp file, then rename), so on any failure the old file is
left exactly as it was.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from beamos_web.config import ConfigError, parse_tvs, tvs_to_json
from beamos_web.devices.pairing import begin
from beamos_web.tv import PairError


COMPANION_PROMPT = "Companion PIN shown on the TV: "
AIRPLAY_PROMPT = "AirPlay PIN shown on the TV: "


def _load(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError:
        raise PairError("Can't read the TVs file.") from None
    try:
        return json.loads(tvs_to_json(parse_tvs(text)))  # the on-disk shape, as the server writes it
    except ConfigError as exc:
        raise PairError(f"The TVs file is invalid, so it was left unchanged: {exc}") from None


def _merge(tvs: list[dict[str, Any]], entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Replace the entry with the same id (re-pairing) or append it; keep every other TV.

    Re-pairing at the same host keeps a configured companion_port; a new host drops it.
    """
    merged = []
    for tv in tvs:
        if tv["id"] != entry["id"]:
            merged.append(tv)
        elif "companion_port" in tv and tv["host"] == entry["host"]:
            merged.append({**entry, "companion_port": tv["companion_port"]})
        else:
            merged.append(entry)
    if not any(tv["id"] == entry["id"] for tv in tvs):
        merged.append(entry)
    try:
        parse_tvs(json.dumps(merged))  # same rules the server applies at startup
    except ConfigError as exc:
        raise PairError(f"The new entry was not saved: {exc}") from None
    return merged


def _save(path: Path, tvs: list[dict[str, Any]], entry: dict[str, Any]) -> None:
    try:
        _write_private(path, _merge(tvs, entry))
    except OSError:
        raise PairError("Couldn't write the TVs file, so it was left unchanged. Pair again.") from None


def _write_private(path: Path, tvs: list[dict[str, Any]]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(tvs, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


async def _pair(host: str, protocol: str, read_pin, prompt: str) -> tuple[str, str]:
    """Return (identifier, credentials) for the Apple TV at host over protocol."""
    pairing = await begin(host, protocol)
    try:
        return pairing.identifier, await pairing.finish(read_pin(prompt))
    finally:
        await pairing.close()


def main(argv: list[str], read_pin=lambda prompt: getpass.getpass(prompt)) -> int:
    parser = argparse.ArgumentParser(prog="python -m beamos_web pair")
    parser.add_argument("--id", required=True, help="TV id, e.g. living-room")
    parser.add_argument("--name", required=True, help="TV name shown on the page")
    parser.add_argument("--host", required=True, help="TV IPv4 address")
    parser.add_argument("--file", required=True, type=Path, help="TVs file to create or update")
    args = parser.parse_args(argv)
    logging.getLogger("pyatv").setLevel(logging.CRITICAL + 1)  # its debug output can include pairing data
    entry = {"id": args.id, "name": args.name, "host": args.host, "identifier": "-", "credentials": "-"}
    try:
        tvs = _load(args.file)
        _merge(tvs, entry)  # reject a bad id, name or duplicate host before touching the TV
        existing = next((tv for tv in tvs if tv["id"] == args.id), None)
        # A TV paired for control before AirPlay existed only needs the AirPlay PIN.
        airplay_only = (
            existing is not None and existing["host"] == args.host and existing.get("airplay_credentials") is None
        )
        if airplay_only:
            entry = {**existing, "name": args.name}
        else:
            identifier, credentials = asyncio.run(_pair(args.host, "companion", read_pin, COMPANION_PROMPT))
            entry.update(identifier=identifier, credentials=credentials)  # drops any old AirPlay credentials
            _save(args.file, tvs, entry)
            tvs = _load(args.file)
            print(f"Paired {args.name} for control. The TV now shows a second PIN, for AirPlay.")
        try:
            _, airplay_credentials = asyncio.run(_pair(args.host, "airplay", read_pin, AIRPLAY_PROMPT))
        except PairError as exc:
            if airplay_only:
                raise
            raise PairError(f"{exc} The TV was saved for control only; run pair again to finish AirPlay.") from None
        entry["airplay_credentials"] = airplay_credentials
        _save(args.file, tvs, entry)
    except PairError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"Paired {args.name} for control and AirPlay and saved it to {args.file}. The credentials were not shown.")
    return 0
