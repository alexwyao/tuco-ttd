"""Offline reflection only touches synthetic temporary notebooks."""

import base64
import fcntl
import os
import tempfile
import unittest
from pathlib import Path

from tuco.link import Simulation
from tuco.reflect import review
from tuco.views import save_view


class PhotoReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.notebook = self.root / "WORLD.md"
        self.jpeg = base64.b64encode(Simulation().jpeg).decode()
        self.keep = self.save()
        self.extra = self.save()
        self.views = self.keep.parent
        self.notebook.write_text(f"[corner](views/{self.keep.name})")

    def save(self):
        return self.root / save_view(self.root, self.jpeg)

    def test_preview_apply_and_second_pass(self):
        plan = review(self.root)
        self.assertEqual(plan["unlinked"], [self.extra.name])
        self.assertEqual(plan["identical"], [sorted([self.extra.name, self.keep.name])])
        self.assertTrue(self.extra.exists())
        before = self.notebook.stat().st_mtime_ns
        self.assertEqual(review(self.root, plan["snapshot"])["removed"], [self.extra.name])
        self.assertFalse(self.extra.exists())
        self.assertEqual(self.keep.read_bytes(), base64.b64decode(self.jpeg))
        self.assertEqual(review(self.root)["unlinked"], [])
        self.assertEqual(self.notebook.stat().st_mtime_ns, before)

    def test_all_mentions_protect_files(self):
        other = self.save()
        self.notebook.write_text(
            f"[first][angle]\n[angle]: <./views/{self.keep.name}>\n{self.extra.name.upper()}"
        )
        (self.root / "more.md").write_text(f"views/{other.stem}%2Ejpg")
        self.assertEqual(review(self.root)["unlinked"], [])

    def test_stale_review_cannot_remove_a_new_save_or_relinked_file(self):
        first = review(self.root)
        self.save()
        with self.assertRaisesRegex(ValueError, "changed"):
            review(self.root, first["snapshot"])
        second = review(self.root)
        self.notebook.write_text(f"views/{self.extra.name}")
        with self.assertRaisesRegex(ValueError, "changed"):
            review(self.root, second["snapshot"])
        self.assertEqual(len(list(self.views.iterdir())), 3)

    def test_missing_empty_or_symlinked_notes(self):
        self.notebook.write_text("   \n")
        with self.assertRaises(ValueError):
            review(self.root)
        self.notebook.unlink()
        with self.assertRaises(FileNotFoundError):
            review(self.root)
        self.notebook.symlink_to(self.keep)
        with self.assertRaises(OSError):
            review(self.root)
        self.assertTrue(self.extra.exists())

    def test_unmanaged_files_and_unsafe_paths_survive(self):
        symlink = self.views / ("a" * 32 + ".jpg")
        symlink.symlink_to(self.notebook)
        hardlink = self.views / ("b" * 32 + ".jpg")
        hardlink.hardlink_to(self.keep)
        invalid = self.views / ("c" * 32 + ".jpg")
        invalid.write_text("not a JPEG")
        custom = self.views / "manual.jpg"
        custom.write_bytes(self.keep.read_bytes())
        plan = review(self.root)
        self.assertEqual(plan["missing_or_unsafe"], [self.keep.name])
        self.assertEqual(plan["unlinked"], [self.extra.name])
        review(self.root, plan["snapshot"])
        self.assertEqual(set(self.views.iterdir()), {symlink, hardlink, self.keep, invalid, custom})

    def test_busy_or_symlinked_collection(self):
        fd = os.open(self.views, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                review(self.root)
        finally:
            os.close(fd)
        moved = self.views.rename(self.root / "elsewhere")
        self.assertIn(self.keep.name, review(self.root)["missing_or_unsafe"])
        self.views.symlink_to(moved)
        with self.assertRaises(OSError):
            review(self.root)
