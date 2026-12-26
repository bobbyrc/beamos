import json
import os
import tempfile
import unittest

from beamos_web.config import (
    ConfigError,
    TvConfig,
    load_config,
    needs_airplay,
    network_of,
    parse_clients,
    parse_networks,
    parse_tvs,
    tvs_to_json,
)

TOKEN = "TOKEN-SHOULD-NOT-APPEAR"
HASH = "scrypt$16384$8$1$c2FsdA==$a2V5"
CREDS = "CREDS-SHOULD-NOT-APPEAR"
IDENT = "IDENT-SHOULD-NOT-APPEAR"
SECRETS = (TOKEN, HASH, CREDS, IDENT)

TV_A = {"id": "living-room", "name": "Living Room", "host": "192.0.2.10",
        "identifier": "fake-id-1", "credentials": "fake-creds-1"}
TV_B = {"id": "office", "name": "Office", "host": "192.0.2.11",
        "identifier": "fake-id-2", "credentials": "fake-creds-2"}


class ConfigTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def write_tvs(self, content):
        self.count = getattr(self, "count", 0) + 1
        path = os.path.join(self.dir, f"tvs-{self.count}.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content if isinstance(content, str) else json.dumps(content))
        return path

    def env(self, **overrides):
        values = {
            "BEAMOS_API_URL": "http://192.0.2.20:8080",
            "BEAMOS_TOKEN": TOKEN,
            "BEAMOS_WEB_ORIGIN": "https://beamos.example.test",
            "BEAMOS_WEB_PASSWORD_HASH": HASH,
            "BEAMOS_TVS_FILE": self.write_tvs([TV_A]),
        }
        values.update(overrides)
        return {k: v for k, v in values.items() if v is not None}


class LoadConfigTests(ConfigTestCase):
    def test_no_tvs_only_with_the_setting(self):
        none = self.write_tvs([])
        config = load_config(self.env(BEAMOS_TVS_FILE=none, BEAMOS_ALLOW_NO_TVS="1"))
        self.assertEqual((config.tvs, config.allow_no_tvs), ((), True))
        self.assertFalse(load_config(self.env()).allow_no_tvs)
        for value in (None, "", "0", "true"):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "1 to 8"):
                load_config(self.env(BEAMOS_TVS_FILE=none, BEAMOS_ALLOW_NO_TVS=value))

    def test_valid_round_trip_with_defaults(self):
        tvs_path = self.write_tvs([TV_A, TV_B])
        env = self.env(BEAMOS_TVS_FILE=tvs_path)
        config = load_config(env)
        self.assertEqual(config.api_url, "http://192.0.2.20:8080")
        self.assertEqual(config.token, TOKEN)
        self.assertEqual(config.origin, "https://beamos.example.test")
        self.assertEqual(config.password_hash, HASH)
        self.assertEqual(config.host, "0.0.0.0")
        self.assertEqual(config.port, 18764)
        self.assertEqual([tv.id for tv in config.tvs], ["living-room", "office"])
        self.assertEqual(config.tvs[0].credentials, "fake-creds-1")

    def test_optional_host_and_port_overrides(self):
        config = load_config(self.env(BEAMOS_WEB_HOST="127.0.0.1", BEAMOS_WEB_PORT="9000"))
        self.assertEqual(config.host, "127.0.0.1")
        self.assertEqual(config.port, 9000)

    def test_missing_or_empty_required_names_variable_only(self):
        for name in ("BEAMOS_API_URL", "BEAMOS_TOKEN",
                     "BEAMOS_WEB_ORIGIN", "BEAMOS_WEB_PASSWORD_HASH"):
            for value in (None, ""):
                with self.subTest(name=name, value=value):
                    with self.assertRaises(ConfigError) as ctx:
                        load_config(self.env(**{name: value}))
                    self.assertIn(name, str(ctx.exception))

    def test_bad_api_url_shapes(self):
        bad = [
            "ftp://192.0.2.20",
            "http://",
            "http://user:pw@192.0.2.20",
            "http://192.0.2.20/",
            "http://192.0.2.20/api",
            "http://192.0.2.20?x=1",
            "http://192.0.2.20#frag",
            "http://192.0.2.20:99999",
        ]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as ctx:
                    load_config(self.env(BEAMOS_API_URL=value))
                self.assertIn("BEAMOS_API_URL", str(ctx.exception))
                self.assertNotIn(value, str(ctx.exception))

    def test_origin_rules(self):
        allowed = [
            "https://beamos.example.test",
            "http://localhost:18764",
            "http://127.0.0.1:18764",
        ]
        for value in allowed:
            with self.subTest(value=value):
                config = load_config(self.env(BEAMOS_WEB_ORIGIN=value))
                self.assertEqual(config.origin, value)

        rejected = [
            "http://192.168.1.50:18764",
            "http://beamos.example.test",
            "https://beamos.example.test/",
            "https://beamos.example.test/app",
            "https://user@beamos.example.test",
            "https://beamos.example.test?x=1",
        ]
        for value in rejected:
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as ctx:
                    load_config(self.env(BEAMOS_WEB_ORIGIN=value))
                self.assertIn("BEAMOS_WEB_ORIGIN", str(ctx.exception))
                self.assertNotIn(value, str(ctx.exception))

    def test_password_hash_shape(self):
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.env(BEAMOS_WEB_PASSWORD_HASH="PASSWORD-HASH-SHOULD-NOT-APPEAR"))
        self.assertIn("BEAMOS_WEB_PASSWORD_HASH", str(ctx.exception))
        self.assertNotIn("PASSWORD-HASH-SHOULD-NOT-APPEAR", str(ctx.exception))

    def test_bad_port(self):
        for value in ("0", "65536", "abc", "-1", "18764x"):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as ctx:
                    load_config(self.env(BEAMOS_WEB_PORT=value))
                self.assertIn("BEAMOS_WEB_PORT", str(ctx.exception))

    def test_unreadable_tvs_file(self):
        missing = os.path.join(self.dir, "does-not-exist.json")
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.env(BEAMOS_TVS_FILE=missing))
        self.assertEqual(str(ctx.exception),
                         "Can't read the TVs file named by BEAMOS_TVS_FILE")

    def test_non_utf8_tvs_file(self):
        path = os.path.join(self.dir, "bad.json")
        with open(path, "wb") as handle:
            handle.write(b"\xff\xfe\x00bad")
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.env(BEAMOS_TVS_FILE=path))
        self.assertEqual(str(ctx.exception),
                         "Can't read the TVs file named by BEAMOS_TVS_FILE")

    def test_reprs_hide_secrets(self):
        config = load_config(self.env(BEAMOS_TVS_FILE=self.write_tvs([
            {**TV_A, "credentials": CREDS}])))
        for text in (repr(config), repr(config.tvs[0])):
            for secret in (TOKEN, HASH, CREDS):
                with self.subTest(secret=secret):
                    self.assertNotIn(secret, text)


class ParseTvsTests(ConfigTestCase):
    def assert_tv_error(self, data, fragment):
        content = data if isinstance(data, str) else json.dumps(data)
        with self.assertRaises(ConfigError) as ctx:
            parse_tvs(content)
        self.assertIn(fragment, str(ctx.exception))
        for secret in SECRETS:
            self.assertNotIn(secret, str(ctx.exception))

    def test_valid_list(self):
        tvs = parse_tvs(json.dumps([TV_A, TV_B]))
        self.assertEqual(tuple(tv.name for tv in tvs), ("Living Room", "Office"))

    def test_companion_port_is_optional(self):
        tvs = parse_tvs(json.dumps([TV_A, {**TV_B, "companion_port": 49153}]))
        self.assertEqual((tvs[0].companion_port, tvs[1].companion_port), (None, 49153))
        tvs = parse_tvs(json.dumps([{**TV_A, "companion_port": None}]))
        self.assertIsNone(tvs[0].companion_port)

    def test_name_is_stripped(self):
        tvs = parse_tvs(json.dumps([{**TV_A, "name": "  Den  "}]))
        self.assertEqual(tvs[0].name, "Den")

    def test_count_bounds(self):
        self.assert_tv_error("[]", "1 to 8")
        nine = [{**TV_A, "id": f"tv-{i}"} for i in range(9)]
        self.assert_tv_error(nine, "1 to 8")
        self.assertEqual(parse_tvs("[]", allow_none=True), ())
        with self.assertRaisesRegex(ConfigError, "1 to 8"):
            parse_tvs(json.dumps(nine), allow_none=True)

    def test_not_json_or_not_array(self):
        self.assert_tv_error("{not json CREDS-SHOULD-NOT-APPEAR", "not valid JSON")
        self.assert_tv_error({"id": "x"}, "JSON array")

    def test_entry_must_be_object(self):
        self.assert_tv_error(["CREDS-SHOULD-NOT-APPEAR"], "TV 1: must be an object")

    def test_missing_and_extra_fields(self):
        missing = {k: v for k, v in TV_A.items() if k != "host"}
        self.assert_tv_error([missing], "TV 1: missing field host")
        extra = {**TV_A, "mac": "IDENT-SHOULD-NOT-APPEAR"}
        self.assert_tv_error([extra], "TV 1: fields must be")

    def test_field_rules_name_index_and_field(self):
        cases = [
            ({"id": "Bad_ID"}, "TV 2: id must be"),
            ({"id": "x" * 33}, "TV 2: id must be"),
            ({"name": ""}, "TV 2: name must be 1-40 characters"),
            ({"name": "   "}, "TV 2: name must be 1-40 characters"),
            ({"name": "n" * 41}, "TV 2: name must be 1-40 characters"),
            ({"host": "192.0.2.300"}, "TV 2: host must be an IPv4 address"),
            ({"host": "HOST-SHOULD-NOT-APPEAR"}, "TV 2: host must be an IPv4 address"),
            ({"host": 3232235777}, "TV 2: host must be an IPv4 address"),
            ({"identifier": ""}, "TV 2: identifier must be a non-empty string"),
            ({"credentials": None}, "TV 2: credentials must be a non-empty string"),
            ({"companion_port": 0}, "TV 2: companion_port must be an integer from 1 to 65535"),
            ({"companion_port": 65536}, "TV 2: companion_port must be an integer from 1 to 65535"),
            ({"companion_port": "49153"}, "TV 2: companion_port must be an integer from 1 to 65535"),
            ({"companion_port": True}, "TV 2: companion_port must be an integer from 1 to 65535"),
            ({"companion_port": 49153.0}, "TV 2: companion_port must be an integer from 1 to 65535"),
        ]
        for override, fragment in cases:
            with self.subTest(override=override):
                self.assert_tv_error([TV_A, {**TV_B, **override}], fragment)

    def test_duplicate_id(self):
        self.assert_tv_error([TV_A, {**TV_B, "id": "living-room"}],
                             "TV 2: id is already used by an earlier TV")

    def test_duplicate_host(self):
        self.assert_tv_error([TV_A, {**TV_B, "host": TV_A["host"]}], "TV 2: host must be unique")
        with self.assertRaises(ConfigError) as ctx:
            parse_tvs(json.dumps([TV_A, {**TV_B, "host": TV_A["host"]}]))
        self.assertNotIn(TV_A["host"], str(ctx.exception))


class ServiceAddressTests(ConfigTestCase):
    SOCKET = "/run/beamos/api.sock"

    def test_socket_only_sets_placeholder_url(self):
        config = load_config(self.env(BEAMOS_API_URL=None, BEAMOS_API_SOCKET=self.SOCKET))
        self.assertEqual(config.api_socket, self.SOCKET)
        self.assertEqual(config.api_url, "http://beamos")

    def test_url_only_leaves_socket_unset(self):
        config = load_config(self.env())
        self.assertIsNone(config.api_socket)
        self.assertEqual(config.api_url, "http://192.0.2.20:8080")

    def test_both_set_is_refused(self):
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.env(BEAMOS_API_SOCKET=self.SOCKET))
        self.assertEqual(str(ctx.exception), "Set only one of BEAMOS_API_SOCKET and BEAMOS_API_URL")

    def test_neither_set_is_refused(self):
        for socket_value, url_value in ((None, None), ("", ""), (None, "")):
            with self.subTest(socket=socket_value, url=url_value):
                with self.assertRaises(ConfigError) as ctx:
                    load_config(self.env(BEAMOS_API_URL=url_value, BEAMOS_API_SOCKET=socket_value))
                self.assertEqual(str(ctx.exception),
                                 "Set BEAMOS_API_SOCKET (or BEAMOS_API_URL for development)")

    def test_relative_or_bad_socket_path_is_refused(self):
        bad = ["run/beamos/api.sock", "api.sock", "/run/beamos/bad\0name.sock", "/" + "x" * 100]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as ctx:
                    load_config(self.env(BEAMOS_API_URL=None, BEAMOS_API_SOCKET=value))
                self.assertIn("BEAMOS_API_SOCKET", str(ctx.exception))
                self.assertNotIn(value, str(ctx.exception))

    def test_socket_path_length_limit_is_inclusive(self):
        path = "/" + "x" * 99
        self.assertEqual(len(path), 100)
        config = load_config(self.env(BEAMOS_API_URL=None, BEAMOS_API_SOCKET=path))
        self.assertEqual(config.api_socket, path)

    def test_missing_socket_file_is_allowed(self):
        path = os.path.join(self.dir, "not-created-yet.sock")
        self.assertFalse(os.path.exists(path))
        config = load_config(self.env(BEAMOS_API_URL=None, BEAMOS_API_SOCKET=path))
        self.assertEqual(config.api_socket, path)


class SecurityRulesTests(ConfigTestCase):
    def test_http_localhost_origin_allowed_and_lan_rejected(self):
        self.assertEqual(
            load_config(self.env(BEAMOS_WEB_ORIGIN="http://localhost:18764")).origin,
            "http://localhost:18764",
        )
        with self.assertRaises(ConfigError):
            load_config(self.env(BEAMOS_WEB_ORIGIN="http://192.168.1.50:18764"))


class ApiKeysConfigTests(ConfigTestCase):
    def test_missing_keys_file_disables_api(self):
        config = load_config(self.env(BEAMOS_API_KEYS_FILE=os.path.join(self.dir, "absent.json")))
        self.assertIsNone(config.api_keys)

    def test_valid_keys_file_is_loaded(self):
        path = os.path.join(self.dir, "keys.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"weather": "a" * 64}, handle)
        config = load_config(self.env(BEAMOS_API_KEYS_FILE=path))
        self.assertEqual(config.api_keys, {"weather": "a" * 64})

    def test_invalid_keys_file_fails_without_showing_value(self):
        path = os.path.join(self.dir, "keys.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write('{"weather": "API-KEY-SHOULD-NOT-APPEAR"}')
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.env(BEAMOS_API_KEYS_FILE=path))
        self.assertIn("weather", str(ctx.exception))
        self.assertNotIn("API-KEY-SHOULD-NOT-APPEAR", str(ctx.exception))


class StateDirConfigTests(ConfigTestCase):
    def test_unset_or_empty_is_none(self):
        self.assertIsNone(load_config(self.env()).state_dir)
        self.assertIsNone(load_config(self.env(BEAMOS_WEB_STATE_DIR="")).state_dir)

    def test_absolute_path_is_kept(self):
        path = os.path.join(self.dir, "state")
        self.assertEqual(load_config(self.env(BEAMOS_WEB_STATE_DIR=path)).state_dir, path)

    def test_relative_path_is_refused(self):
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.env(BEAMOS_WEB_STATE_DIR="state/here"))
        self.assertIn("BEAMOS_WEB_STATE_DIR", str(ctx.exception))


class GitHubConfigTests(ConfigTestCase):
    def test_unset_means_beamos_own_app(self):
        config = load_config(self.env())
        self.assertEqual((config.github_client_id, config.github_app_slug), ("Iv23liOLQC0a8JbV8CCz", "beamos-plugins"))

    def test_both_empty_turns_sign_in_off(self):
        config = load_config(self.env(BEAMOS_GITHUB_CLIENT_ID="", BEAMOS_GITHUB_APP_SLUG=""))
        self.assertEqual((config.github_client_id, config.github_app_slug), ("", ""))

    def test_one_without_the_other_is_refused(self):
        for client_id, slug in (("Iv1.abc", None), (None, "beamos-app"), ("", None), (None, ""),
                                ("Iv1.abc", ""), ("", "beamos-app")):
            with self.subTest(client_id=client_id, slug=slug):
                with self.assertRaises(ConfigError) as ctx:
                    load_config(self.env(BEAMOS_GITHUB_CLIENT_ID=client_id, BEAMOS_GITHUB_APP_SLUG=slug))
                self.assertIn("Set both BEAMOS_GITHUB_CLIENT_ID and BEAMOS_GITHUB_APP_SLUG", str(ctx.exception))

    def test_both_replace_the_default(self):
        config = load_config(self.env(BEAMOS_GITHUB_CLIENT_ID="Iv1.abc-123", BEAMOS_GITHUB_APP_SLUG="beamos-app"))
        self.assertEqual((config.github_client_id, config.github_app_slug), ("Iv1.abc-123", "beamos-app"))

    def test_bad_characters_are_refused_by_name(self):
        for name, value in (("BEAMOS_GITHUB_CLIENT_ID", "Iv 1"), ("BEAMOS_GITHUB_CLIENT_ID", "x" * 101),
                            ("BEAMOS_GITHUB_APP_SLUG", "Beamos"), ("BEAMOS_GITHUB_APP_SLUG", "-app")):
            with self.subTest(name=name, value=value):
                with self.assertRaises(ConfigError) as ctx:
                    load_config(self.env(**{"BEAMOS_GITHUB_CLIENT_ID": "Iv1.abc", "BEAMOS_GITHUB_APP_SLUG": "beamos-app",
                                            name: value}))
                self.assertEqual(str(ctx.exception), f"{name} has characters that aren't allowed")


class TvsToJsonTests(ConfigTestCase):
    def test_round_trip_without_companion_port(self):
        tvs = (TvConfig("living-room", "Living Room", "192.0.2.10", "id-lr", "cred-lr"),)
        text = tvs_to_json(tvs)
        self.assertNotIn("companion_port", text)
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(parse_tvs(text), tvs)

    def test_round_trip_with_companion_port(self):
        tvs = (TvConfig("living-room", "Living Room", "192.0.2.10", "id-lr", "cred-lr", 49153),
               TvConfig("office", "Office", "192.0.2.11", "id-of", "cred-of"))
        text = tvs_to_json(tvs)
        self.assertEqual(json.loads(text)[0]["companion_port"], 49153)
        self.assertNotIn("companion_port", json.loads(text)[1])
        self.assertEqual(parse_tvs(text), tvs)

    def test_apple_tv_file_round_trips_byte_for_byte(self):
        tvs = (TvConfig("living-room", "Living Room", "192.0.2.10", "id-lr", "cred-lr"),
               TvConfig("office", "Office", "192.0.2.11", "id-of", "cred-of", 49153))
        text = tvs_to_json(tvs)
        self.assertEqual(tvs_to_json(parse_tvs(text)), text)

    def test_mixed_list_round_trips_and_writes_chromecast_shape(self):
        tvs = (TvConfig("living-room", "Living Room", "192.0.2.10", "id-lr", "cred-lr"),
               TvConfig("den", "Den", "192.0.2.40", "", "", None, "chromecast"))
        text = tvs_to_json(tvs)
        self.assertEqual(tvs_to_json(parse_tvs(text)), text)
        entry = json.loads(text)[1]
        self.assertEqual(list(entry), ["id", "name", "host", "kind"])
        self.assertEqual(entry["kind"], "chromecast")


class FireTvTests(ConfigTestCase):
    FIRE = {"id": "den", "name": "Den", "host": "192.0.2.13", "kind": "firetv"}

    def test_firetv_entry_parses_with_empty_secrets(self):
        (tv,) = parse_tvs(json.dumps([self.FIRE]))
        self.assertEqual((tv.kind, tv.identifier, tv.credentials, tv.companion_port, tv.airplay_credentials),
                         ("firetv", "", "", None, None))

    def test_firetv_entry_writes_the_chromecast_shape_and_round_trips(self):
        tvs = (TvConfig("living-room", "Living Room", "192.0.2.10", "id-lr", "cred-lr"),
               TvConfig("den", "Den", "192.0.2.13", "", "", None, "firetv"))
        text = tvs_to_json(tvs)
        self.assertEqual(tvs_to_json(parse_tvs(text)), text)
        self.assertEqual(list(json.loads(text)[1]), ["id", "name", "host", "kind"])

    def test_firetv_with_apple_fields_is_refused(self):
        for extra in ({"identifier": "fake-id"}, {"credentials": "CREDS-SHOULD-NOT-APPEAR"},
                      {"companion_port": 49153}, {"airplay_credentials": "fake"}):
            with self.subTest(extra=list(extra)):
                with self.assertRaises(ConfigError) as ctx:
                    parse_tvs(json.dumps([{**self.FIRE, **extra}]))
                self.assertIn("TV 1: fields must be id, name, host, kind", str(ctx.exception))
                self.assertNotIn("CREDS-SHOULD-NOT-APPEAR", str(ctx.exception))

    def test_firetv_missing_host_and_bad_host_are_refused(self):
        with self.assertRaises(ConfigError) as ctx:
            parse_tvs(json.dumps([{k: v for k, v in self.FIRE.items() if k != "host"}]))
        self.assertEqual(str(ctx.exception), "TV 1: missing field host")
        with self.assertRaises(ConfigError) as ctx:
            parse_tvs(json.dumps([{**self.FIRE, "host": "den.local"}]))
        self.assertEqual(str(ctx.exception), "TV 1: host must be an IPv4 address")


class ChromecastTests(ConfigTestCase):
    CAST = {"id": "den", "name": "Den", "host": "192.0.2.40", "kind": "chromecast"}

    def test_chromecast_entry_parses_with_empty_secrets(self):
        (tv,) = parse_tvs(json.dumps([self.CAST]))
        self.assertEqual((tv.kind, tv.identifier, tv.credentials, tv.companion_port),
                         ("chromecast", "", "", None))

    def test_apple_tv_kind_is_optional_and_explicit_ok(self):
        default, explicit = parse_tvs(json.dumps([TV_A, {**TV_B, "kind": "appletv"}]))
        self.assertEqual((default.kind, explicit.kind), ("appletv", "appletv"))

    def test_bad_kind_is_refused(self):
        with self.assertRaises(ConfigError) as ctx:
            parse_tvs(json.dumps([{**TV_A, "kind": "samsung"}]))
        self.assertEqual(str(ctx.exception), "TV 1: kind must be appletv, chromecast, firetv, firetvapp or roku")

    def test_chromecast_with_apple_fields_is_refused(self):
        for extra in ({"identifier": "fake-id"}, {"credentials": "CREDS-SHOULD-NOT-APPEAR"},
                      {"companion_port": 49153}):
            with self.subTest(extra=list(extra)):
                with self.assertRaises(ConfigError) as ctx:
                    parse_tvs(json.dumps([{**self.CAST, **extra}]))
                self.assertIn("TV 1: fields must be id, name, host, kind", str(ctx.exception))
                self.assertNotIn("CREDS-SHOULD-NOT-APPEAR", str(ctx.exception))

    def test_chromecast_missing_host_is_refused(self):
        without_host = {k: v for k, v in self.CAST.items() if k != "host"}
        with self.assertRaises(ConfigError) as ctx:
            parse_tvs(json.dumps([without_host]))
        self.assertEqual(str(ctx.exception), "TV 1: missing field host")

    def test_duplicate_host_across_kinds_is_refused(self):
        with self.assertRaises(ConfigError) as ctx:
            parse_tvs(json.dumps([TV_A, {**self.CAST, "host": TV_A["host"]}]))
        self.assertEqual(str(ctx.exception), "TV 2: host must be unique")


class AirplayCredentialsTests(ConfigTestCase):
    AIRPLAY = "AIRPLAY-SHOULD-NOT-APPEAR"

    def test_apple_tv_with_airplay_credentials_parses_and_round_trips(self):
        (tv,) = parse_tvs(json.dumps([{**TV_A, "airplay_credentials": self.AIRPLAY}]))
        self.assertEqual(tv.airplay_credentials, self.AIRPLAY)
        text = tvs_to_json((tv,))
        self.assertEqual(json.loads(text)[0]["airplay_credentials"], self.AIRPLAY)
        self.assertEqual(parse_tvs(text), (tv,))
        self.assertEqual(tvs_to_json(parse_tvs(text)), text)

    def test_airplay_key_follows_companion_port_in_output(self):
        (tv,) = parse_tvs(json.dumps([{**TV_A, "companion_port": 49153,
                                       "airplay_credentials": self.AIRPLAY}]))
        self.assertEqual(list(json.loads(tvs_to_json((tv,)))[0]),
                         ["id", "name", "host", "identifier", "credentials", "companion_port",
                          "airplay_credentials"])

    def test_empty_or_non_string_airplay_credentials_is_refused_without_value(self):
        for value in ("", "   ", 5, None, ["x"]):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as ctx:
                    parse_tvs(json.dumps([{**TV_A, "airplay_credentials": value}]))
                self.assertEqual(str(ctx.exception),
                                 "TV 1: airplay_credentials must be a non-empty string")

    def test_chromecast_with_airplay_credentials_is_refused(self):
        cast = {"id": "den", "name": "Den", "host": "192.0.2.40", "kind": "chromecast"}
        with self.assertRaises(ConfigError) as ctx:
            parse_tvs(json.dumps([{**cast, "airplay_credentials": self.AIRPLAY}]))
        self.assertIn("TV 1: fields must be id, name, host, kind", str(ctx.exception))
        self.assertNotIn(self.AIRPLAY, str(ctx.exception))

    def test_old_entry_without_airplay_credentials_still_parses(self):
        (tv,) = parse_tvs(json.dumps([TV_A]))
        self.assertIsNone(tv.airplay_credentials)
        self.assertNotIn("airplay_credentials", tvs_to_json((tv,)))

    def test_repr_hides_airplay_credentials(self):
        tv = TvConfig("living-room", "Living Room", "192.0.2.10", "id-lr", "cred-lr",
                      airplay_credentials=self.AIRPLAY)
        self.assertNotIn(self.AIRPLAY, repr(tv))


class ParseClientsTests(unittest.TestCase):
    def test_accepts_addresses_and_cidrs_in_order(self):
        self.assertEqual(
            parse_clients(["10.20.30.125", "10.20.30.0/24", "192.168.1.5/32"]),
            ("10.20.30.125", "10.20.30.0/24", "192.168.1.5/32"),
        )
        self.assertEqual(parse_clients([]), ())

    def test_limit_is_32_entries(self):
        self.assertEqual(len(parse_clients([f"10.0.0.{i}" for i in range(1, 33)])), 32)
        with self.assertRaises(ConfigError):
            parse_clients([f"10.0.0.{i}" for i in range(1, 34)])

    def test_rejects_non_list(self):
        for value in ("10.0.0.1", None, ("10.0.0.1",)):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError):
                    parse_clients(value)

    def test_rejects_bad_entries(self):
        for entry in (10, None, "10.0.0.1/24", "127.0.0.1", "169.254.1.1", "224.0.0.1",
                      "0.0.0.0/0", "abc", "10.0.0.1 "):
            with self.subTest(entry=entry):
                with self.assertRaises(ConfigError) as ctx:
                    parse_clients([entry])
                self.assertEqual(str(ctx.exception),
                                 "clients must be IPv4 addresses or CIDR ranges")

    def test_rejects_duplicates_after_normalising(self):
        with self.assertRaises(ConfigError):
            parse_clients(["10.0.0.0/8", "10.0.0.0/8"])
        with self.assertRaises(ConfigError):
            parse_clients(["10.0.0.1", "10.0.0.1"])


class ParseNetworksTests(unittest.TestCase):
    def test_address_becomes_its_slash_24(self):
        self.assertEqual(parse_networks(["192.168.1.20", "10.9.8.7"]),
                         ("192.168.1.0/24", "10.9.8.0/24"))

    def test_exact_slash_24_is_kept(self):
        self.assertEqual(parse_networks(["192.168.1.0/24", "172.16.5.0/24"]),
                         ("192.168.1.0/24", "172.16.5.0/24"))

    def test_other_prefixes_are_refused(self):
        for entry in ("192.168.0.0/23", "192.168.1.0/25", "192.168.1.1/32", "10.0.0.0/8"):
            with self.subTest(entry=entry):
                with self.assertRaises(ConfigError) as ctx:
                    parse_networks([entry])
                self.assertEqual(str(ctx.exception),
                                 "networks must be private IPv4 addresses or /24 ranges")

    def test_host_bits_set_in_a_range_are_refused(self):
        with self.assertRaises(ConfigError):
            parse_networks(["192.168.1.1/24"])

    def test_only_the_three_private_ranges_are_accepted(self):
        for entry in ("8.8.8.8", "127.0.0.1", "169.254.1.1", "172.32.0.1", "192.0.2.1",
                      "100.64.0.1", "0.0.0.0", "224.0.0.1"):
            with self.subTest(entry=entry):
                with self.assertRaises(ConfigError):
                    parse_networks([entry])

    def test_non_strings_and_ipv6_are_refused(self):
        for entry in (10, None, ["192.168.1.1"], "::1", "fd00::1", "abc", "192.168.1.1 "):
            with self.subTest(entry=entry):
                with self.assertRaises(ConfigError):
                    parse_networks([entry])

    def test_must_be_a_list_of_at_most_four(self):
        for value in ("192.168.1.1", None, ("192.168.1.1",)):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError):
                    parse_networks(value)
        with self.assertRaises(ConfigError):
            parse_networks([f"192.168.{i}.1" for i in range(5)])
        self.assertEqual(len(parse_networks([f"192.168.{i}.1" for i in range(4)])), 4)

    def test_duplicates_after_normalising_collapse_in_order(self):
        self.assertEqual(
            parse_networks(["192.168.2.1", "10.0.0.5", "192.168.2.0/24", "192.168.2.9"]),
            ("192.168.2.0/24", "10.0.0.0/24"))
        self.assertEqual(parse_networks([]), ())


class NetworkOfTests(unittest.TestCase):
    def test_private_address_gives_its_slash_24(self):
        self.assertEqual(network_of("192.168.1.20"), "192.168.1.0/24")
        self.assertEqual(network_of("10.20.30.125"), "10.20.30.0/24")

    def test_anything_else_gives_none_without_raising(self):
        for host in ("8.8.8.8", "172.32.0.1", "192.168.1.0/24", "::1", "", "not an address"):
            with self.subTest(host=host):
                self.assertIsNone(network_of(host))


class RokuTests(ConfigTestCase):
    ROKU = {"id": "den", "name": "Den", "host": "192.0.2.50", "kind": "roku"}
    KEYED = {**ROKU, "airplay_credentials": CREDS}

    def test_round_trip_without_credentials_writes_no_airplay_key(self):
        text = tvs_to_json(parse_tvs(json.dumps([self.ROKU])))
        self.assertEqual(json.loads(text), [self.ROKU])
        (tv,) = parse_tvs(text)
        self.assertEqual((tv.kind, tv.identifier, tv.credentials, tv.airplay_credentials), ("roku", "", "", None))
        self.assertTrue(needs_airplay(tv))

    def test_round_trip_with_credentials(self):
        text = tvs_to_json(parse_tvs(json.dumps([self.KEYED])))
        self.assertEqual(json.loads(text), [self.KEYED])
        (tv,) = parse_tvs(text)
        self.assertEqual(tv.airplay_credentials, CREDS)
        self.assertFalse(needs_airplay(tv))

    def test_identifier_credentials_or_companion_port_are_refused(self):
        for extra in ({"identifier": "fake-id-3"}, {"credentials": "fake-creds-3"}, {"companion_port": 49153}):
            with self.subTest(extra=list(extra)):
                with self.assertRaises(ConfigError) as ctx:
                    parse_tvs(json.dumps([{**self.ROKU, **extra}]))
                self.assertEqual(str(ctx.exception),
                                 "TV 1: fields must be id, name, host, kind and optionally airplay_credentials")

    def test_empty_airplay_credentials_are_refused(self):
        for value in ("", "   ", None, 12):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as ctx:
                    parse_tvs(json.dumps([{**self.ROKU, "airplay_credentials": value}]))
                self.assertEqual(str(ctx.exception), "TV 1: airplay_credentials must be a non-empty string")

    def test_credentials_stay_out_of_repr_and_errors(self):
        (tv,) = parse_tvs(json.dumps([self.KEYED]))
        self.assertNotIn(CREDS, repr(tv))
        with self.assertRaises(ConfigError) as ctx:
            parse_tvs(json.dumps([{**self.KEYED, "credentials": CREDS}]))
        self.assertNotIn(CREDS, str(ctx.exception))

    def test_older_kinds_write_the_same_text_as_before(self):
        tvs = [TV_A, {"id": "den", "name": "Den", "host": "192.0.2.40", "kind": "chromecast"},
               {"id": "hall", "name": "Hall", "host": "192.0.2.41", "kind": "firetv"}]
        expected = [TV_A, {"id": "den", "name": "Den", "host": "192.0.2.40", "kind": "chromecast"},
                    {"id": "hall", "name": "Hall", "host": "192.0.2.41", "kind": "firetv"}]
        text = tvs_to_json(parse_tvs(json.dumps(tvs)))
        self.assertEqual(text, json.dumps(expected, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    unittest.main()
