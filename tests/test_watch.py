"""Loopback-only browser tests. No browser, SSH or hardware is launched."""

import asyncio
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from tuco.link import Simulation
from tuco.runtime import Runtime
from tuco.service import request, serve
from tuco.watch import Viewer, watch


class Watch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    async def test_offline_does_not_launch(self):
        with patch("webbrowser.open") as browser, self.assertRaisesRegex(RuntimeError, "tuco wake"):
            await watch(self.root)
        browser.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_telemetry_expires_and_stop_overrides_motion(self):
        link = Simulation()
        rt = Runtime(link, self.root)
        self.addCleanup(rt.journal.db.close)
        self.addAsyncCleanup(link.close)
        await rt.open()
        self.assertEqual(rt.watch_state()["battery_v"], 7.7)
        rt.watch_sampled -= 5
        self.assertIsNone(rt.watch_state()["battery_v"])
        turn = asyncio.create_task(
            rt.control("driveThenObserve", action="turn_right", power=0.35, duration_ms=400)
        )
        async with asyncio.timeout(1):
            while rt.watch_state()["action"] != "turn_right":
                await asyncio.sleep(0.005)
            self.assertEqual(rt.watch_state()["power"], 0.35)
            await rt.stop()
            self.assertEqual(rt.watch_state()["action"], "locked")
            self.assertEqual(rt.watch_state()["power"], 0)
            self.assertTrue((await turn)["latched"])
        await link.close()
        self.assertIsNone(rt.watch_state()["power"])
        self.assertEqual(rt.watch_state()["action"], "offline")

    async def test_optional_preview_does_not_take_a_turn(self):
        link = Simulation()
        ready = asyncio.Event()
        with patch("tuco.link.Simulation", return_value=link), redirect_stdout(io.StringIO()):
            daemon = asyncio.create_task(serve(self.root, ready=ready))
            await asyncio.wait_for(ready.wait(), 3)
            try:
                original = link.session.latest
                opened = asyncio.Event()
                loop = asyncio.get_running_loop()

                def browser(url):
                    self.url = urlsplit(url)
                    loop.call_soon_threadsafe(opened.set)

                with patch("webbrowser.open", browser):
                    task = asyncio.create_task(watch(self.root))
                    try:
                        async with asyncio.timeout(4):
                            await opened.wait()
                            self.assertEqual(self.url.hostname, "127.0.0.1")
                            self.assertIn(b"404 Not Found", await self.get("/"))
                            self.assertIn(b"404 Not Found", await self.get(self.url.path, "example.com"))
                            page = await self.get(self.url.path)
                            self.assertIn(b"Tuco \xc2\xb7 Simulation", page)
                            self.assertIn(b"Cache-Control: no-store", page)
                            frame = await self.get(self.url.path + "frame.jpg")
                            meta = json.loads(frame.split(b"X-Tuco: ")[1].split(b"\r\n")[0])
                            self.assertEqual(
                                meta["state"],
                                dict(mode="simulation", action="observe", power=0, battery_v=7.7),
                            )
                            self.assertGreaterEqual(meta["elapsed"], 0)
                            self.assertEqual(frame.split(b"\r\n\r\n", 1)[1], link.jpeg)
                            self.assertIs(original, link.session.latest)
                            await self.stream_during_turn(link)
                            # Leave a browser waiting on its next frame at Ctrl+C.
                            reader, writer = await self.connect(self.url.path + "stream.mjpg")
                            await reader.readuntil(b"\r\n\r\n")
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await asyncio.wait_for(task, 1)
                    await asyncio.wait_for(reader.read(), 1)
                    writer.close()
                    await writer.wait_closed()
                status = await request(self.root, "sim", "status")
                self.assertTrue(status["connected"] and status["ready"])
            finally:
                await request(self.root, "sim", "shutdown")
                await daemon

    async def get(self, path, host=None):
        reader, writer = await self.connect(path, host)
        try:
            return await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()

    async def connect(self, path, host=None):
        reader, writer = await asyncio.open_connection(self.url.hostname, self.url.port)
        writer.write(f"GET {path} HTTP/1.1\r\nHost: {host or self.url.netloc}\r\n\r\n".encode())
        await writer.drain()
        return reader, writer

    async def stream_during_turn(self, link):
        reader, writer = await self.connect(self.url.path + "stream.mjpg")
        try:
            self.assertIn(b"multipart/x-mixed-replace", await reader.readuntil(b"\r\n\r\n"))
            turn = asyncio.create_task(
                request(
                    self.root, "sim", "driveThenObserve", action="forward", power=0.2, duration_ms=400
                )
            )
            for _ in range(2):
                headers = await reader.readuntil(b"\r\n\r\n")
                self.assertTrue(headers.startswith(b"--tuco\r\n"))
                self.assertEqual(await reader.readexactly(len(link.jpeg) + 2), link.jpeg + b"\r\n")
            self.assertFalse(turn.done())
        finally:
            writer.close()
            await writer.wait_closed()
        self.assertTrue((await turn)["stop_confirmed"])

    async def test_stalled_feed_is_not_replayed(self):
        viewer = Viewer("real")
        self.assertIn(b"Logitech C920", viewer.page)
        viewer.wanted.set()

        async def failed():
            raise asyncio.IncompleteReadError(b"", 4)

        with self.assertRaisesRegex(RuntimeError, "feed ended"):
            await viewer.pump(failed)
        self.assertFalse(viewer.changed.is_set())
