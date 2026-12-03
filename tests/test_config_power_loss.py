"""
Unit tests for settings surviving a sudden power cut.

The app used to save with open(path, "w") + json.dump. That empties the file on
disk at once, while the new content can stay in Windows' write cache for a few
seconds. A power cut in that gap left app_config.json empty or full of NUL
bytes. The next start then fell back to defaults without saying so, and the
start-up saves overwrote the damaged file, so every setting was lost.

Now saves go through safe_write (temp file, fsync, swap), and a damaged file is
set aside and replaced by the last good copy (app_config.json.bak).
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
import safe_write  # noqa: E402
from safe_write import write_bytes_atomic, write_json_atomic  # noqa: E402
from config_manager import ConfigManager  # noqa: E402
from capture_history import CaptureHistoryManager, CaptureSession  # noqa: E402
from preset_manager import PresetManager, VideoExportSettings  # noqa: E402


class _TempDirTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def names(self):
        return sorted(p.name for p in self.dir.iterdir())


class SafeWriteTests(_TempDirTest):

    def test_writes_the_content_and_leaves_no_temp_file(self):
        path = self.dir / "settings.json"
        path.write_bytes(b"old")
        write_bytes_atomic(path, b"new")
        self.assertEqual(path.read_bytes(), b"new")
        self.assertEqual(self.names(), ["settings.json"])

    def test_failed_swap_keeps_the_old_file(self):
        path = self.dir / "settings.json"
        path.write_bytes(b"old")
        with mock.patch.object(safe_write.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                write_bytes_atomic(path, b"new")
        self.assertEqual(path.read_bytes(), b"old")
        self.assertEqual(self.names(), ["settings.json"])  # temp file cleaned up

    def test_swap_retries_while_the_file_is_briefly_locked(self):
        # A virus scanner holding the file makes os.replace fail with "Access is
        # denied" for a moment.
        path = self.dir / "settings.json"
        real_replace = os.replace
        calls = []

        def flaky_replace(src, dst):
            calls.append(src)
            if len(calls) < 3:
                raise PermissionError(5, "Access is denied")
            real_replace(src, dst)

        with mock.patch.object(safe_write.os, "replace", side_effect=flaky_replace), \
                mock.patch.object(safe_write.time, "sleep"):
            write_bytes_atomic(path, b"new")
        self.assertEqual(path.read_bytes(), b"new")
        self.assertEqual(len(calls), 3)

    def test_json_layout_matches_the_old_writer(self):
        # Same bytes as the old json.dump(data, f, indent=2), non-ASCII included.
        data = {"capture": {"output_folder": "C:\\Users\\Jörg\\snapshots"}, "n": [1, 2]}
        path = self.dir / "settings.json"
        write_json_atomic(path, data)
        self.assertEqual(path.read_bytes(), json.dumps(data, indent=2).encode("utf-8"))


class ConfigRecoveryTests(_TempDirTest):

    def setUp(self):
        super().setUp()
        self.path = self.dir / "app_config.json"
        self.backup = self.dir / "app_config.json.bak"

    def _save_custom_settings(self):
        mgr = ConfigManager()
        mgr.camera.ip_address = "192.168.171.22"
        mgr.capture.interval_seconds = 45
        ok, msg = mgr.save_to_file(str(self.path))
        self.assertTrue(ok, msg)

    def _load(self):
        mgr = ConfigManager()
        ok, msg = mgr.load_from_file(str(self.path))
        return mgr, ok, msg

    def _damaged_copies(self):
        return [p for p in self.dir.iterdir() if ".damaged-" in p.name]

    def test_a_good_load_makes_a_backup_and_no_warning(self):
        self._save_custom_settings()
        mgr, ok, msg = self._load()
        self.assertTrue(ok, msg)
        self.assertIsNone(mgr.load_warning)
        self.assertEqual(self.backup.read_bytes(), self.path.read_bytes())

    def test_power_cut_damage_restores_the_backup(self):
        # The reported failure: the file is left full of NUL bytes.
        self._save_custom_settings()
        self._load()  # an earlier start made the backup
        size = self.path.stat().st_size
        self.path.write_bytes(b"\x00" * size)

        mgr, ok, msg = self._load()

        self.assertTrue(ok, msg)
        self.assertEqual(mgr.camera.ip_address, "192.168.171.22")
        self.assertEqual(mgr.capture.interval_seconds, 45)
        self.assertIn("power cut", mgr.load_warning)
        self.assertIn("Restored", mgr.load_warning)
        # The main file is whole again, and the damaged one is kept for a look.
        self.assertEqual(self.path.read_bytes(), self.backup.read_bytes())
        [damaged] = self._damaged_copies()
        self.assertEqual(damaged.read_bytes(), b"\x00" * size)
        self.assertIn(damaged.name, mgr.load_warning)

    def test_empty_file_without_a_backup_is_kept_not_overwritten(self):
        self.path.write_bytes(b"")

        mgr, ok, msg = self._load()

        self.assertFalse(ok)
        self.assertEqual(mgr.camera.ip_address, ConfigManager().camera.ip_address)
        self.assertIn("back to its default", mgr.load_warning)
        # The start-up save writes defaults, but the damaged file is still there.
        mgr.save_to_file(str(self.path))
        self.assertEqual(len(self._damaged_copies()), 1)

    def test_damaged_backup_too_falls_back_to_defaults(self):
        self.path.write_bytes(b"\x00" * 50)
        self.backup.write_bytes(b"{not json")

        mgr, ok, msg = self._load()

        self.assertFalse(ok)
        self.assertIn("no usable backup", mgr.load_warning)
        self.assertEqual(mgr.capture.interval_seconds, ConfigManager().capture.interval_seconds)

    def test_wrong_typed_section_is_not_half_applied(self):
        # camera would load before "ui" fails; none of it may stick.
        self.path.write_text(json.dumps({"camera": {"ip_address": "10.0.0.9"}, "ui": 5}),
                             encoding="utf-8")

        mgr, ok, msg = self._load()

        self.assertFalse(ok)
        self.assertEqual(mgr.camera.ip_address, ConfigManager().camera.ip_address)
        self.assertEqual(len(self._damaged_copies()), 1)

    def test_missing_file_is_not_treated_as_damage(self):
        mgr, ok, msg = self._load()
        self.assertFalse(ok)
        self.assertIsNone(mgr.load_warning)
        self.assertEqual(self.names(), [])


class OtherFilesUseSafeWriteTests(_TempDirTest):
    """Presets and session history are saved the same crash-safe way."""

    def test_capture_history_save(self):
        history = CaptureHistoryManager(config_dir=self.dir)
        history.add_session(CaptureSession(
            date="20261203", start_time="2026-12-03T20:00:00",
            end_time="2026-12-04T06:00:00", image_count=10,
            video_created=False, status="completed"))
        self.assertEqual(self.names(), ["capture_history.json"])
        data = json.loads((self.dir / "capture_history.json").read_text(encoding="utf-8"))
        self.assertEqual(data["sessions"][0]["image_count"], 10)

    def test_custom_preset_save(self):
        presets = PresetManager(config_dir=self.dir)
        ok, msg = presets.save_preset("Night 12fps", VideoExportSettings(framerate=12))
        self.assertTrue(ok, msg)
        self.assertEqual(self.names(), ["video_export_presets.json"])
        data = json.loads((self.dir / "video_export_presets.json").read_text(encoding="utf-8"))
        self.assertEqual(data["Night 12fps"]["framerate"], 12)


if __name__ == "__main__":
    unittest.main(verbosity=2)
