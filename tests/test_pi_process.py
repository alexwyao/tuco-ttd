"""Run the exact Pi command locally against a 30 Hz fake dashboard, without SSH or devices."""

import asyncio
import base64
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tuco.link import SSH, SimFront, Simulation
from tuco.runtime import Runtime
from tuco.service import handle
from tuco.watch import source

DASHBOARD = """
import threading
import time
from pathlib import Path

MAIN_CAMERA = "Logitech"
FRONT_CAMERA = "icSpring"

class Camera:
    def __init__(self, name, size, fps, mjpeg=False):
        self.front = name == FRONT_CAMERA
        self.fps = fps
        if self.front:
            assert (size,fps,mjpeg) == ((640,480),10,False)
            Path("front_opened").touch()
        else:
            expected = (1280, 720) if Path("hd").exists() else (640, 360)
            assert (name, size, fps, mjpeg) == ("Logitech", expected, 30, True)
        self.latest = 0, b""
        self.quit = threading.Event()

    def capture(self):
        jpeg = Path("front.jpg" if self.front else "fixture.jpg").read_bytes()
        while not self.quit.wait(1 / self.fps):
            self.latest = time.monotonic(), jpeg
        if self.front:
            Path("front_closed").touch()

class Sensors:
    def read(self):
        return {"low_voltage": 0, "range_status": "no_range"}

class MotorBoard:
    ready = True
    battery = 7.6

    def poll(self):
        pass

    def write_wheels(self, left, right, duration=0):
        with open("writes", "a") as f:
            print(left, right, duration, file=f)
        return True

    def set_targets(self, positions, duration_ms):
        with open("servos", "a") as f:
            print(positions[2], positions[1], duration_ms, time.monotonic(), file=f)
        return True

    def close(self):
        Path("closed").touch()
"""

FAKE_CHECKS = """
import subprocess
from types import SimpleNamespace
subprocess.run = lambda *a, **kw: SimpleNamespace(stdout=b"inactive", returncode=1)
"""

FLIPPER = """
import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path

class FlipperLink:
    @asynccontextmanager
    async def session(self):
        yield self

    async def prepare_remote(self, client, *, content):
        Path("profile.ir").write_text(content)
        if Path("slow").exists():
            await asyncio.sleep(3)
        return self

    async def send(self, button):
        with open("presses", "a") as f:
            print(button, time.monotonic(), file=f)
        if Path("fail").exists():
            raise RuntimeError("BLE disconnected")

    async def close(self):
        Path("tv_closed").touch()
"""


class PiProcess(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "dashboard.py").write_text(DASHBOARD)
        (self.root / "fixture.jpg").write_bytes(Simulation().jpeg)
        (self.root / "front.jpg").write_bytes(SimFront().latest[1])
        create = asyncio.create_subprocess_exec

        async def local(*args, **kwargs):
            self.assertEqual(args[0], "ssh")
            command = shlex.split(args[-1])
            source = command.index("-c") + 1
            return await create(
                sys.executable,
                "-Bu",
                "-c",
                FAKE_CHECKS + command[source],
                *command[source + 1 :],
                cwd=self.root,
                **kwargs,
            )

        self.enterContext(patch.dict("os.environ", {"TUCO_SSH": "robot.invalid"}))
        self.profile = self.root / "tv_navigation.ir"
        self.profile.write_text("name: home\nname: power\n")
        self.rt = Runtime(SSH(True), self.root)
        self.addCleanup(self.rt.journal.db.close)
        self.addAsyncCleanup(self.rt.link.close)
        self.local = local
        with patch("tuco.link.asyncio.create_subprocess_exec", local):
            await self.rt.open()

    async def test_watch_relay_uses_the_running_camera_during_motion(self):
        folder = self.root / "real"
        folder.mkdir()
        server = await asyncio.start_unix_server(
            lambda r, w: handle(self.rt, r, w, asyncio.Event()), path=folder / "tuco.sock"
        )
        path = Path(self.rt.link.preview_path)
        self.assertEqual(path.parent.stat().st_mode & 0o077, 0)
        expected = (self.root / "fixture.jpg").read_bytes()
        original = self.rt.last_frame
        async with server, asyncio.timeout(4):
            with patch("tuco.link.asyncio.create_subprocess_exec", self.local):
                async with source(self.root, "real") as capture:
                    jpeg, state = await capture()
                    self.assertEqual(jpeg, expected)
                    self.assertEqual(state["battery_v"], 7.6)
                    self.assertEqual(self.rt.last_frame, original)
                    turn = asyncio.create_task(
                        self.rt.control("driveThenObserve", action="forward", power=0.2, duration_ms=500)
                    )
                    while "20.0" not in (self.root / "writes").read_text():
                        await asyncio.sleep(0.005)
                    await asyncio.sleep(0.08)
                    jpeg, state = await capture()
                    self.assertEqual(jpeg, expected)
                    self.assertEqual((state["action"], state["power"]), ("forward", 0.2))
                    self.assertFalse(turn.done())
                result = await turn
        self.assertTrue(result["ready"] and result["stop_confirmed"])
        self.assertGreater(result["timings"][0]["refreshes"], 0)
        await self.rt.link.close()
        self.assertFalse(path.parent.exists())

    async def test_hd_preview_preserves_navigation_and_tv_size(self):
        await self.rt.link.close()
        (self.root / "hd").touch()
        (self.root / "flipper_control.py").write_text(FLIPPER)
        hd = Simulation(hd=True).jpeg
        (self.root / "fixture.jpg").write_bytes(hd)
        self.rt.link = SSH(True, hd=True)
        self.addAsyncCleanup(self.rt.link.close)
        folder = self.root / "real"
        folder.mkdir()
        server = await asyncio.start_unix_server(
            lambda r, w: handle(self.rt, r, w, asyncio.Event()), path=folder / "tuco.sock"
        )
        async with server, asyncio.timeout(5):
            with patch("tuco.link.asyncio.create_subprocess_exec", self.local):
                await self.rt.open()
                async with source(self.root, "real") as capture:
                    self.assertEqual((await capture())[0], hd)
                    turn = await self.rt.control(
                        "driveThenObserve", action="turn_left", power=0.2, duration_ms=100
                    )
                    self.assertTrue(turn["ready"] and turn["visual_stability_confirmed"])
                    tv = await self.rt.control("tvRemote", button="home")
                    self.assertEqual(tv["transmission"], "acknowledged")
                    self.assertEqual((await capture())[0], hd)
        # Both Runtime paths validate that the control image is 640 × 360.
        self.assertNotEqual(base64.b64decode(turn["jpeg"]), hd)
        self.assertEqual(turn["jpeg"], tv["jpeg"])

    async def test_missing_tv_profile_or_button_never_sends(self):
        (self.root / "flipper_control.py").write_text(FLIPPER)
        for button in ("mute", "home"):
            if button == "home":
                self.profile.unlink()
            result = await self.rt.control("tvRemote", button=button)
            self.assertEqual(result["transmission"], "unconfirmed")
            self.assertFalse((self.root / "presses").exists())
            self.assertFalse((self.root / "profile.ir").exists())

    async def test_tv_profile_one_send_then_fresh_frame(self):
        (self.root / "flipper_control.py").write_text(FLIPPER)
        result = await self.rt.control("tvRemote", button="home")
        self.assertEqual(result["transmission"], "acknowledged", result.get("reason"))
        button, stamp = (self.root / "presses").read_text().split()
        self.assertEqual(button, "home")
        self.assertGreater(result["frame"], float(stamp) + 0.25)
        self.assertEqual(base64.b64decode(result["jpeg"]), (self.root / "fixture.jpg").read_bytes())
        profile = (self.root / "profile.ir").read_text()
        self.assertEqual(profile, self.profile.read_text())
        (self.root / "fail").touch()
        failed = await self.rt.control("tvRemote", button="power")
        self.assertEqual(failed["transmission"], "unconfirmed")
        self.assertIn("BLE disconnected", failed["reason"])
        self.assertNotIn("jpeg", failed)
        self.assertEqual((self.root / "presses").read_text().count("power"), 1)
        self.assertEqual((self.root / "writes").read_text().splitlines(), ["0 0 0"])
        self.assertFalse((self.root / "servos").exists())
        await self.rt.link.close()
        self.assertTrue((self.root / "tv_closed").exists())

    async def test_timeout_cancels_only_the_press(self):
        (self.root / "flipper_control.py").write_text(FLIPPER)
        (self.root / "slow").touch()
        with patch("tuco.runtime.TV_TIMEOUT", 0.20):
            result = await self.rt.control("tvRemote", button="power")
        self.assertEqual(result["reason"], "Flipper timed out")
        self.assertFalse(result["latched"] or self.rt.journal.latched())
        self.assertFalse((self.root / "presses").exists())
        (self.root / "slow").unlink()
        result = await self.rt.control("tvRemote", button="home")
        self.assertEqual(result["transmission"], "acknowledged")
        self.assertEqual((self.root / "presses").read_text().split()[0], "home")
        self.assertEqual((self.root / "writes").read_text().splitlines(), ["0 0 0"])

    async def test_stop_during_bluetooth_setup(self):
        (self.root / "flipper_control.py").write_text(FLIPPER)
        (self.root / "slow").touch()
        press = asyncio.create_task(self.rt.control("tvRemote", button="power"))
        async with asyncio.timeout(1):
            while not (self.root / "profile.ir").exists():
                await asyncio.sleep(0.005)
        with self.assertRaisesRegex(ValueError, "busy"):
            await self.rt.control("driveThenObserve", action="forward", power=0.2, duration_ms=10)
        with self.assertRaisesRegex(ValueError, "busy"):
            await self.rt.control("tvRemote", button="ok")
        status = await asyncio.wait_for(self.rt.stop(), 0.4)
        self.assertTrue(status["zero_written"] and status["latched"])
        self.assertEqual((await press)["transmission"], "unconfirmed")
        self.assertTrue(self.rt.journal.latched())
        self.assertFalse((self.root / "presses").exists())

    async def test_rare_inspection(self):
        await self.rt.control("observe")
        self.assertFalse((self.root / "front_opened").exists())
        result = await self.rt.control("inspectWithPanTiltCamera", pan=18, tilt=9)
        self.assertTrue(result["ready"], result.get("reason"))
        self.assertEqual(result["camera"], "front")
        self.assertEqual(base64.b64decode(result["jpeg"]), (self.root / "front.jpg").read_bytes())
        pan, tilt, ms, stamp = (self.root / "servos").read_text().split()
        self.assertEqual((pan, tilt, ms), ("1700", "1400", "600"))
        self.assertGreater(result["frame"], float(stamp) + 0.8)
        self.assertEqual((self.root / "writes").read_text().splitlines(), ["0 0 0"])
        async with asyncio.timeout(1):
            while not (self.root / "front_closed").exists():
                await asyncio.sleep(0.01)
        for op in ("observe", "driveThenObserve"):
            fields = {} if op == "observe" else dict(action="forward", power=0.2, duration_ms=2)
            normal = await self.rt.control(op, **fields)
            self.assertEqual(normal["camera"], "main")
            self.assertEqual(base64.b64decode(normal["jpeg"]), (self.root / "fixture.jpg").read_bytes())
            self.assertEqual(normal["commanded_head_deg"], dict(pan=18, tilt=9))

    async def test_turn_and_fresh_frames(self):
        first = await self.rt.control("observe")
        self.assertTrue(first["ready"])
        self.assertFalse(first["range_valid"])
        action = dict(action="turn_right", power=0.2, duration_ms=100)
        result = await self.rt.control("driveThenObserve", **action)
        self.assertTrue(result["ready"], result.get("reason"))
        self.assertGreater(result["frame"], self.rt.stopped)
        self.assertGreater(result["frame"], first["frame"])
        self.assertTrue(result["visual_stability_confirmed"])
        self.assertEqual(result["frames_checked"], 2)
        self.assertGreaterEqual(result["settle_ms"], 1000 / 30 - 1)
        self.assertEqual(
            (self.root / "writes").read_text().splitlines(),
            ["0 0 0", "20.0 -20.0 0.1", "0 0 0"],
        )
        self.assertFalse((self.root / "front_opened").exists())
        self.assertFalse((self.root / "servos").exists())
        await self.rt.link.close()
        self.assertTrue((self.root / "closed").exists())

    async def test_one_continuous_move_preserves_watchdog(self):
        result = await self.rt.control(
            "driveThenObserve", action="forward", power=0.45, duration_ms=1200
        )
        self.assertTrue(result["ready"], result.get("reason"))
        self.assertTrue(result["stop_confirmed"])
        self.assertGreater(result["frame"], self.rt.stopped)
        writes = (self.root / "writes").read_text().splitlines()
        self.assertEqual((writes[0], writes[-1]), ("0 0 0", "0 0 0"))
        self.assertGreaterEqual(len(writes[1:-1]), 3)
        self.assertEqual(len(writes[1:-1]), 1 + result["timings"][0]["refreshes"])
        for line in writes[1:-1]:
            left, right, duration = map(float, line.split())
            self.assertEqual((left, right), (45, 45))
            self.assertTrue(0 < duration <= 0.4)

    async def test_pi_interrupts_without_mac_polling(self):
        action = dict(action="forward", power=0.2, duration_ms=1200)
        turn = asyncio.create_task(self.rt.control("driveThenObserve", **action))
        async with asyncio.timeout(1):
            while "20.0" not in (self.root / "writes").read_text():
                await asyncio.sleep(0.005)
        (self.root / "emergency-stop.latched").touch()
        async with asyncio.timeout(0.3):
            while len((self.root / "writes").read_text().splitlines()) < 3:
                await asyncio.sleep(0.005)
        result = await turn
        self.assertEqual(result["applied"], 1)
        self.assertTrue(result["latched"])
        self.assertTrue(result["pi_estop"])
        self.assertIn("emergency", result["reason"])
        self.assertFalse(result["ready"])
