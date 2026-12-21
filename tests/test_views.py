"""Reference photos use temporary directories, synthetic JPEGs and no hardware."""

import asyncio
import base64
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tuco.link import Simulation
from tuco.mcp import server
from tuco.service import request, serve
from tuco.views import RecentFrames, save_view


class FrameReferences(unittest.IsolatedAsyncioTestCase):
    async def test_exact_pair_and_eviction(self):
        recent = RecentFrames()
        for i in range(1, 10):
            recent.add(i, i + 10, str(i))
        self.assertEqual(recent.lookup(2, 12), "2")
        for pair in [(1, 11), (2, 13), (9, 19.000001)]:
            with self.assertRaises(ValueError):
                recent.lookup(*pair)
        recent.add(9, 19, "different")
        with self.assertRaises(ValueError):
            recent.lookup(9, 19)

    async def test_expiration_even_when_idle(self):
        recent = RecentFrames()
        with patch("tuco.views.TTL", 0.01):
            recent.add(1, 10, "image")
        await asyncio.sleep(0.03)
        self.assertFalse(recent.frames)
        with self.assertRaises(ValueError):
            recent.lookup(1, 10)

    async def test_photo_uses_only_selected_result_and_expires_on_restart(self):
        data = Simulation().jpeg
        observed = dict(
            hardware="real",
            camera="main",
            ready=True,
            frame=1.1,
            captured_at=11.1,
            jpeg=base64.b64encode(data).decode(),
        )
        later = observed | dict(frame=2.1, captured_at=12.1, jpeg="YWJj")
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("tuco.mcp.request", new_callable=AsyncMock) as rpc,
        ):
            root = Path(tmp)
            (root / "real").mkdir()
            app = server(root, "real")
            rpc.side_effect = [observed, later, later | dict(ready=False, frame=3.1)]
            args = {"action": "forward", "power": 0.1, "duration_ms": 1}
            await app.call_tool("driveThenObserve", args)
            await app.call_tool("observe", {})
            failed = await app.call_tool("driveThenObserve", args)
            self.assertTrue(failed.isError)
            fail = await app.call_tool("rememberFrame", dict(frame=3.1, captured_at=12.1))
            self.assertTrue(fail.isError)
            ref = dict(frame=1.1, captured_at=11.1)
            saved = await app.call_tool("rememberFrame", ref)
            path = root / "real" / json.loads(saved.content[0].text)["path"]
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            self.assertFalse((root / "views").exists())
            restarted = server(root, "real")
            self.assertTrue((await restarted.call_tool("rememberFrame", ref)).isError)
            self.assertEqual(rpc.await_count, 3)

    async def test_blocked_photo_write_does_not_block_stop(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            ready = asyncio.Event()
            task = asyncio.create_task(serve(root, ready=ready))
            await asyncio.wait_for(ready.wait(), 3)
            app = server(root)
            loop = asyncio.get_running_loop()
            started = asyncio.Event()
            release = threading.Event()

            def blocked(*args):
                loop.call_soon_threadsafe(started.set)
                release.wait(timeout=2)
                raise OSError("disk full")

            try:
                observed = await app.call_tool("observe", {})
                view = json.loads(observed.content[0].text)
                ref = {key: view[key] for key in ("frame", "captured_at")}
                with patch("tuco.mcp.save_view", blocked):
                    saving = asyncio.create_task(app.call_tool("rememberFrame", ref))
                    try:
                        await asyncio.wait_for(started.wait(), 1)
                        stopped = await asyncio.wait_for(app.call_tool("stop", {}), 0.3)
                        status = json.loads(stopped.content[0].text)
                        self.assertTrue(status["latched"] and status["zero_written"])
                        self.assertFalse(saving.done())
                    finally:
                        release.set()
                        result = await saving
                    self.assertTrue(result.isError)
                    self.assertIn("disk full", result.content[0].text)
                    self.assertTrue((await request(root, "sim", "status"))["latched"])
            finally:
                await request(root, "sim", "shutdown")
                await task


class Collection(unittest.TestCase):
    def test_capacity_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jpeg = base64.b64encode(Simulation().jpeg).decode()
            first = root / save_view(root, jpeg)
            with patch("tuco.views.uuid.uuid4") as generate:
                generate.return_value.hex = first.stem
                with self.assertRaises(FileExistsError):
                    save_view(root, "YWJj")
            for _ in range(63):
                save_view(root, jpeg)
            with self.assertRaisesRegex(ValueError, "limit"):
                save_view(root, jpeg)
            self.assertEqual(len(list(first.parent.iterdir())), 64)
            self.assertEqual(first.read_bytes(), base64.b64decode(jpeg))

    def test_symlink_and_publication_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            views = root / "views"
            views.symlink_to(root)
            with self.assertRaises(OSError):
                save_view(root, "YWJj")
            views.unlink()
            with patch("tuco.views.os.link", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    save_view(root, "YWJj")
            self.assertEqual(list(views.iterdir()), [])
