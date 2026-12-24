"""Tests for beamos_web.plugin_store: install, update and remove, each with commit, rollback and crashes."""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from beamos_web import plugin_store
from beamos_web.plugin_store import PluginStore, Record

OLD = "a" * 40
NEW = "b" * 40
KINDS = ("install", "update", "remove")
ALLOWED = {"install": {None, NEW}, "update": {OLD, NEW}, "remove": {OLD, None}}


class Crash(BaseException):
    """A stand-in for a power cut: not an Exception, so no handler in the code catches it."""


@contextlib.contextmanager
def crash_at(step: int | None):
    """Counts file renames and plugins.json writes; the step-th one raises Crash before it happens."""
    count = [0]

    def counted(real):
        def call(*args, **kwargs):
            count[0] += 1
            if count[0] == step:
                raise Crash()
            return real(*args, **kwargs)

        return call

    with mock.patch("os.rename", counted(os.rename)):
        with mock.patch.object(plugin_store, "write_private", counted(plugin_store.write_private)):
            yield count


def record(commit: str) -> Record:
    return Record(
        repo="https://github.com/octo/hello", commit=commit, installed_at="2026-01-01T00:00:00Z", private=False
    )


def staged(store: PluginStore, text: str) -> Path:
    path = store.new_staging()
    (path / "version.txt").write_text(text)
    return path


def change(store: PluginStore, kind: str) -> None:
    if kind == "remove":
        store.begin("hello", None)
        store.commit(None)
    else:
        store.begin("hello", staged(store, "new"))
        store.commit(record(NEW))


def mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


class PluginStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "store"

    def install_old(self) -> None:
        store = PluginStore(self.root)
        store.begin("hello", staged(store, "old"))
        store.commit(record(OLD))

    def read_version(self) -> str | None:
        path = self.root / "installed" / "hello" / "version.txt"
        return path.read_text() if path.exists() else None

    def disk(self) -> dict:
        path = self.root / "plugins.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def test_install_commit(self) -> None:
        store = PluginStore(self.root)
        store.begin("hello", staged(store, "new"))
        store.commit(record(NEW))
        self.assertEqual(self.read_version(), "new")
        self.assertEqual(PluginStore(self.root).records, {"hello": record(NEW)})
        self.assertEqual(mode(self.root / "plugins.json"), 0o600)
        for folder in ("installed", ".staging", ".previous"):
            self.assertEqual(mode(self.root / folder), 0o700)
        self.assertEqual(os.listdir(self.root / ".staging"), [])

    def test_install_rollback(self) -> None:
        store = PluginStore(self.root)
        store.begin("hello", staged(store, "new"))
        store.rollback()
        self.assertIsNone(self.read_version())
        self.assertEqual(store.records, {})
        self.assertEqual(self.disk(), {"plugins": {}, "pending": None})
        self.assertEqual(os.listdir(self.root / ".staging"), [])

    def test_update_commit(self) -> None:
        self.install_old()
        store = PluginStore(self.root)
        store.begin("hello", staged(store, "new"))
        store.commit(record(NEW))
        self.assertEqual(self.read_version(), "new")
        self.assertEqual(store.records["hello"].commit, NEW)
        self.assertEqual(os.listdir(self.root / ".previous"), [])

    def test_update_rollback(self) -> None:
        self.install_old()
        store = PluginStore(self.root)
        store.begin("hello", staged(store, "new"))
        store.rollback()
        self.assertEqual(self.read_version(), "old")
        self.assertEqual(store.records["hello"].commit, OLD)
        self.assertEqual(os.listdir(self.root / ".staging"), [])
        self.assertEqual(os.listdir(self.root / ".previous"), [])

    def test_remove_commit(self) -> None:
        self.install_old()
        store = PluginStore(self.root)
        store.begin("hello", None)
        store.commit(None)
        self.assertIsNone(self.read_version())
        self.assertEqual(store.records, {})
        self.assertEqual(store.names(), [])

    def test_remove_rollback(self) -> None:
        self.install_old()
        store = PluginStore(self.root)
        store.begin("hello", None)
        store.rollback()
        self.assertEqual(self.read_version(), "old")
        self.assertEqual(store.records["hello"].commit, OLD)

    def test_failed_commit_can_be_rolled_back(self) -> None:
        self.install_old()
        store = PluginStore(self.root)
        store.begin("hello", staged(store, "new"))
        with mock.patch.object(plugin_store, "write_private", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                store.commit(record(NEW))
        store.rollback()
        self.assertEqual(self.read_version(), "old")
        self.assertEqual(store.records["hello"].commit, OLD)
        self.assertIsNone(self.disk()["pending"])

    def test_leftover_previous_is_cleared(self) -> None:
        self.install_old()
        leftover = self.root / ".previous" / "hello"
        leftover.mkdir()
        (leftover / "junk").write_text("x")
        store = PluginStore(self.root)
        self.assertEqual(os.listdir(self.root / ".previous"), [])
        leftover.mkdir()
        (leftover / "junk").write_text("x")
        store.begin("hello", staged(store, "new"))
        store.commit(record(NEW))
        self.assertEqual(self.read_version(), "new")
        self.assertEqual(os.listdir(self.root / ".previous"), [])

    def test_damaged_plugins_json_is_treated_as_empty(self) -> None:
        cases = [
            "{not json",
            "[]",
            '{"plugins": []}',
            '{"plugins": {"../x": {}}}',
            '{"plugins": {"hello": {"repo": 1}}}',
            '{"plugins": {}, "pending": {"name": "../x", "had": true}}',
        ]
        for text in cases:
            with self.subTest(text=text):
                root = Path(tempfile.mkdtemp(dir=self.tmp))
                (root / "plugins.json").write_text(text)
                with self.assertLogs("beamos_web", "WARNING"):
                    store = PluginStore(root)
                self.assertEqual(store.records, {})
                self.assertFalse(store.recovered)

    def test_second_change_is_refused_while_one_is_pending(self) -> None:
        store = PluginStore(self.root)
        store.begin("hello", staged(store, "new"))
        with self.assertRaises(ValueError):
            store.begin("hello", None)
        store.rollback()

    def test_names_and_discard_leave_symlinks_alone(self) -> None:
        self.install_old()
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep")
        (self.root / "installed" / "other").symlink_to(outside, target_is_directory=True)
        (self.root / "installed" / "Bad_Name").mkdir()
        store = PluginStore(self.root)
        self.assertEqual(store.names(), ["hello"])
        store.discard(self.root / "installed" / "other")
        self.assertFalse(os.path.lexists(self.root / "installed" / "other"))
        self.assertEqual((outside / "keep.txt").read_text(), "keep")

    def test_begin_refuses_when_stale_previous_cannot_be_cleared(self) -> None:
        self.install_old()
        store = PluginStore(self.root)  # opening clears leftovers, so the stale copy goes in afterwards
        stale = self.root / ".previous" / "hello"
        stale.mkdir()
        (stale / "version.txt").write_text("stale")
        with mock.patch.object(store, "discard"):
            with self.assertRaises(OSError):
                store.begin("hello", staged(store, "new"))
        store.rollback()
        self.assertEqual(self.read_version(), "old")
        self.assertEqual(store.records["hello"].commit, OLD)
        self.assertIsNone(self.disk()["pending"])

    def run_until_crash(self, kind: str, step: int) -> bool:
        """Rebuilds the state before `kind`, runs it with a crash at `step`, and says whether it crashed."""
        shutil.rmtree(self.root, ignore_errors=True)
        if kind != "install":
            self.install_old()
        store = PluginStore(self.root)
        try:
            with crash_at(step):
                change(store, kind)
        except Crash:
            return True
        return False

    def assert_recovered(self, kind: str) -> None:
        with crash_at(None):
            store = PluginStore(self.root)
        rec = store.records.get("hello")
        commit = rec.commit if rec else None
        self.assertIn(commit, ALLOWED[kind], kind)
        self.assertEqual(store.names(), ["hello"] if rec else [])
        if rec:
            self.assertEqual(self.read_version(), {OLD: "old", NEW: "new"}[commit])
        self.assertIsNone(self.disk().get("pending"))
        self.assertEqual(set(self.disk().get("plugins", {})), set(store.records))
        self.assertEqual(os.listdir(self.root / ".staging"), [])
        self.assertEqual(os.listdir(self.root / ".previous"), [])

    def test_crash_at_every_step_recovers(self) -> None:
        for kind in KINDS:
            with self.subTest(kind=kind):
                for step in itertools.count(1):
                    crashed = self.run_until_crash(kind, step)
                    self.assert_recovered(kind)
                    if not crashed:
                        break

    def test_crash_during_recovery_recovers_again(self) -> None:
        for kind in KINDS:
            with self.subTest(kind=kind):
                for step in itertools.count(1):
                    if not self.run_until_crash(kind, step):
                        break
                    for rstep in itertools.count(1):
                        self.run_until_crash(kind, step)
                        try:
                            with crash_at(rstep):
                                PluginStore(self.root)
                        except Crash:
                            self.assert_recovered(kind)
                            continue
                        self.assert_recovered(kind)
                        break


if __name__ == "__main__":
    unittest.main()
