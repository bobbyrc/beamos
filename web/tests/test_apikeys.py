"""Project API keys: parsing, lookup, and the api-key command. Keys are synthetic."""

import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from beamos_web import apikeys, pair
from beamos_web.apikeys import digest, load_keys, main, parse_keys, project_for
from beamos_web.config import ConfigError

KEY_A = "A" * 43
KEY_B = "B" * 43
RELAY = "R" * 43
D_A = digest(KEY_A)
D_B = digest(KEY_B)


class KeysTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def keys_file(self, content=None):
        path = self.dir / "keys.json"
        if content is not None:
            path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return path

    def token_file(self, name="token.txt"):
        return self.dir / name


class ParseKeysTests(KeysTestCase):
    def test_valid_and_empty(self):
        self.assertEqual(parse_keys(json.dumps({"weather": D_A, "lights": D_B})),
                         {"weather": D_A, "lights": D_B})
        self.assertEqual(parse_keys("{}"), {})

    def test_invalid_entries_are_rejected_without_leaking_digests(self):
        cases = [
            ("project ids must be 1-32", {"Bad_ID": D_A}),
            ("project ids must be 1-32", {"x" * 33: D_A}),
            ("the entry for weather must be", {"weather": "abc"}),
            ("the entry for weather must be", {"weather": D_A.upper()}),
            ("the entry for weather must be", {"weather": 5}),
        ]
        for fragment, data in cases:
            with self.subTest(data=data):
                with self.assertRaises(ConfigError) as ctx:
                    parse_keys(json.dumps(data))
                self.assertIn(fragment, str(ctx.exception))
                for value in data.values():
                    if isinstance(value, str):
                        self.assertNotIn(value, str(ctx.exception))

    def test_duplicate_digest(self):
        with self.assertRaises(ConfigError) as ctx:
            parse_keys(json.dumps({"weather": D_A, "lights": D_A}))
        self.assertIn("two projects share a key", str(ctx.exception))
        self.assertNotIn(D_A, str(ctx.exception))

    def test_too_many_entries(self):
        data = {f"p{i}": digest(f"{i:043d}") for i in range(33)}
        with self.assertRaises(ConfigError) as ctx:
            parse_keys(json.dumps(data))
        self.assertIn("0 to 32 projects", str(ctx.exception))

    def test_not_an_object(self):
        for text in ("[]", '"x"', "not json", ""):
            with self.subTest(text=text):
                with self.assertRaises(ConfigError):
                    parse_keys(text)


class LoadKeysTests(KeysTestCase):
    def test_missing_file_is_none(self):
        self.assertIsNone(load_keys(str(self.dir / "absent.json")))

    def test_invalid_file_is_config_error(self):
        path = self.keys_file("{bad json")
        with self.assertRaises(ConfigError):
            load_keys(str(path))

    def test_unreadable_file_is_config_error(self):
        path = self.keys_file("{}")
        with mock.patch("builtins.open", side_effect=PermissionError("nope")):
            with self.assertRaises(ConfigError) as ctx:
                load_keys(str(path))
        self.assertIn("Can't read the API keys file", str(ctx.exception))

    def test_valid_file(self):
        self.assertEqual(load_keys(str(self.keys_file({"weather": D_A}))), {"weather": D_A})


class ProjectForTests(unittest.TestCase):
    def setUp(self):
        self.keys = {"weather": D_A, "lights": D_B}

    def test_right_key_finds_project(self):
        self.assertEqual(project_for(self.keys, KEY_A, RELAY), "weather")
        self.assertEqual(project_for(self.keys, KEY_B, RELAY), "lights")

    def test_wrong_key_is_none(self):
        self.assertIsNone(project_for(self.keys, "C" * 43, RELAY))

    def test_short_or_malformed_key_is_none(self):
        for token in ("A" * 42, "A" * 129, "A" * 42 + "!", None, 5, ""):
            with self.subTest(token=token):
                self.assertIsNone(project_for(self.keys, token, RELAY))

    def test_relay_token_is_refused_even_if_its_digest_is_listed(self):
        keys = {"weather": digest(RELAY)}
        self.assertIsNone(project_for(keys, RELAY, RELAY))

    def test_no_keys_is_none(self):
        self.assertIsNone(project_for(None, KEY_A, RELAY))


class CliTests(KeysTestCase):
    def test_new_creates_private_token_and_digest(self):
        keys = self.keys_file()
        token = self.token_file()
        code, out, err = self.run_cli("new", "--project", "weather",
                                      "--keys-file", str(keys), "--token-file", str(token))
        self.assertEqual(code, 0, err)
        self.assertEqual(out, f"Saved a new key for weather to {token}. "
                              f"Its hash is in {keys}. The key was not shown.\n")
        secret = token.read_text(encoding="utf-8")
        self.assertEqual(len(secret), 43)
        self.assertEqual(stat.S_IMODE(os.stat(token).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(keys).st_mode), 0o600)
        self.assertEqual(json.loads(keys.read_text()), {"weather": digest(secret)})
        self.assertNotIn(secret, out + err)
        self.assertNotIn(digest(secret), out + err)

    def test_new_refuses_existing_token_file_and_keeps_keys(self):
        keys = self.keys_file({"lights": D_B})
        before = keys.read_bytes()
        token = self.token_file()
        token.write_text("old", encoding="utf-8")
        code, out, err = self.run_cli("new", "--project", "weather",
                                      "--keys-file", str(keys), "--token-file", str(token))
        self.assertEqual(code, 1)
        self.assertIn("That token file already exists", err)
        self.assertEqual(keys.read_bytes(), before)
        self.assertEqual(token.read_text(encoding="utf-8"), "old")

    def test_new_rotates_existing_project_and_keeps_others(self):
        keys = self.keys_file({"weather": D_A, "lights": D_B})
        token = self.token_file()
        code, out, err = self.run_cli("new", "--project", "weather",
                                      "--keys-file", str(keys), "--token-file", str(token))
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("Rotated the key for weather: saved the new key to "))
        stored = json.loads(keys.read_text())
        self.assertEqual(set(stored), {"weather", "lights"})
        self.assertEqual(stored["lights"], D_B)
        self.assertEqual(stored["weather"], digest(token.read_text(encoding="utf-8")))
        self.assertNotEqual(stored["weather"], D_A)
        self.assertNotIn(D_A, out + err)

    def test_keys_write_failure_removes_token_file(self):
        keys = self.keys_file({"lights": D_B})
        token = self.token_file()
        with mock.patch("beamos_web.pair._write_private", side_effect=OSError("disk full")):
            code, out, err = self.run_cli("new", "--project", "weather",
                                          "--keys-file", str(keys), "--token-file", str(token))
        self.assertEqual(code, 1)
        self.assertIn("Couldn't write the API keys file, so nothing changed.", err)
        self.assertFalse(token.exists())
        self.assertEqual(json.loads(keys.read_text()), {"lights": D_B})

    def test_invalid_existing_keys_file_is_left_unchanged(self):
        keys = self.keys_file('{"weather": "nope"}')
        before = keys.read_bytes()
        token = self.token_file()
        code, out, err = self.run_cli("new", "--project", "weather",
                                      "--keys-file", str(keys), "--token-file", str(token))
        self.assertEqual(code, 1)
        self.assertIn("The API keys file is invalid, so it was left unchanged", err)
        self.assertEqual(keys.read_bytes(), before)
        self.assertFalse(token.exists())

    def test_bad_project_id_is_rejected_first(self):
        keys = self.keys_file()
        token = self.token_file()
        code, out, err = self.run_cli("new", "--project", "Bad Id",
                                      "--keys-file", str(keys), "--token-file", str(token))
        self.assertEqual(code, 1)
        self.assertFalse(token.exists())
        self.assertFalse(keys.exists())

    def test_revoke_removes_only_that_project(self):
        keys = self.keys_file({"weather": D_A, "lights": D_B})
        code, out, err = self.run_cli("revoke", "--project", "weather", "--keys-file", str(keys))
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "Revoked the key for weather. "
                              "Restart the controller with the updated secret to apply it.\n")
        self.assertEqual(json.loads(keys.read_text()), {"lights": D_B})
        self.assertEqual(stat.S_IMODE(os.stat(keys).st_mode), 0o600)

    def test_revoke_unknown_project_is_unchanged(self):
        keys = self.keys_file({"lights": D_B})
        before = keys.read_bytes()
        code, out, err = self.run_cli("revoke", "--project", "weather", "--keys-file", str(keys))
        self.assertEqual(code, 1)
        self.assertIn("No key for that project in the API keys file.", err)
        self.assertEqual(keys.read_bytes(), before)

    def test_revoke_missing_file_is_no_key(self):
        code, out, err = self.run_cli("revoke", "--project", "weather",
                                      "--keys-file", str(self.dir / "absent.json"))
        self.assertEqual(code, 1)
        self.assertIn("No key for that project", err)
        self.assertFalse((self.dir / "absent.json").exists())


if __name__ == "__main__":
    unittest.main()
