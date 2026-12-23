"""API key storage and installer drive paths."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import screensense.config as C
from installer.drives import DriveInfo


class KeyStorage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "screensense.json"
        patcher = mock.patch.object(C, "CONFIG_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def reload(self, cfg):
        cfg.save()
        return self.path.read_text(), C.Config.load()

    def test_encrypting_removes_the_plaintext_copy(self):
        for pid in ("openai", "anthropic"):
            with self.subTest(pid):
                cfg = C.Config(keys_plaintext={pid: "OLDKEY"})
                if pid == "anthropic":
                    cfg.api_key_plaintext = "OLDKEY"   # config from an early version
                cfg.store_key(pid, "NEWKEY", "pw")
                raw, cfg = self.reload(cfg)
                self.assertNotIn("OLDKEY", raw)
                self.assertNotIn("NEWKEY", raw)
                self.assertNotIn(pid, cfg.keys_plaintext)
                self.assertEqual(
                    C.decrypt_api_key(cfg.keys_encrypted[pid], cfg.salt_b64, "pw"), "NEWKEY")

    def test_going_back_to_plaintext_removes_the_encrypted_copy(self):
        cfg = C.Config()
        cfg.store_key("openai", "OLDKEY", "pw")
        cfg.store_key("openai", "NEWKEY", None)
        _, cfg = self.reload(cfg)
        self.assertEqual(cfg.keys_plaintext, {"openai": "NEWKEY"})
        self.assertEqual(cfg.keys_encrypted, {})

    def test_other_encrypted_keys_stay_readable(self):
        cfg = C.Config()
        cfg.store_key("openai", "ONE", "pw")
        cfg.store_key("google", "TWO", "pw")
        self.assertEqual(C.decrypt_api_key(cfg.keys_encrypted["openai"], cfg.salt_b64, "pw"), "ONE")


class DrivePath(unittest.TestCase):
    def test_path_is_the_drive_root(self):
        d = DriveInfo("E", "STICK", 1, 1, 2)
        self.assertEqual(str(d.path), "E:\\")
        self.assertTrue(d.path.is_absolute())
        self.assertTrue(d.display_name.startswith("E:\\"))


if __name__ == "__main__":
    unittest.main()
