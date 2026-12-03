"""
Unit tests for holding the one-file exe's unpacked files open.

Windows Storage Sense deletes every file in %TEMP% that isn't open. On the rig it
deleted most of a running app's _MEI folder, including OpenCV's FFmpeg plugin,
and every camera connection after that failed instantly. unpacked_files keeps
each file open with no delete sharing, so a cleaner's delete fails while OpenCV
and Tk can still open the files.
"""

import ctypes
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
import unpacked_files  # noqa: E402


def delete_what_you_can(folder: Path) -> int:
    """What a temp cleaner does: delete every file it can, skip the rest."""
    deleted = 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            try:
                os.remove(os.path.join(root, name))
                deleted += 1
            except OSError:
                pass
    return deleted


@unittest.skipUnless(os.name == "nt", "Windows file sharing")
class HoldOpenTests(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # Runs before the temp folder's cleanup (cleanups run last-in first-out).
        self.addCleanup(unpacked_files.release_all)
        self.dir = Path(self._tmp.name) / "_MEI12345"
        (self.dir / "cv2").mkdir(parents=True)
        (self.dir / "_tcl_data" / "encoding").mkdir(parents=True)
        self.files = [self.dir / "cv2" / "plugin.dll",
                      self.dir / "_tcl_data" / "init.tcl",
                      self.dir / "_tcl_data" / "encoding" / "cp1252.enc",
                      self.dir / "base_library.zip"]
        for i, path in enumerate(self.files):
            path.write_bytes(b"x" * (i + 1))

    def test_a_temp_cleaner_cant_delete_held_files(self):
        held, failed = unpacked_files.hold_open(self.dir)
        self.assertEqual((held, failed), (len(self.files), []))
        self.assertEqual(delete_what_you_can(self.dir), 0)
        self.assertTrue(all(p.exists() for p in self.files))

    def test_held_files_can_still_be_read(self):
        unpacked_files.hold_open(self.dir)
        self.assertEqual(self.files[1].read_bytes(), b"xx")

    def test_files_are_deletable_again_once_released(self):
        # What happens at exit, so PyInstaller can still remove its folder.
        unpacked_files.hold_open(self.dir)
        unpacked_files.release_all()
        self.assertEqual(delete_what_you_can(self.dir), len(self.files))

    def test_without_holding_a_cleaner_deletes_everything(self):
        # The control: this is what happened to the running app on 2026-11-28.
        self.assertEqual(delete_what_you_can(self.dir), len(self.files))


@unittest.skipUnless(os.name == "nt", "Windows DLL loading")
class HeldDllStillLoadsTest(unittest.TestCase):
    """The real case: OpenCV loads its FFmpeg plugin only on the first connection."""

    def test_held_ffmpeg_plugin_loads_and_survives_a_cleaner(self):
        try:
            import cv2
        except ImportError:
            self.skipTest("needs OpenCV")
        plugins = sorted(Path(cv2.__file__).parent.glob("opencv_videoio_ffmpeg*.dll"))
        if not plugins:
            self.skipTest("this OpenCV has no separate FFmpeg plugin")

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "_MEI12345" / "cv2"
            folder.mkdir(parents=True)
            dll = folder / plugins[0].name
            shutil.copyfile(plugins[0], dll)
            try:
                unpacked_files.hold_open(folder.parent)
                self.assertEqual(delete_what_you_can(folder.parent), 0)

                library = ctypes.WinDLL(str(dll))  # loading works while held
                ctypes.windll.kernel32.FreeLibrary(ctypes.c_void_p(library._handle))
            finally:
                unpacked_files.release_all()


class ProtectUnpackedFilesTests(unittest.TestCase):

    def test_does_nothing_from_source(self):
        with mock.patch.object(sys, "frozen", False, create=True):
            self.assertIsNone(unpacked_files.protect_unpacked_files())

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_frozen_app_holds_its_unpack_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "cv2" / "plugin.dll"
            target.parent.mkdir()
            target.write_bytes(b"dll")
            try:
                with mock.patch.object(sys, "frozen", True, create=True), \
                        mock.patch.object(sys, "_MEIPASS", tmp, create=True):
                    thread = unpacked_files.protect_unpacked_files()
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
                with self.assertRaises(PermissionError):
                    os.remove(target)
            finally:
                unpacked_files.release_all()


if __name__ == "__main__":
    unittest.main(verbosity=2)
