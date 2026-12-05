"""Config hardening: permissions, token precedence, redaction."""

import json
import os
import tempfile
import unittest
from unittest import mock

from nmem_backup import config as cfgmod
from nmem_backup import logutil


class PermissionsTest(unittest.TestCase):
    def test_write_private_creates_0600(self):
        path = os.path.join(tempfile.mkdtemp(), "sub", "secret.json")
        cfgmod.write_private(path, '{"a":1}')
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_enforce_private_rejects_world_readable(self):
        path = os.path.join(tempfile.mkdtemp(), "config.json")
        open(path, "w").write("{}")
        os.chmod(path, 0o644)
        with self.assertRaises(cfgmod.ConfigError):
            cfgmod.enforce_private(path)

    def test_enforce_private_can_fix(self):
        path = os.path.join(tempfile.mkdtemp(), "config.json")
        open(path, "w").write("{}")
        os.chmod(path, 0o644)
        cfgmod.enforce_private(path, fix=True)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)


class TokenResolutionTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "config.json")
        self.addCleanup(mock.patch.dict(os.environ, {}, clear=False).stop)
        os.environ.pop("OSTORE_TOKEN", None)

    def _load(self):
        return cfgmod.load(self.path)

    def test_env_wins_over_file(self):
        cfgmod.write_private(self.path, json.dumps({"token": "file-token-123"}))
        os.environ["OSTORE_TOKEN"] = "env-token-123"
        cfg = self._load()
        self.assertEqual(cfg.token, "env-token-123")
        self.assertEqual(cfg.token_source, "env:OSTORE_TOKEN")

    def test_keychain_used_when_no_env(self):
        cfgmod.write_private(self.path, json.dumps({"token": "file-token-123"}))
        os.environ.pop("OSTORE_TOKEN", None)
        with mock.patch.object(cfgmod, "keychain_get", return_value="kc-token-123"):
            cfg = self._load()
        self.assertEqual(cfg.token, "kc-token-123")
        self.assertTrue(cfg.token_source.startswith("keychain:"))

    def test_file_fallback_and_missing_token(self):
        cfgmod.write_private(self.path, json.dumps({"token": "file-token-123"}))
        with mock.patch.object(cfgmod, "keychain_get", return_value=None):
            cfg = self._load()
        self.assertEqual(cfg.token, "file-token-123")
        os.unlink(self.path)
        with mock.patch.object(cfgmod, "keychain_get", return_value=None):
            with self.assertRaises(cfgmod.ConfigError):
                self._load()

    def test_secret_never_in_public_summary(self):
        cfgmod.write_private(self.path, json.dumps(
            {"token": "file-token-123", "restore_token": "ro-token-123"}))
        with mock.patch.object(cfgmod, "keychain_get", return_value=None):
            cfg = cfgmod.load(self.path, which=("token", "restore_token"))
        summary = json.dumps(cfg.public_summary())
        self.assertNotIn("file-token-123", summary)
        self.assertNotIn("ro-token-123", summary)

    def test_unknown_keys_warn(self):
        cfgmod.write_private(self.path, json.dumps({"token": "t" * 12,
                                                    "nonsense": True}))
        with mock.patch.object(cfgmod, "keychain_get", return_value=None):
            cfg = cfgmod.load(self.path)
        self.assertTrue(any("nonsense" in w for w in cfg.warnings))

    def test_defaults_present(self):
        cfgmod.write_private(self.path, json.dumps({"token": "t" * 12}))
        with mock.patch.object(cfgmod, "keychain_get", return_value=None):
            cfg = cfgmod.load(self.path)
        self.assertEqual(cfg.base_days, 7)
        self.assertTrue(cfg.precheck)


class RedactionTest(unittest.TestCase):
    def tearDown(self):
        logutil._SECRETS.clear()

    def test_registered_secret_is_scrubbed(self):
        logutil.register_secret("supersecrettoken")
        self.assertNotIn("supersecrettoken",
                         logutil.redact("auth supersecrettoken failed"))

    def test_patterns_catch_common_leaks(self):
        cases = [
            "Authorization: Bearer abcdef1234567890",
            "GET /api/list?path=x&token=deadbeefdeadbeef",
            '{"token": "abcdef1234567890"}',
            "ost_ABCDEFGHIJKLMNOPQRST",
            "c" * 64,
        ]
        for text in cases:
            out = logutil.redact(text)
            self.assertIn("<redacted>", out, text)
            self.assertNotIn("deadbeefdeadbeef", out)
            self.assertNotIn("ost_", out)

    def test_plain_text_is_untouched(self):
        text = "DIFF +3/-1 records payload=8123B"
        self.assertEqual(logutil.redact(text), text)


if __name__ == "__main__":
    unittest.main()
