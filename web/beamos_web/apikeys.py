"""Per-project API keys: the digests file, its parser, key lookup and the api-key command.

Only SHA-256 digests are stored. A key is shown to nobody: the command writes it to a private
token file and prints only where it went.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
from collections.abc import Mapping
from pathlib import Path

from beamos_web import pair
from beamos_web.config import ConfigError

DEFAULT_KEYS_FILE = "/run/secrets/beamos-api-keys"
_PROJECT = re.compile(r"[a-z0-9-]{1,32}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_KEY = re.compile(r"[A-Za-z0-9_-]{43,128}")


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def parse_keys(text: str) -> dict[str, str]:
    try:
        data = json.loads(text)
    except ValueError:
        raise ConfigError("API keys file is not valid JSON") from None
    if not isinstance(data, dict):
        raise ConfigError("API keys file must be a JSON object")
    if len(data) > 32:
        raise ConfigError("API keys file: 0 to 32 projects are allowed")

    keys: dict[str, str] = {}
    for project, value in data.items():
        if not _PROJECT.fullmatch(project):
            raise ConfigError("API keys file: project ids must be 1-32 lowercase letters, digits or hyphens")
        if not isinstance(value, str) or not _DIGEST.fullmatch(value):
            raise ConfigError(f"API keys file: the entry for {project} must be a 64-character lowercase SHA-256 hex digest")
        keys[project] = value
    if len(set(keys.values())) != len(keys):
        raise ConfigError("API keys file: two projects share a key")
    return keys


def load_keys(path: str) -> dict[str, str] | None:
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        raise ConfigError("Can't read the API keys file named by BEAMOS_API_KEYS_FILE") from None
    return parse_keys(text)


def project_for(keys: Mapping[str, str] | None, token: object, relay_token: str) -> str | None:
    if keys is None or not isinstance(token, str) or not _KEY.fullmatch(token):
        return None
    if hmac.compare_digest(token.encode(), relay_token.encode()):
        return None
    # No early exit: every digest is compared, so timing does not reveal which project matched.
    d = digest(token).encode()
    found = None
    for project, value in keys.items():
        if hmac.compare_digest(d, value.encode()):
            found = project
    return found


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m beamos_web api-key")
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser("new", help="create or rotate a project's key")
    new.add_argument("--project", required=True, help="project id, e.g. weather")
    new.add_argument("--keys-file", required=True, type=Path, help="API keys file to create or update")
    new.add_argument("--token-file", required=True, type=Path, help="new file to hold the key")
    revoke = commands.add_parser("revoke", help="remove a project's key")
    revoke.add_argument("--project", required=True, help="project id, e.g. weather")
    revoke.add_argument("--keys-file", required=True, type=Path, help="API keys file to update")
    args = parser.parse_args(argv)

    if not _PROJECT.fullmatch(args.project):
        print("Project ids must be 1-32 lowercase letters, digits or hyphens.", file=sys.stderr)
        return 1
    try:
        keys = load_keys(str(args.keys_file)) or {}
    except ConfigError as exc:
        print(f"The API keys file is invalid, so it was left unchanged: {exc}", file=sys.stderr)
        return 1
    if args.command == "new":
        return _new(args.project, args.keys_file, args.token_file, keys)
    return _revoke(args.project, args.keys_file, keys)


def _new(project: str, keys_file: Path, token_file: Path, keys: dict[str, str]) -> int:
    token = secrets.token_urlsafe(32)
    try:
        fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print("That token file already exists. Choose a new file; it was left unchanged.", file=sys.stderr)
        return 1
    except OSError:
        print("Couldn't create the token file, so nothing changed.", file=sys.stderr)
        return 1
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token)
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        token_file.unlink(missing_ok=True)
        print("Couldn't write the token file, so nothing changed.", file=sys.stderr)
        return 1

    rotated = project in keys
    keys[project] = digest(token)
    try:
        parse_keys(json.dumps(keys))  # same rules the server applies at startup
        pair._write_private(keys_file, keys)
    except (OSError, ConfigError):
        token_file.unlink(missing_ok=True)
        print("Couldn't write the API keys file, so nothing changed.", file=sys.stderr)
        return 1

    if rotated:
        print(f"Rotated the key for {project}: saved the new key to {token_file}. "
              f"Its hash is in {keys_file}. The key was not shown.")
    else:
        print(f"Saved a new key for {project} to {token_file}. "
              f"Its hash is in {keys_file}. The key was not shown.")
    return 0


def _revoke(project: str, keys_file: Path, keys: dict[str, str]) -> int:
    if project not in keys:
        print("No key for that project in the API keys file.", file=sys.stderr)
        return 1
    del keys[project]
    try:
        pair._write_private(keys_file, keys)
    except OSError:
        print("Couldn't write the API keys file, so nothing changed.", file=sys.stderr)
        return 1
    print(f"Revoked the key for {project}. Restart the controller with the updated secret to apply it.")
    return 0
