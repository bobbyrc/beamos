"""Password hashing, in-memory sessions and login rate limiting."""

from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import math
import os
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

_N, _R, _P = 16384, 8, 1
_KEY_LEN = 32
_MAXMEM = 64 * 1024 * 1024
_MAX_N, _MAX_R, _MAX_P = 2**20, 32, 16
_MIN_PASSWORD = 12


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    key = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=_N, r=_R, p=_P, dklen=_KEY_LEN, maxmem=_MAXMEM
    )
    return (
        f"scrypt${_N}${_R}${_P}$"
        f"{base64.b64encode(salt).decode('ascii')}${base64.b64encode(key).decode('ascii')}"
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n_s, r_s, p_s, salt_s, key_s = encoded.split("$")
        if scheme != "scrypt":
            return False
        n, r, p = int(n_s), int(r_s), int(p_s)
        if not (2 <= n <= _MAX_N and 1 <= r <= _MAX_R and 1 <= p <= _MAX_P):
            return False
        salt = base64.b64decode(salt_s, validate=True)
        expected = base64.b64decode(key_s, validate=True)
        if not expected:
            return False
        actual = hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected), maxmem=_MAXMEM
        )
    except ValueError:  # includes binascii.Error, wrong part count, bad ints, scrypt parameter errors
        return False
    return hmac.compare_digest(actual, expected)


@dataclass
class Session:
    id: str
    csrf: str
    created: float


class SessionStore:
    def __init__(self, ttl: float = 12 * 3600, clock: Callable[[], float] = time.monotonic):
        self._ttl = ttl
        self._clock = clock
        self._sessions: dict[str, Session] = {}

    def create(self) -> Session:
        session = Session(
            id=secrets.token_urlsafe(32),
            csrf=secrets.token_urlsafe(32),
            created=self._clock(),
        )
        self._sessions[session.id] = session
        return session

    def get(self, session_id: str | None) -> Session | None:
        if session_id is None:
            return None
        session = self._sessions.get(session_id)
        if session is None:
            return None
        if self._clock() - session.created >= self._ttl:
            del self._sessions[session_id]
            return None
        return session

    def delete(self, session_id: str | None) -> None:
        if session_id is not None:
            self._sessions.pop(session_id, None)

    def delete_others(self, keep_id: str) -> int:
        others = [sid for sid in self._sessions if sid != keep_id]
        for sid in others:
            del self._sessions[sid]
        return len(others)


class OneTimeKeys:
    """Keys that sign one browser in once, soon after they were made. A desktop app opens its own window with them."""

    def __init__(self, ttl: float = 60, clock: Callable[[], float] = time.monotonic):
        self._ttl = ttl
        self._clock = clock
        self._keys: dict[str, float] = {}

    def create(self) -> str:
        now = self._clock()
        self._keys = {key: made for key, made in self._keys.items() if now - made < self._ttl}
        key = secrets.token_urlsafe(32)
        self._keys[key] = now
        return key

    def use(self, key: str) -> bool:
        made = self._keys.pop(key, None)
        return made is not None and self._clock() - made < self._ttl


class LoginLimiter:
    def __init__(
        self,
        max_failures: int = 5,
        window: float = 900,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._max = max_failures
        self._window = window
        self._clock = clock
        self._failures: list[float] = []

    def _prune(self) -> None:
        now = self._clock()
        self._failures = [t for t in self._failures if now - t < self._window]

    def retry_after(self) -> int:
        self._prune()
        if len(self._failures) < self._max:
            return 0
        # The block lifts when the failure that brings the count below max leaves the window.
        blocking = self._failures[len(self._failures) - self._max]
        remaining = blocking + self._window - self._clock()
        return max(1, math.ceil(remaining))

    def record_failure(self) -> None:
        self._prune()
        self._failures.append(self._clock())

    def reset(self) -> None:
        self._failures.clear()


def main_hash_password() -> int:
    password = getpass.getpass("Password: ")
    repeat = getpass.getpass("Repeat password: ")
    if password != repeat:
        print("Passwords don't match.", file=sys.stderr)
        return 1
    if len(password) < _MIN_PASSWORD:
        print(f"Use at least {_MIN_PASSWORD} characters.", file=sys.stderr)
        return 1
    print(hash_password(password))
    return 0
