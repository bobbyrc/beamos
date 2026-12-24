"""Command line: serve (no arguments), hash-password, or diagnose."""

from __future__ import annotations

import logging
import os
import sys

from aiohttp import web

from beamos_web import apikeys, auth, diagnose, pair
from beamos_web.app import create_app
from beamos_web.config import ConfigError, load_config
from beamos_web.devices import RoutingController, controllers
from beamos_web.discovery import Prober
from beamos_web.plugins import plugins_dir, store_dir

USAGE = ("usage: python -m beamos_web [hash-password | diagnose --tv <id> [--wait <seconds>]"
         " | pair --id <id> --name <name> --host <ipv4> --file <path>"
         " | api-key new|revoke ...]")


def serve() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("pyatv").setLevel(logging.WARNING)
    logging.getLogger("pychromecast").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    try:
        config = load_config(os.environ)
        controller = RoutingController(**controllers(config.state_dir))
        app = create_app(config, controller, prober=Prober(serial=controller.serial),
                         plugins_dir=plugins_dir(os.environ), plugin_store=store_dir(os.environ))
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    logging.getLogger("beamos_web").info("beamos-web listening on port %s", config.port)
    web.run_app(
        app,
        host=config.host,
        port=config.port,
        access_log=None,
        print=None,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        return serve()
    if args[0] == "hash-password":
        return auth.main_hash_password()
    if args[0] == "diagnose":
        return diagnose.main(args[1:], os.environ)
    if args[0] == "pair":
        return pair.main(args[1:])
    if args[0] == "api-key":
        return apikeys.main(args[1:])
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
