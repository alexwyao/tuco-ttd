"""Offline inventory and reviewed removal of unreferenced Tuco photos."""

import argparse
import fcntl
import hashlib
import io
import json
import os
import re
import stat
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote

from PIL import Image, UnidentifiedImageError

# Only names produced by save_view. Never derive a deletion path from Markdown.
PHOTO = re.compile(r"[a-f0-9]{32}\.jpg")


@contextmanager
def directory(path, **kwargs):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, **kwargs)
    try:
        yield fd
    finally:
        os.close(fd)


def read_file(folder, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"Expected a regular file: {name}")
        return file.read()


def read_notes(root):
    notes = {"WORLD.md": read_file(root, "WORLD.md").decode()}
    if not notes["WORLD.md"].strip():
        raise ValueError("Empty WORLD.md. Skipping cleanup.")
    for name in sorted(os.listdir(root)):
        if name != "WORLD.md" and name.lower().endswith((".md", ".markdown", ".txt")):
            notes[name] = read_file(root, name).decode()
    return notes


def inventory(views, notes):
    # Include bare filenames, reference definitions, escaped URLs and mentions in other notes.
    text = unquote("\n".join(notes.values())).lower()
    photos = {}
    skipped = []
    identical = defaultdict(list)
    for name in sorted(os.listdir(views)):
        info = os.stat(name, dir_fd=views, follow_symlinks=False)
        if not (PHOTO.fullmatch(name) and stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
            skipped.append(name)
            continue
        data = read_file(views, name)
        try:
            with Image.open(io.BytesIO(data), formats=["JPEG"]) as image:
                image.verify()
        except UnidentifiedImageError:
            skipped.append(name)
            continue
        digest = hashlib.sha256(data).hexdigest()
        photos[name] = (info.st_dev, info.st_ino, info.st_ctime_ns, digest)
        identical[digest].append(name)

    state = json.dumps([notes, photos, skipped], sort_keys=True).encode()
    return {
        "snapshot": hashlib.sha256(state).hexdigest(),
        "photos": len(photos),
        "unlinked": [name for name in photos if name not in text],
        "identical": [group for group in identical.values() if len(group) > 1],
        "missing_or_unsafe": sorted(set(PHOTO.findall(text)) - photos.keys()),
        "skipped": skipped,
    }


def review(folder, apply=None):
    with directory(folder) as root:
        notes = read_notes(root)
        if "views" not in os.listdir(root):
            return {"photos": 0, "unlinked": [], "missing_or_unsafe": PHOTO.findall(notes["WORLD.md"])}
        with directory("views", dir_fd=root) as views:
            # Cooperate with save_view. A new save or an edit invalidates the reviewed plan.
            fcntl.flock(views, fcntl.LOCK_EX | fcntl.LOCK_NB)
            plan = inventory(views, notes)
            if apply is not None:
                if apply != plan["snapshot"] or notes != read_notes(root):
                    raise ValueError("Collection changed. Skipping cleanup.")
                for name in plan["unlinked"]:
                    os.unlink(name, dir_fd=views)
                return {"removed": plan["unlinked"], "photos": plan["photos"] - len(plan["unlinked"])}
            return plan


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="directory containing WORLD.md")
    parser.add_argument("--apply", metavar="SNAPSHOT", help="remove only the reviewed unlinked files")
    args = parser.parse_args()
    try:
        print(json.dumps(review(args.folder, args.apply), indent=2))
    except (OSError, ValueError) as error:
        parser.exit(1, f"Photo review failed: {error}\n")
