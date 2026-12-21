"""Navigation previews and short-lived references to the original camera JPEGs."""

import asyncio
import base64
import fcntl
import io
import os
import tempfile
import uuid
from collections import deque

from PIL import Image, ImageDraw

WINDOW = 8
TTL = 120
LIMIT = 64


def navigation_preview(jpeg):
    """Mark the image midpoint on a display copy. A rendering error must preserve the receipt."""
    try:
        with Image.open(io.BytesIO(base64.b64decode(jpeg, validate=True)), formats=["JPEG"]) as image:
            draw = ImageDraw.Draw(image)
            # Straddle the two middle columns on the 640 px camera. Keep the upper view clear.
            left, right = (image.width - 1) // 2, image.width // 2
            for y in range(image.height // 2, image.height, 18):
                draw.rectangle((left - 1, y, right + 1, y + 11), fill="#101820")
                draw.rectangle((left, y + 1, right, y + 10), fill="#56ffff")
            output = io.BytesIO()
            image.save(output, "JPEG", quality="keep")
            return base64.b64encode(output.getvalue()).decode("ascii")
    except (OSError, ValueError, Image.DecompressionBombError):
        return jpeg


class RecentFrames:
    def __init__(self):
        self.frames = deque(maxlen=WINDOW)
        self.timer = None

    def _expire(self):
        loop = asyncio.get_running_loop()
        while self.frames and self.frames[0][0] <= loop.time():
            self.frames.popleft()
        self.timer = loop.call_at(self.frames[0][0], self._expire) if self.frames else None

    def add(self, frame, captured_at, jpeg):
        expires = asyncio.get_running_loop().time() + TTL
        self.frames.append((expires, (frame, captured_at), jpeg))
        if self.timer is None:
            self._expire()

    def lookup(self, frame, captured_at):
        now = asyncio.get_running_loop().time()
        matches = [
            jpeg for expires, key, jpeg in self.frames if expires > now and key == (frame, captured_at)
        ]
        if len(matches) != 1:
            raise ValueError("Missing, expired or ambiguous frame. No photo saved.")
        return matches[0]


def save_view(folder, jpeg):
    """Publish a complete private JPEG without replacing existing files. Run off the event loop."""
    data = base64.b64decode(jpeg, validate=True)
    views = folder / "views"
    views.mkdir(mode=0o700, exist_ok=True)
    # Multiple Codex chats can save to the same collection.
    fd = os.open(views, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if sum(p.suffix.lower() in (".jpg", ".jpeg") for p in views.iterdir()) >= LIMIT:
            raise ValueError("Photo limit reached. Review existing references before saving more.")
        name = f"{uuid.uuid4().hex}.jpg"
        with tempfile.NamedTemporaryFile(dir=views) as tmp:
            tmp.write(data)
            tmp.flush()
            os.link(tmp.name, name, dst_dir_fd=fd)
        return f"views/{name}"
    finally:
        os.close(fd)
