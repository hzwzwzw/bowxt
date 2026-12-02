from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bowxt.cli import main
from bowxt.database_config import configure_database, validate_database_config


def example_config():
    # Synthetic test vectors, never production credentials.
    return {"account_root": "/nonexistent-bowxt-test/account", "keys": {"AB" * 16: "CD" * 32},
            "image_key_hex": "EF" * 16, "image_xor_key": 136}


class DatabaseConfigTests(unittest.TestCase):
    def test_validate_normalizes_hex_and_allows_missing_image_keys(self):
        config = example_config()
        validated = validate_database_config(config)
        self.assertEqual(validated["keys"], {"ab" * 16: "cd" * 32})
        self.assertEqual(validated["image_key_hex"], "ef" * 16)
        del config["image_key_hex"], config["image_xor_key"]
        self.assertIsNone(validate_database_config(config)["image_key_hex"])

    def test_validation_rejects_malformed_fields_without_exposing_values(self):
        cases = [{"account_root": "SENSITIVE"}, {"keys": {}}, {"keys": {"SENSITIVE": "key"}},
                 {"keys": {"ab" * 16: "SENSITIVE"}}, {"image_key_hex": "SENSITIVE"},
                 {"image_xor_key": True}, {"image_xor_key": 256}, {"image_xor_key": -1},
                 {"unknown": "SENSITIVE"}, {"account_root": "/bad\0SENSITIVE"},
                 {"keys": {"ab" * 16: "cd" * 32, "AB" * 16: "ef" * 32}}]
        for changes in cases:
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError) as error:
                    validate_database_config({**example_config(), **changes})
                self.assertNotIn("SENSITIVE", str(error.exception))
        with self.assertRaises(ValueError):
            validate_database_config([])

    def test_install_verifies_private_temporary_file_and_installs_0600(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "private/keys.json"

            def verify(key_file, state_file):
                self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)
                self.assertEqual(key_file.parent.stat().st_mode & 0o777, 0o700)
                self.assertFalse(output.exists())
                self.assertFalse(state_file.exists())
                return 4

            with patch("bowxt.database_config._verify_snapshots", side_effect=verify):
                result = configure_database(io.StringIO(json.dumps(example_config())), output)
            self.assertEqual(result, {"configured": True, "verified_databases": 4,
                                      "image_key_configured": True})
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(output.read_text())["keys"], {"ab" * 16: "cd" * 32})
            self.assertEqual(list(output.parent.iterdir()), [output])

    def test_existing_keys_unchanged_on_failure_and_require_explicit_rotation(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "keys.json"
            output.write_text("previous private content")
            with self.assertRaises(ValueError):
                configure_database(io.StringIO(json.dumps(example_config())), output)
            with patch("bowxt.database_config._verify_snapshots", side_effect=ValueError("SENSITIVE")):
                with self.assertRaises(ValueError) as error:
                    configure_database(io.StringIO(json.dumps(example_config())), output, replace=True)
            self.assertNotIn("SENSITIVE", str(error.exception))
            self.assertEqual(output.read_text(), "previous private content")
            self.assertEqual(list(output.parent.iterdir()), [output])
            with patch("bowxt.database_config._verify_snapshots", return_value=3):
                configure_database(io.StringIO(json.dumps(example_config())), output, replace=True)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)

    def test_symlink_and_wechat_source_directory_are_never_written(self):
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory) / "original"
            original.write_text("original")
            link = Path(directory) / "link"
            link.symlink_to(original)
            with self.assertRaises(ValueError):
                configure_database(io.StringIO(json.dumps(example_config())), link, replace=True)
            config = {**example_config(), "account_root": directory}
            with self.assertRaises(ValueError):
                configure_database(io.StringIO(json.dumps(config)), original, replace=True)
            self.assertEqual(original.read_text(), "original")

    def test_bad_duplicate_or_oversized_json_does_not_create_key_files(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "keys.json"
            for content in ("SENSITIVE", '{"keys":{},"keys":{}}', "x" * (1024 * 1024 + 1)):
                with self.subTest(size=len(content)):
                    with self.assertRaises(ValueError):
                        configure_database(io.StringIO(content), output)
                    self.assertFalse(output.exists())

    def test_cli_failure_never_prints_input_or_internal_exception(self):
        with tempfile.TemporaryDirectory() as directory:
            output, error = io.StringIO(), io.StringIO()
            with patch("sys.stdin", io.StringIO(json.dumps(example_config()))), \
                 patch("bowxt.database_config._verify_snapshots", side_effect=RuntimeError("SENSITIVE")), \
                 redirect_stdout(output), redirect_stderr(error):
                code = main(["database-config", "--output", str(Path(directory) / "keys.json")])
            self.assertEqual(code, 1)
            self.assertNotIn("SENSITIVE", output.getvalue() + error.getvalue())
            self.assertNotIn("cd" * 32, output.getvalue() + error.getvalue())
            self.assertIn("failed", error.getvalue())

    def test_cli_success_only_reports_non_secret_summary(self):
        output, error = io.StringIO(), io.StringIO()
        with patch("sys.stdin", io.StringIO("private input")), \
             patch("bowxt.database_config.configure_database", return_value={"configured": True}), \
             redirect_stdout(output), redirect_stderr(error):
            code = main(["database-config"])
        self.assertEqual(code, 0)
        self.assertNotIn("private input", output.getvalue())
        self.assertEqual(error.getvalue(), "")
