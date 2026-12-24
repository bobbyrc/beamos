import base64
import contextlib
import io
import unittest
from unittest import mock

from beamos_web import auth
from beamos_web.auth import LoginLimiter, SessionStore, hash_password, verify_password


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class PasswordTests(unittest.TestCase):
    def test_hash_format(self):
        encoded = hash_password("correct horse battery")
        parts = encoded.split("$")
        self.assertEqual(len(parts), 6)
        self.assertEqual(parts[:4], ["scrypt", "16384", "8", "1"])
        self.assertEqual(len(base64.b64decode(parts[4])), 16)
        self.assertEqual(len(base64.b64decode(parts[5])), 32)

    def test_verify_true_and_wrong_password_false(self):
        encoded = hash_password("correct horse battery")
        self.assertTrue(verify_password("correct horse battery", encoded))
        self.assertFalse(verify_password("wrong horse battery", encoded))

    def test_salt_is_random(self):
        self.assertNotEqual(hash_password("same password here"),
                            hash_password("same password here"))

    def test_malformed_inputs_return_false(self):
        good = hash_password("correct horse battery").split("$")
        malformed = [
            "",
            "scrypt",
            "scrypt$",
            "bcrypt$16384$8$1$AAAA$AAAA",
            "scrypt$16384$8$1$AAAA",
            "scrypt$16384$8$1$AAAA$AAAA$extra",
            "scrypt$abc$8$1$AAAA$AAAA",
            "scrypt$16384$8$1$!!!notb64!!!$AAAA",
            "scrypt$16384$8$1$AAAA$",
            "scrypt$3$8$1$AAAA$AAAA",
            f"scrypt$2097152$8$1${good[4]}${good[5]}",
            f"scrypt$16384$33$1${good[4]}${good[5]}",
            f"scrypt$16384$8$17${good[4]}${good[5]}",
            f"scrypt$16384$0$1${good[4]}${good[5]}",
            f"scrypt$16384$8$0${good[4]}${good[5]}",
        ]
        for encoded in malformed:
            with self.subTest(encoded=encoded):
                self.assertFalse(verify_password("correct horse battery", encoded))


class SessionStoreTests(unittest.TestCase):
    def test_create_get_delete(self):
        store = SessionStore(clock=FakeClock())
        session = store.create()
        self.assertEqual(store.get(session.id), session)
        self.assertGreaterEqual(len(session.id), 43)
        self.assertGreaterEqual(len(session.csrf), 43)
        self.assertNotEqual(session.id, session.csrf)
        store.delete(session.id)
        self.assertIsNone(store.get(session.id))

    def test_unknown_and_none_ids(self):
        store = SessionStore(clock=FakeClock())
        self.assertIsNone(store.get(None))
        self.assertIsNone(store.get("nope"))
        store.delete(None)
        store.delete("nope")

    def test_expiry_with_fake_clock(self):
        clock = FakeClock()
        store = SessionStore(ttl=100, clock=clock)
        session = store.create()
        clock.now += 99.9
        self.assertIsNotNone(store.get(session.id))
        clock.now += 0.1
        self.assertIsNone(store.get(session.id))
        self.assertIsNone(store.get(session.id))


class DeleteOthersTests(unittest.TestCase):
    def test_keeps_only_the_given_session_and_counts_the_rest(self):
        store = SessionStore(clock=FakeClock())
        keep = store.create()
        others = [store.create() for _ in range(3)]
        self.assertEqual(store.delete_others(keep.id), 3)
        self.assertEqual(store.get(keep.id), keep)
        for session in others:
            self.assertIsNone(store.get(session.id))
        self.assertEqual(store.delete_others(keep.id), 0)


class LoginLimiterTests(unittest.TestCase):
    def test_blocks_after_five_failures_and_allows_after_window(self):
        clock = FakeClock()
        limiter = LoginLimiter(max_failures=5, window=900, clock=clock)
        for _ in range(4):
            limiter.record_failure()
        self.assertEqual(limiter.retry_after(), 0)
        limiter.record_failure()
        self.assertEqual(limiter.retry_after(), 900)

        clock.now += 100
        self.assertEqual(limiter.retry_after(), 800)
        clock.now += 799.5
        self.assertEqual(limiter.retry_after(), 1)
        clock.now += 0.5
        self.assertEqual(limiter.retry_after(), 0)

    def test_block_lifts_when_the_fifth_most_recent_failure_leaves(self):
        clock = FakeClock()
        limiter = LoginLimiter(max_failures=5, window=900, clock=clock)
        for _ in range(6):
            limiter.record_failure()
            clock.now += 10
        # Six failures in window: blocked until the second-oldest leaves, not the oldest.
        clock.now = 1900.0
        self.assertEqual(limiter.retry_after(), 10)
        clock.now = 1920.0
        self.assertEqual(limiter.retry_after(), 0)

    def test_reset_clears(self):
        clock = FakeClock()
        limiter = LoginLimiter(clock=clock)
        for _ in range(5):
            limiter.record_failure()
        self.assertGreater(limiter.retry_after(), 0)
        limiter.reset()
        self.assertEqual(limiter.retry_after(), 0)


class MainHashPasswordTests(unittest.TestCase):
    def run_main(self, answers):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("getpass.getpass", side_effect=answers) as gp, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = auth.main_hash_password()
        return code, out.getvalue(), err.getvalue(), gp

    def test_success_prints_verifiable_hash(self):
        password = "a long enough password"
        code, out, err, gp = self.run_main([password, password])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(gp.call_args_list, [mock.call("Password: "),
                                             mock.call("Repeat password: ")])
        encoded = out.strip()
        self.assertTrue(encoded.startswith("scrypt$16384$8$1$"))
        self.assertTrue(verify_password(password, encoded))

    def test_mismatch(self):
        code, out, err, _ = self.run_main(["a long enough password", "a long enough pass"])
        self.assertEqual(code, 1)
        self.assertEqual(err.strip(), "Passwords don't match.")
        self.assertEqual(out, "")

    def test_too_short(self):
        code, out, err, _ = self.run_main(["short pass1", "short pass1"])
        self.assertEqual(code, 1)
        self.assertEqual(err.strip(), "Use at least 12 characters.")
        self.assertEqual(out, "")


if __name__ == "__main__":
    unittest.main()
