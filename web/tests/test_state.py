import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from beamos_web.auth import hash_password
from beamos_web import state as state_module
from beamos_web.config import ConfigError, TvConfig, parse_tvs, tvs_to_json
from beamos_web.state import (
    CAST_FILE,
    CLIENTS_FILE,
    GITHUB_FILE,
    NETWORKS_FILE,
    PASSWORD_FILE,
    TV_IDS_FILE,
    TVS_FILE,
    SavedState,
    StateUnavailable,
)

TV_LR = TvConfig("living-room", "Living Room", "192.0.2.10", "id-lr", "cred-lr")
TV_OF = TvConfig("office", "Office", "192.0.2.11", "id-of", "cred-of", 49153)
TVS = (TV_LR,)
HASH = hash_password("correct horse battery")
OTHER_HASH = hash_password("another long password")
CAST = ("living-room", "stream-1")
TV_AP = TvConfig("kitchen", "Kitchen", "192.0.2.12", "id-k", "cred-k", 49154, "appletv", "air-k")
CC_DEN = TvConfig("den", "Den", "192.0.2.20", "", "", kind="chromecast")
CC_HALL = TvConfig("hall", "Hall", "192.0.2.21", "", "", kind="chromecast")


class GitHubStateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_save_round_trips_privately_and_none_forgets(self):
        state_dir = self.dir / "state"
        state_dir.mkdir()
        state = SavedState(str(state_dir), HASH, TVS)
        self.assertIsNone(state.github)
        state.save_github({"token": "ghu_fake_access_1", "login": "octo"})
        self.assertEqual(state.github, {"token": "ghu_fake_access_1", "login": "octo"})
        self.assertEqual(stat.S_IMODE(os.stat(state_dir / GITHUB_FILE).st_mode), 0o600)
        self.assertEqual(SavedState(str(state_dir), HASH, TVS).github, {"token": "ghu_fake_access_1", "login": "octo"})

        state.save_github(None)
        self.assertIsNone(state.github)
        self.assertFalse((state_dir / GITHUB_FILE).exists())
        state.save_github(None)  # forgetting twice is fine
        self.assertIsNone(SavedState(str(state_dir), HASH, TVS).github)

    def test_damaged_file_counts_as_signed_out(self):
        state_dir = self.dir / "state"
        state_dir.mkdir()
        (state_dir / GITHUB_FILE).write_text('["not", "an", "object"]', encoding="utf-8")
        self.assertIsNone(SavedState(str(state_dir), HASH, TVS).github)

    def test_failed_write_keeps_the_old_value_and_raises(self):
        state_dir = self.dir / "state"
        state_dir.mkdir()
        state = SavedState(str(state_dir), HASH, TVS)
        state.save_github({"login": "octo"})
        with mock.patch.object(state_module, "write_private", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                state.save_github({"login": "other"})
        self.assertEqual(state.github, {"login": "octo"})

    def test_no_directory_cannot_save(self):
        state = SavedState(None, HASH, TVS)
        self.assertIsNone(state.github)
        with self.assertRaises(StateUnavailable):
            state.save_github({"login": "octo"})


class SavedStateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def state_dir(self, name="state"):
        path = self.dir / name
        path.mkdir()
        return path

    @staticmethod
    def mode(path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def test_no_directory_keeps_values_but_cannot_save(self):
        state = SavedState(None, HASH, TVS)
        self.assertFalse(state.can_save)
        self.assertEqual(state.password_hash, HASH)
        self.assertEqual(state.tvs, TVS)
        with self.assertRaises(StateUnavailable):
            state.save_password_hash(OTHER_HASH)
        with self.assertRaises(StateUnavailable):
            state.save_tvs((TV_OF,))
        self.assertEqual(state.password_hash, HASH)

    def test_seeds_both_files_privately_and_round_trips(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, (TV_LR, TV_OF))
        self.assertTrue(state.can_save)
        self.assertEqual(self.mode(state_dir / PASSWORD_FILE), 0o600)
        self.assertEqual(self.mode(state_dir / TVS_FILE), 0o600)
        self.assertEqual((state_dir / PASSWORD_FILE).read_text(encoding="utf-8"), HASH + "\n")
        self.assertEqual((state_dir / TVS_FILE).read_text(encoding="utf-8"),
                         tvs_to_json((TV_LR, TV_OF)))

        again = SavedState(str(state_dir), OTHER_HASH, (TV_OF,))
        self.assertEqual(again.password_hash, HASH)
        self.assertEqual(again.tvs, (TV_LR, TV_OF))

    def test_existing_files_win_over_given_values(self):
        state_dir = self.state_dir()
        SavedState(str(state_dir), HASH, TVS)
        state = SavedState(str(state_dir), OTHER_HASH, (TV_OF,))
        self.assertEqual(state.password_hash, HASH)
        self.assertEqual(state.tvs, TVS)

    def test_invalid_file_content_error_hides_content(self):
        state_dir = self.state_dir()
        (state_dir / PASSWORD_FILE).write_text("PASSWORD-SHOULD-NOT-APPEAR\n", encoding="utf-8")
        with self.assertRaises(ConfigError) as ctx:
            SavedState(str(state_dir), HASH, TVS)
        self.assertIn(PASSWORD_FILE, str(ctx.exception))
        self.assertNotIn("PASSWORD-SHOULD-NOT-APPEAR", str(ctx.exception))

        (state_dir / PASSWORD_FILE).write_text(HASH + "\n", encoding="utf-8")
        (state_dir / TVS_FILE).write_text("[CREDS-SHOULD-NOT-APPEAR", encoding="utf-8")
        with self.assertRaises(ConfigError) as ctx:
            SavedState(str(state_dir), HASH, TVS)
        self.assertIn("tvs.json in BEAMOS_WEB_STATE_DIR", str(ctx.exception))
        self.assertNotIn("CREDS-SHOULD-NOT-APPEAR", str(ctx.exception))

    def test_missing_directory_is_config_error(self):
        with self.assertRaises(ConfigError) as ctx:
            SavedState(str(self.dir / "absent"), HASH, TVS)
        self.assertIn("BEAMOS_WEB_STATE_DIR", str(ctx.exception))

    def test_save_replaces_file_atomically(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, TVS)
        state.save_password_hash(OTHER_HASH)
        state.save_tvs((TV_OF,))
        self.assertEqual(state.password_hash, OTHER_HASH)
        self.assertEqual(state.tvs, (TV_OF,))
        self.assertEqual((state_dir / PASSWORD_FILE).read_text(encoding="utf-8"), OTHER_HASH + "\n")
        self.assertEqual(SavedState(str(state_dir), HASH, TVS).tvs, (TV_OF,))
        self.assertEqual(sorted(os.listdir(state_dir)), sorted([PASSWORD_FILE, TVS_FILE]))
        self.assertEqual(self.mode(state_dir / PASSWORD_FILE), 0o600)
        self.assertEqual(self.mode(state_dir / TVS_FILE), 0o600)

    def test_failed_write_changes_nothing(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, TVS)
        before = {name: (state_dir / name).read_text(encoding="utf-8")
                  for name in (PASSWORD_FILE, TVS_FILE)}
        with mock.patch("beamos_web.state.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                state.save_password_hash(OTHER_HASH)
            with self.assertRaises(OSError):
                state.save_tvs((TV_OF,))
        self.assertEqual(state.password_hash, HASH)
        self.assertEqual(state.tvs, TVS)
        for name, text in before.items():
            self.assertEqual((state_dir / name).read_text(encoding="utf-8"), text)
        self.assertEqual(sorted(os.listdir(state_dir)), sorted([PASSWORD_FILE, TVS_FILE]))

    def test_invalid_tvs_are_refused_and_change_nothing(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, (TV_LR,))
        duplicate_host = TvConfig("office", "Office", TV_LR.host, "id-of", "cred-of")
        with self.assertRaises(ConfigError) as ctx:
            state.save_tvs((TV_LR, duplicate_host))
        self.assertNotIn("cred-", str(ctx.exception))
        self.assertEqual(state.tvs, (TV_LR,))
        self.assertEqual((state_dir / TVS_FILE).read_text(encoding="utf-8"), tvs_to_json((TV_LR,)))
        self.assertEqual(sorted(os.listdir(state_dir)), sorted([PASSWORD_FILE, TVS_FILE]))

    def test_clients_setting_defaults_and_is_not_created(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, TVS)
        self.assertEqual(state.clients_setting, (False, ()))
        self.assertFalse((state_dir / CLIENTS_FILE).exists())

    def test_clients_setting_round_trips_privately(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, TVS)
        state.save_clients_setting(True, ["10.20.30.125", "10.20.30.0/24"])
        expected = (True, ("10.20.30.125", "10.20.30.0/24"))
        self.assertEqual(state.clients_setting, expected)
        self.assertEqual(SavedState(str(state_dir), HASH, TVS).clients_setting, expected)
        self.assertEqual(self.mode(state_dir / CLIENTS_FILE), 0o600)
        self.assertEqual(json.loads((state_dir / CLIENTS_FILE).read_text(encoding="utf-8")),
                         {"restrict": True, "clients": ["10.20.30.125", "10.20.30.0/24"]})

    def test_clients_setting_refuses_bad_input_and_keeps_file(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, TVS)
        state.save_clients_setting(True, ["10.20.30.0/24"])
        before = (state_dir / CLIENTS_FILE).read_text(encoding="utf-8")
        bad = ((False, ["127.0.0.1"]), (True, ["10.0.0.1/24"]), ("yes", []), (True, "10.0.0.1"))
        for restrict, clients in bad:
            with self.subTest(restrict=restrict, clients=clients):
                with self.assertRaises(ConfigError):
                    state.save_clients_setting(restrict, clients)
        self.assertEqual((state_dir / CLIENTS_FILE).read_text(encoding="utf-8"), before)
        self.assertEqual(state.clients_setting, (True, ("10.20.30.0/24",)))

    def test_clients_setting_needs_state_dir(self):
        state = SavedState(None, HASH, TVS)
        with self.assertRaises(StateUnavailable):
            state.save_clients_setting(False, [])

    def test_malformed_clients_file_fails_startup(self):
        state_dir = self.state_dir()
        SavedState(str(state_dir), HASH, TVS)
        bad = ('{not json', '{"restrict": "yes", "clients": []}', '{"restrict": true}',
               '{"restrict": false, "clients": ["127.0.0.1"]}')
        for text in bad:
            with self.subTest(text=text):
                (state_dir / CLIENTS_FILE).write_text(text, encoding="utf-8")
                with self.assertRaises(ConfigError) as ctx:
                    SavedState(str(state_dir), HASH, TVS)
                self.assertIn("clients.json in BEAMOS_WEB_STATE_DIR", str(ctx.exception))
                self.assertNotIn("127.0.0.1", str(ctx.exception))

    def test_todays_tvs_file_loads_and_saves_identical_bytes(self):
        state_dir = self.state_dir()
        text = ('[\n  {\n    "id": "living-room",\n    "name": "Living Room",\n'
                '    "host": "192.0.2.10",\n    "identifier": "id-lr",\n'
                '    "credentials": "cred-lr",\n    "companion_port": 49153\n  }\n]\n')
        (state_dir / TVS_FILE).write_text(text, encoding="utf-8")
        state = SavedState(str(state_dir), HASH, TVS)
        self.assertEqual(state.tvs[0].companion_port, 49153)
        self.assertEqual(state.tvs[0].kind, "appletv")
        state.save_tvs(state.tvs)
        self.assertEqual((state_dir / TVS_FILE).read_text(encoding="utf-8"), text)

    def test_networks_default_to_empty_and_round_trip_privately(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, TVS)
        self.assertEqual(state.networks, ())
        self.assertFalse((state_dir / NETWORKS_FILE).exists())
        state.save_networks(["192.168.1.20", "10.20.30.0/24"])
        self.assertEqual(state.networks, ("192.168.1.0/24", "10.20.30.0/24"))
        again = SavedState(str(state_dir), HASH, TVS)
        self.assertEqual(again.networks, ("192.168.1.0/24", "10.20.30.0/24"))
        self.assertEqual(self.mode(state_dir / NETWORKS_FILE), 0o600)
        self.assertEqual(json.loads((state_dir / NETWORKS_FILE).read_text(encoding="utf-8")),
                         {"networks": ["192.168.1.0/24", "10.20.30.0/24"]})

    def test_networks_refuse_bad_input_and_need_a_state_dir(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, TVS)
        state.save_networks(["192.168.1.0/24"])
        with self.assertRaises(ConfigError):
            state.save_networks(["8.8.8.8"])
        self.assertEqual(state.networks, ("192.168.1.0/24",))
        with self.assertRaises(StateUnavailable):
            SavedState(None, HASH, TVS).save_networks(["192.168.1.0/24"])

    def test_damaged_networks_file_is_empty_and_startup_works(self):
        state_dir = self.state_dir()
        SavedState(str(state_dir), HASH, TVS)
        bad = ('{not json', '[]', '{"networks": "192.168.1.1"}', '{"networks": ["8.8.8.8"]}',
               '{"networks": [], "x": 1}')
        for text in bad:
            with self.subTest(text=text):
                (state_dir / NETWORKS_FILE).write_text(text, encoding="utf-8")
                with self.assertLogs("beamos_web", "WARNING") as logs:
                    state = SavedState(str(state_dir), HASH, TVS)
                self.assertEqual(state.networks, ())
                self.assertEqual(state.tvs, TVS)
                self.assertEqual(logs.output, [f"WARNING:beamos_web:{NETWORKS_FILE} is "
                                               "unreadable or damaged, ignoring it"])

    def test_unreadable_networks_file_is_empty(self):
        state_dir = self.state_dir()
        (state_dir / NETWORKS_FILE).write_bytes(b"\xff\xfe\x00")
        with self.assertLogs("beamos_web", "WARNING"):
            self.assertEqual(SavedState(str(state_dir), HASH, TVS).networks, ())

    def test_device_id_is_saved_and_reloaded(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, (CC_DEN,))
        self.assertIsNone(state.device_id(CC_DEN))
        state.set_device_id("den", CC_DEN.host, "dev-den")
        self.assertEqual(state.device_id(CC_DEN), "dev-den")
        self.assertEqual(SavedState(str(state_dir), HASH, (CC_DEN,)).device_id(CC_DEN), "dev-den")
        self.assertEqual(self.mode(state_dir / TV_IDS_FILE), 0o600)
        self.assertEqual(json.loads((state_dir / TV_IDS_FILE).read_text(encoding="utf-8")),
                         {"den": {"host": CC_DEN.host, "id": "dev-den"}})
        self.assertEqual((state_dir / TVS_FILE).read_text(encoding="utf-8"),
                         tvs_to_json((CC_DEN,)))

    def test_device_id_does_not_count_when_the_host_differs(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, (CC_DEN,))
        state.set_device_id("den", CC_DEN.host, "dev-den")
        moved = TvConfig("den", "Den", "192.0.2.99", "", "", kind="chromecast")
        self.assertIsNone(state.device_id(moved))
        self.assertIsNone(SavedState(str(state_dir), HASH, (moved,)).device_id(moved))

    def test_set_device_id_ignores_unknown_tv_host_and_taken_ids(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, (CC_DEN, CC_HALL))
        state.set_device_id("den", "192.0.2.99", "dev-x")
        state.set_device_id("nobody", CC_DEN.host, "dev-y")
        self.assertFalse((state_dir / TV_IDS_FILE).exists())
        state.set_device_id("den", CC_DEN.host, "dev-den")
        state.set_device_id("hall", CC_HALL.host, "dev-den")
        self.assertIsNone(state.device_id(CC_HALL))
        state.set_device_id("den", CC_DEN.host, "dev-den")  # unchanged: nothing to write
        self.assertEqual(state.device_id(CC_DEN), "dev-den")

    def test_taken_id_counts_only_while_its_owner_has_the_host(self):
        state_dir = self.state_dir()
        (state_dir / TV_IDS_FILE).write_text(
            json.dumps({"den": {"host": "192.0.2.99", "id": "dev-den"}}), encoding="utf-8")
        state = SavedState(str(state_dir), HASH, (CC_DEN, CC_HALL))
        self.assertIsNone(state.device_id(CC_DEN))
        state.set_device_id("hall", CC_HALL.host, "dev-den")
        self.assertEqual(state.device_id(CC_HALL), "dev-den")

    def test_damaged_ids_file_is_empty_and_startup_works(self):
        state_dir = self.state_dir()
        SavedState(str(state_dir), HASH, (CC_DEN,)).set_device_id("den", CC_DEN.host, "dev-den")
        for text in ('{not json', '[]', '"den"'):
            with self.subTest(text=text):
                (state_dir / TV_IDS_FILE).write_text(text, encoding="utf-8")
                with self.assertLogs("beamos_web", "WARNING"):
                    state = SavedState(str(state_dir), HASH, (CC_DEN,))
                self.assertIsNone(state.device_id(CC_DEN))
                self.assertEqual(state.tvs, (CC_DEN,))

    def test_deeply_nested_ids_file_does_not_stop_startup(self):
        state_dir = self.state_dir()
        (state_dir / TV_IDS_FILE).write_text("[" * 200000, encoding="utf-8")
        with self.assertLogs("beamos_web", "WARNING"):
            state = SavedState(str(state_dir), HASH, (CC_DEN,))
        self.assertIsNone(state.device_id(CC_DEN))

    def test_damaged_ids_entries_are_dropped_one_by_one(self):
        state_dir = self.state_dir()
        SavedState(str(state_dir), HASH, (CC_DEN, CC_HALL))
        data = {"den": {"host": CC_DEN.host, "id": "dev-den"},
                "hall": {"host": CC_HALL.host, "id": ""},
                "kitchen": "dev-k",
                "bedroom": {"host": CC_HALL.host, "id": "x" * 81},
                "office": {"host": CC_HALL.host, "id": "dev-of" * 3}}
        (state_dir / TV_IDS_FILE).write_text(json.dumps(data), encoding="utf-8")
        with self.assertLogs("beamos_web", "WARNING"):
            state = SavedState(str(state_dir), HASH, (CC_DEN, CC_HALL))
        self.assertEqual(state.device_id(CC_DEN), "dev-den")
        self.assertIsNone(state.device_id(CC_HALL))

    def test_removing_a_tv_removes_its_id_from_the_file(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, (CC_DEN, CC_HALL))
        state.set_device_id("den", CC_DEN.host, "dev-den")
        state.set_device_id("hall", CC_HALL.host, "dev-hall")
        state.save_tvs((CC_HALL,))
        self.assertIsNone(state.device_id(CC_DEN))
        self.assertEqual(json.loads((state_dir / TV_IDS_FILE).read_text(encoding="utf-8")),
                         {"hall": {"host": CC_HALL.host, "id": "dev-hall"}})

    def test_save_tvs_with_unchanged_hosts_keeps_ids_and_file(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, (CC_DEN,))
        state.set_device_id("den", CC_DEN.host, "dev-den")
        before = (state_dir / TV_IDS_FILE).read_text(encoding="utf-8")
        renamed = TvConfig("den", "Den room", CC_DEN.host, "", "", kind="chromecast")
        with mock.patch("beamos_web.state.write_private", wraps=state_module.write_private) as wp:
            state.save_tvs((renamed,))
        self.assertEqual([call.args[0].name for call in wp.call_args_list], [TVS_FILE])
        self.assertEqual(state.device_id(renamed), "dev-den")
        self.assertEqual((state_dir / TV_IDS_FILE).read_text(encoding="utf-8"), before)

    def test_move_tvs_swap_keeps_both_ids_and_other_fields(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, (TV_AP, CC_DEN, CC_HALL))
        state.set_device_id("den", CC_DEN.host, "dev-den")
        state.set_device_id("hall", CC_HALL.host, "dev-hall")
        state.move_tvs({"den": CC_HALL.host, "hall": CC_DEN.host})
        den, hall = state.tvs[1], state.tvs[2]
        self.assertEqual((den.id, den.host, den.name, den.kind),
                         ("den", CC_HALL.host, "Den", "chromecast"))
        self.assertEqual((hall.id, hall.host), ("hall", CC_DEN.host))
        self.assertEqual(state.device_id(den), "dev-den")
        self.assertEqual(state.device_id(hall), "dev-hall")
        again = SavedState(str(state_dir), HASH, (TV_AP, CC_DEN, CC_HALL))
        self.assertEqual(again.device_id(again.tvs[1]), "dev-den")
        self.assertEqual(again.device_id(again.tvs[2]), "dev-hall")

    def test_move_tvs_keeps_apple_tv_fields_and_the_id_it_already_had(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, (TV_AP, CC_DEN))
        state.set_device_id("kitchen", TV_AP.host, "dev-k")
        state.move_tvs({"kitchen": "192.0.2.40"})
        self.assertEqual(state.tvs[0], TvConfig("kitchen", "Kitchen", "192.0.2.40", "id-k",
                                                "cred-k", 49154, "appletv", "air-k"))
        self.assertEqual(state.device_id(state.tvs[0]), "dev-k")

    def test_move_tvs_writes_tvs_file_before_ids_file(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, (CC_DEN,))
        state.set_device_id("den", CC_DEN.host, "dev-den")
        real = state_module.write_private
        with mock.patch("beamos_web.state.write_private", side_effect=real) as wp:
            state.move_tvs({"den": "192.0.2.30"})
        self.assertEqual([call.args[0].name for call in wp.call_args_list],
                         [TVS_FILE, TV_IDS_FILE])
        self.assertEqual(parse_tvs((state_dir / TVS_FILE).read_text(encoding="utf-8")),
                         (TvConfig("den", "Den", "192.0.2.30", "", "", kind="chromecast"),))

    def test_failed_ids_write_is_logged_and_tvs_is_right(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, (CC_DEN, CC_HALL))
        real = state_module.write_private

        def fail_ids(path, text):
            if path.name == TV_IDS_FILE:
                raise OSError("disk full")
            real(path, text)

        with mock.patch("beamos_web.state.write_private", side_effect=fail_ids):
            with self.assertLogs("beamos_web", "WARNING") as logs:
                state.set_device_id("den", CC_DEN.host, "dev-den")
                state.move_tvs({"den": "192.0.2.30"})
                state.save_tvs((CC_HALL,))
        self.assertEqual(logs.output, ["WARNING:beamos_web:tv ids not saved"] * 3)
        self.assertEqual(state.tvs, (CC_HALL,))
        self.assertEqual(SavedState(str(state_dir), HASH, (CC_HALL,)).tvs, (CC_HALL,))

    def test_failed_ids_write_keeps_the_in_memory_id(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, (CC_DEN,))
        with mock.patch("beamos_web.state.write_private", side_effect=OSError("disk full")):
            with self.assertLogs("beamos_web", "WARNING"):
                state.set_device_id("den", CC_DEN.host, "dev-den")
        self.assertEqual(state.device_id(CC_DEN), "dev-den")
        self.assertFalse((state_dir / TV_IDS_FILE).exists())

    def test_move_to_a_duplicate_host_is_refused_and_changes_nothing(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, (CC_DEN, CC_HALL))
        state.set_device_id("den", CC_DEN.host, "dev-den")
        before = {name: (state_dir / name).read_text(encoding="utf-8")
                  for name in (TVS_FILE, TV_IDS_FILE)}
        with self.assertRaises(ConfigError):
            state.move_tvs({"den": CC_HALL.host})
        self.assertEqual(state.tvs, (CC_DEN, CC_HALL))
        self.assertEqual(state.device_id(CC_DEN), "dev-den")
        for name, text in before.items():
            self.assertEqual((state_dir / name).read_text(encoding="utf-8"), text)

    def test_move_tvs_needs_a_state_dir(self):
        with self.assertRaises(StateUnavailable):
            SavedState(None, HASH, (CC_DEN,)).move_tvs({"den": "192.0.2.30"})

    def test_set_device_id_without_state_dir_is_a_no_op(self):
        state = SavedState(None, HASH, (CC_DEN,))
        state.set_device_id("den", CC_DEN.host, "dev-den")
        self.assertIsNone(state.device_id(CC_DEN))


    def test_save_writes_private_file_and_reloads(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, TVS)
        self.assertIsNone(state.saved_cast)
        state.save_cast(CAST)
        self.assertEqual(state.saved_cast, CAST)
        path = state_dir / CAST_FILE
        self.assertEqual(self.mode(path), 0o600)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                         {"tvId": "living-room", "streamId": "stream-1"})
        self.assertEqual(SavedState(str(state_dir), HASH, TVS).saved_cast, CAST)

    def test_save_none_removes_file(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, TVS)
        state.save_cast(CAST)
        state.save_cast(None)
        self.assertIsNone(state.saved_cast)
        self.assertFalse((state_dir / CAST_FILE).exists())
        state.save_cast(None)  # already gone: still fine
        self.assertIsNone(SavedState(str(state_dir), HASH, TVS).saved_cast)

    def test_malformed_cast_file_gives_none_and_startup_works(self):
        state_dir = self.state_dir()
        SavedState(str(state_dir), HASH, TVS)
        bad = ('{not json', '[]', '{"tvId": "a"}', '{"tvId": "a", "streamId": "b", "x": 1}',
               '{"tvId": "", "streamId": "b"}', '{"tvId": 1, "streamId": "b"}',
               '{"tvId": "a", "streamId": null}')
        for text in bad:
            with self.subTest(text=text):
                (state_dir / CAST_FILE).write_text(text, encoding="utf-8")
                state = SavedState(str(state_dir), HASH, TVS)
                self.assertIsNone(state.saved_cast)
                self.assertEqual(state.tvs, TVS)

    def test_unreadable_cast_file_gives_none(self):
        state_dir = self.state_dir()
        (state_dir / CAST_FILE).write_bytes(b"\xff\xfe\x00")
        self.assertIsNone(SavedState(str(state_dir), HASH, TVS).saved_cast)

    def test_no_state_dir_is_a_no_op(self):
        state = SavedState(None, HASH, TVS)
        state.save_cast(CAST)
        self.assertIsNone(state.saved_cast)
        state.save_cast(None)
        self.assertIsNone(state.saved_cast)

    def test_write_failure_is_logged_not_raised(self):
        state_dir = self.state_dir()
        state = SavedState(str(state_dir), HASH, TVS)
        with mock.patch("beamos_web.state.write_private", side_effect=OSError("disk full")):
            with self.assertLogs("beamos_web", "WARNING") as logs:
                state.save_cast(CAST)
        self.assertEqual(logs.output, ["WARNING:beamos_web:cast state not saved"])
        self.assertIsNone(state.saved_cast)
        self.assertFalse((state_dir / CAST_FILE).exists())

    def test_old_tvs_file_without_airplay_credentials_loads(self):
        state_dir = self.state_dir()
        (state_dir / TVS_FILE).write_text(tvs_to_json((TV_LR,)), encoding="utf-8")
        state = SavedState(str(state_dir), HASH, TVS)
        self.assertEqual(state.tvs, (TV_LR,))
        self.assertIsNone(state.tvs[0].airplay_credentials)


if __name__ == "__main__":
    unittest.main()
