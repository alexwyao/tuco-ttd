import asyncio
import io
import re
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tuco.__main__ import main, show_motion, show_startup
from tuco.link import SSH, Simulation
from tuco.runtime import Runtime
from tuco.service import DATA, request, serve


class CLI(unittest.TestCase):
    def test_wake_modes_and_legacy_serve(self):
        for args, hardware, motion in [
            (["wake"], "real", False),
            (["wake", "--drive"], "real", True),
            (["wake", "--drive", "--hd"], "real", True),
            (["wake", "--hd"], "real", False),
            (["wake", "--sim", "--hd"], "sim", False),
            (["wake", "--tv"], "real", False),
            (["wake", "--drive", "--tv"], "real", True),
            (["wake", "--sim"], "sim", False),
            (["serve"], "sim", False),
            (["serve", "--hardware", "real", "--enable-tv"], "real", False),
            (["serve", "--hardware", "real", "--enable-motion"], "real", True),
        ]:
            with (
                self.subTest(args=args),
                patch("sys.argv", ["tuco", *args]),
                patch("tuco.service.serve") as start,
            ):
                main()
                options = (
                    {"on_start": show_startup, "on_motion": show_motion, "hd": "--hd" in args}
                    if args[0] == "wake"
                    else {}
                )
                start.assert_awaited_once_with(DATA, hardware, motion, **options)

    def test_invalid_modes_never_start(self):
        for args in (["--sim", "--drive"], ["--d"]):
            with (
                patch("sys.argv", ["tuco", "wake", *args]),
                patch("tuco.service.serve") as start,
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as error,
            ):
                main()
            self.assertEqual(error.exception.code, 2)
            start.assert_not_called()

    def test_ssh_destination(self):
        with patch.dict("os.environ", clear=True), self.assertRaisesRegex(ValueError, "TUCO_SSH"):
            SSH(False)
        with patch.dict("os.environ", {"TUCO_SSH": "user@robot.invalid"}):
            self.assertEqual(SSH(False).destination, "user@robot.invalid")
        for value in ("", "-Fconfig", "host extra"):
            with patch.dict("os.environ", {"TUCO_SSH": value}), self.assertRaises(ValueError):
                SSH(False)


class Wake(unittest.IsolatedAsyncioTestCase):
    async def test_terminal_tracks_changes_and_failed_release(self):
        link = Simulation()
        with (
            tempfile.TemporaryDirectory(dir="/tmp") as folder,
            patch("tuco.link.Simulation", return_value=link),
            redirect_stdout(io.StringIO()) as output,
        ):
            root = Path(folder)
            ready = asyncio.Event()
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(serve(root, ready=ready, on_start=show_startup, on_motion=show_motion))
                await asyncio.wait_for(ready.wait(), 3)
                await request(root, "sim", "stop")
                await request(root, "sim", "stop")
                link.session.estop = lambda: True
                with self.assertRaisesRegex(ValueError, "release blocked"):
                    await request(root, "sim", "release")
                self.assertTrue((await request(root, "sim", "status"))["latched"])
                link.session.estop = lambda: False
                await request(root, "sim", "release")
                await request(root, "sim", "release")
                await request(root, "sim", "manual")
                link.enabled = False
                await request(root, "sim", "release")
                await request(root, "sim", "shutdown")
            self.assertEqual(
                re.findall(r"^  \d\d:\d\d:\d\d  (.+)$", output.getvalue(), re.MULTILINE),
                [
                    "Motion locked · stop",
                    "Release failed · Pi emergency stop",
                    "Motion released · Ready",
                    "Motion locked · manual",
                    "Latch cleared · motion disabled",
                ],
            )

    async def test_slow_console_does_not_block_control(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        unblock = threading.Event()

        def slow_console(*event):
            loop.call_soon_threadsafe(started.set)
            unblock.wait(2)
            raise BrokenPipeError

        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            root = Path(folder)
            ready = asyncio.Event()
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(serve(root, ready=ready, on_motion=slow_console))
                await asyncio.wait_for(ready.wait(), 3)
                try:
                    await request(root, "sim", "stop")
                    await asyncio.wait_for(started.wait(), 1)
                    await request(root, "sim", "release")
                    stopped = await asyncio.wait_for(request(root, "sim", "stop"), 0.5)
                    self.assertTrue(stopped["latched"] and stopped["zero_written"])
                finally:
                    unblock.set()
                    await request(root, "sim", "shutdown")

    async def test_real_banner_with_fake_board(self):
        with tempfile.TemporaryDirectory() as folder:
            link = Simulation()
            link.hardware = "real"
            link.destination = "test-pi"
            link.enabled = False
            rt = Runtime(link, Path(folder))
            self.addCleanup(rt.journal.db.close)
            self.addAsyncCleanup(link.close)
            await rt.open()

            def check_banner(mode, *, release=False):
                with redirect_stdout(io.StringIO()) as output:
                    show_startup(rt, Path(folder))
                summary = output.getvalue()
                self.assertIn(mode, summary)
                self.assertIn("test-pi", summary)
                self.assertEqual("tuco release" in summary, release)

            check_banner("Disabled")
            link.enabled = True
            check_banner("Enabled")
            await rt.stop()
            check_banner("Locked (local stop)", release=True)
            link.session.estop = lambda: True
            await rt.brake()
            check_banner("Locked (Pi emergency stop)")

    async def test_simulation_restart_preserves_stop(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            root = Path(folder)
            for locked in (False, True):
                ready = asyncio.Event()
                with redirect_stdout(io.StringIO()) as output:
                    async with asyncio.TaskGroup() as tasks:
                        tasks.create_task(serve(root, ready=ready, on_start=show_startup))
                        await asyncio.wait_for(ready.wait(), 3)
                        state = await request(root, "sim", "observe")
                        if not locked:
                            await request(root, "sim", "stop")
                        await request(root, "sim", "shutdown")
                self.assertEqual(state["latched"], locked)
                self.assertIn("Simulation", output.getvalue())
                self.assertIn("7.7 V", output.getvalue())
                self.assertIn("Locked" if locked else "Simulated", output.getvalue())
                self.assertFalse((root / "tuco.sock").exists())
