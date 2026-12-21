import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from tuco.link import SSH, Simulation
from tuco.pi_session import duties, servo_targets
from tuco.runtime import Runtime
from tuco.service import request, serve

ONE = dict(action="forward", power=0.2, duration_ms=2)
LONG = ONE | dict(duration_ms=400)


class Rig(Simulation):
    hardware = "real"  # Test both interlocks without ever opening SSH.

    def __init__(self):
        super().__init__()
        self.ops = []
        self.writes = []
        self.moving = asyncio.Event()
        self.data = super().read()
        self.fail_zero = False

    def read(self):
        return self.data

    def write_wheels(self, left, right, duration=0):
        self.writes.append((left, right, duration))
        if duration:
            self.moving.set()
        return duration > 0 or not self.fail_zero

    async def exchange(self, op, timeout, **fields):
        self.ops.append(op)
        return await super().exchange(op, timeout, **fields)


class PiGuard(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()
        self.pi = self.rig.session
        self.pi.handle("stop")
        self.frame = self.pi.handle("sample")["captured"]

    def test_tv_validates_buttons_independently_of_motion(self):
        for args in ({}, {"button": "raw"}, {"button": "ok", "repeat": 3}):
            self.assertIn("error", self.pi.handle("tv_start", **args))
        self.pi.zero = False
        self.assertIn("acknowledged_at", self.pi.handle("tv_start", button="ok"))
        self.pi.zero = True
        self.pi.estop = lambda: True
        self.assertIn("acknowledged_at", self.pi.handle("tv_start", button="ok"))

    def test_ping_measures_age_after_camera_read(self):
        with patch("time.monotonic", side_effect=[20.0, 20.001]):
            self.assertTrue(self.pi.handle("ping")["camera_ok"])
        for stamp in (19.5, 21.0):
            self.pi.camera = Mock(latest=(stamp, self.rig.jpeg))
            with patch("time.monotonic", return_value=20.0):
                self.assertFalse(self.pi.handle("ping")["camera_ok"])

    def test_servo_bounds_and_polarity(self):
        self.assertEqual(servo_targets(0, 0), {2: 1500, 1: 1500})
        self.assertEqual(servo_targets(-90, 0), {2: 500, 1: 1500})
        self.assertEqual(servo_targets(90, 0), {2: 2500, 1: 1500})
        self.assertEqual(servo_targets(-63, -36), {2: 800, 1: 1900})
        self.assertEqual(servo_targets(0, 81), {2: 1500, 1: 600})
        self.assertEqual(servo_targets(0, -36), {2: 1500, 1: 1900})
        self.assertEqual(servo_targets(63, 27), {2: 2200, 1: 1200})
        for pan, tilt in [(91, 0), (-91, 0), (0, -37), (0, 82), (True, 0), (0, 1.5)]:
            with self.assertRaises(ValueError):
                servo_targets(pan, tilt)

    def test_servo_rechecks_estop(self):
        self.rig.set_targets = Mock()
        self.pi.handle("front_open")
        self.addCleanup(self.pi.close_front)
        frame = self.pi.handle("sample")["captured"]
        self.pi.estop = lambda: True
        result = self.pi.handle("aim", frame=frame, pan=0, tilt=0)
        self.assertIn("emergency", result["error"])
        self.rig.set_targets.assert_not_called()

    def test_directions_expiry_and_replay(self):
        for name, values in zip(
            ("forward", "reverse", "turn_left", "turn_right"),
            [(20, 20), (-20, -20), (-20, 20), (20, -20)],
            strict=True,
        ):
            self.assertEqual(duties(ONE | dict(action=name)), values)
        self.pi.handle("drive", action=LONG, frame=self.frame)
        self.assertEqual(self.rig.writes[-1], (20, 20, 0.4))
        self.assertIn("error", self.pi.handle("drive", action=ONE, frame=self.frame))
        self.assertEqual(self.rig.writes[-1], (0, 0, 0))

    def test_pi_enforces_bounds_independently(self):
        for change in [
            dict(duration_ms=True),
            dict(duration_ms=1.5),
            dict(duration_ms=2001),
            dict(action="turn_left", duration_ms=401),
            dict(action="turn_right", duration_ms=401),
            dict(action="reverse", duration_ms=401),
            dict(power=0),
            dict(power=True),
            dict(power=float("nan")),
            dict(power=0.81),
            dict(action="other"),
            dict(unknown=0),
        ]:
            frame = self.pi.handle("sample")["captured"]
            self.assertIn("error", self.pi.handle("drive", action=ONE | change, frame=frame))
        self.assertFalse(self.rig.moving.is_set())

    def test_expired_telemetry(self):
        self.pi.latest["sampled"] -= 0.36
        self.assertIn("error", self.pi.handle("drive", action=ONE, frame=self.frame))
        self.assertFalse(self.rig.moving.is_set())

    def test_stop_revokes_sample(self):
        self.pi.handle("stop")
        self.assertIn("error", self.pi.handle("drive", action=ONE, frame=self.frame))
        self.assertFalse(self.rig.moving.is_set())

    def test_hardware_opt_in(self):
        self.pi.enabled = False
        self.assertIn("error", self.pi.handle("drive", action=ONE, frame=self.frame))
        self.assertFalse(self.rig.moving.is_set())

    def test_estop_between_sample_and_write(self):
        self.pi.estop = lambda: True
        self.assertIn("error", self.pi.handle("drive", action=ONE, frame=self.frame))
        self.assertFalse(self.rig.moving.is_set())

    def test_mid_pulse_power_alarm(self):
        self.pi.handle("drive", action=LONG, frame=self.frame)
        self.rig.data["low_voltage"] = 1
        self.pi.guard()
        self.assertEqual(self.rig.writes[-1], (0, 0, 0))
        self.assertIn("power", self.pi.handle("stop")["fault"])

    def test_refresh_keeps_absolute_deadline_and_cannot_restart(self):
        start = self.frame + 0.01
        with patch("time.monotonic", return_value=start) as clock:
            move = LONG | dict(duration_ms=800)
            self.pi.handle("drive", action=move, frame=self.frame)
            for i in range(1, 4):
                clock.return_value = start + i * 0.16
                reply = self.pi.handle("renew", frame=self.frame, seq=i)
                self.assertEqual(reply["final"], i == 3)
                left, right, duration = self.rig.writes[-1]
                self.assertEqual((left, right), (20, 20))
                self.assertAlmostEqual(duration, min(0.4, 0.8 - i * 0.16))
            rejected = self.pi.handle("renew", frame=self.frame, seq=4)
            self.assertIn("error", rejected)
            self.assertTrue(rejected["zero_written"])
            self.assertEqual(self.rig.writes[-1], (0, 0, 0))

    def test_refresh_rejects_bad_or_revoked_state(self):
        for case in ("stop", "late", "expired", "watchdog", "duplicate", "frame", "camera", "estop"):
            with self.subTest(case=case):
                rig = Rig()
                pi = rig.session
                pi.handle("stop")
                frame = pi.handle("sample")["captured"]
                pi.handle("drive", action=LONG | dict(duration_ms=2000), frame=frame)
                if case == "stop":
                    pi.handle("stop")
                elif case in ("late", "expired"):
                    pi.motion["expires"] = time.monotonic() + (0.02 if case == "late" else -0.01)
                elif case == "watchdog":
                    rig.watchdog_stop = dict(reason="deadline", written=True)
                elif case == "duplicate":
                    self.assertTrue(pi.handle("renew", frame=frame, seq=1)["written"])
                elif case == "frame":
                    frame += 1
                elif case == "camera":
                    pi.camera = Mock(latest=(frame - 1, rig.jpeg))
                elif case == "estop":
                    pi.estop = lambda: True
                count = len(rig.writes)
                reply = pi.handle("renew", frame=frame, seq=1)
                self.assertIn("error", reply)
                self.assertTrue(reply["zero_written"])
                self.assertIsNone(pi.motion)
                self.assertTrue(all(w == (0, 0, 0) for w in rig.writes[count:]))

    def test_sample_waits_for_new_pi_timestamp(self):
        camera = Mock()
        camera.latest = (self.frame, b"old")
        self.pi.camera = camera
        from unittest.mock import patch

        def update(_):
            camera.latest = (time.monotonic(), self.rig.jpeg)

        with patch("tuco.pi_session.time.sleep", side_effect=update) as pause:
            self.pi.handle("stop")
            self.assertGreater(self.pi.handle("sample")["captured"], self.pi.stopped)
            pause.assert_called_once()


class Turn(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.rig = Rig()
        self.rt = Runtime(self.rig, self.path)
        self.addCleanup(self.rt.journal.db.close)
        await self.rt.open()
        self.rig.ops.clear()
        self.rig.writes.clear()

    async def test_tv_is_independent_of_drive(self):
        self.rig.enabled = self.rig.session.enabled = False
        with self.assertRaises(ValueError):
            await self.rt.control("tvRemote", button="home", repeats=3)
        self.assertEqual(self.rig.ops, [])
        result = await self.rt.control("tvRemote", button="mute")
        self.assertEqual(result["transmission"], "acknowledged")
        self.assertEqual(result["outcome"], "done")
        self.assertEqual(result["drive_block"], "motion disabled")
        self.assertFalse(result["physical_motion_enabled"] or result["latched"])
        self.assertEqual(self.rig.ops, ["tv_start", "tv_frame"])
        self.assertEqual(self.rig.writes, [])
        receipt = self.rt.journal.db.execute("SELECT receipt FROM mini_turns").fetchone()[0]
        self.assertEqual(json.loads(receipt)["button"], "mute")
        self.assertNotIn("jpeg", receipt)
        await self.rt.stop()
        self.rig.ready = False
        self.rig.session.estop = lambda: True
        self.rig.writes.clear()
        result = await self.rt.control("tvRemote", button="power")
        self.assertEqual(result["transmission"], "acknowledged")
        self.assertTrue(result["latched"] and self.rt.journal.latched())
        self.assertFalse(result["physical_motion_enabled"])
        self.assertEqual(self.rig.writes, [])
        with self.assertRaises(ValueError):
            await self.rt.control("driveThenObserve", **ONE)

    async def test_tv_rejects_pre_ack_image_without_repeating(self):
        send = AsyncMock(return_value={"acknowledged_at": time.monotonic() + 10})
        with patch.object(self.rt, "send_tv", send):
            result = await self.rt.control("tvRemote", button="power")
        send.assert_awaited_once()
        self.assertEqual(result["transmission"], "acknowledged")
        self.assertEqual(result["outcome"], "done")
        self.assertIn("preview_error", result)
        self.assertNotIn("jpeg", result)
        self.assertFalse(result["latched"])

    async def test_inspection_requires_motion_opt_in_and_valid_pose(self):
        op = "inspectWithPanTiltCamera"
        for fields in [
            dict(pan=20),
            dict(pan=91, tilt=0),
            dict(pan=0, tilt=False),
            dict(pan=0, tilt=0, actions=[ONE]),
        ]:
            with self.assertRaises(ValueError):
                await self.rt.control(op, **fields)
        self.rig.enabled = False
        with self.assertRaises(ValueError):
            await self.rt.control(op, pan=0, tilt=0)
        self.assertFalse(self.rig.ops)

    async def test_stop_interrupts_servo_wait_and_excludes_driving(self):
        inspection = asyncio.create_task(self.rt.control("inspectWithPanTiltCamera", pan=30, tilt=9))
        async with asyncio.timeout(1):
            while "aim" not in self.rig.ops:
                await asyncio.sleep(0.005)
        with self.assertRaisesRegex(ValueError, "busy"):
            await self.rt.control("driveThenObserve", **ONE)
        await self.rt.control("stop")
        result = await asyncio.wait_for(inspection, 0.2)
        self.assertFalse(result["ready"])
        self.assertTrue(self.rt.journal.latched())
        self.assertNotIn("jpeg", result)
        self.assertIsNone(self.rig.session.front)
        self.assertFalse(self.rig.moving.is_set())
        self.assertEqual(self.rig.ops.count("aim"), 1)

    async def test_missing_front_camera_no_servo_or_fallback(self):
        self.rig.session.front_factory = Mock(side_effect=OSError("camera unavailable"))
        result = await self.rt.control("inspectWithPanTiltCamera", pan=0, tilt=0)
        self.assertFalse(result["ready"])
        self.assertNotIn("jpeg", result)
        self.assertNotIn("aim", self.rig.ops)
        self.assertFalse(self.rig.writes)

    async def test_servo_failure_latches_and_closes_camera(self):
        self.rig.set_targets = Mock(return_value=False)
        result = await self.rt.control("inspectWithPanTiltCamera", pan=18, tilt=9)
        self.assertFalse(result["ready"])
        self.assertIn("servo write failed", result["reason"])
        self.assertTrue(self.rt.journal.latched())
        self.assertIsNone(self.rig.session.front)
        self.rig.set_targets.assert_called_once_with({2: 1700, 1: 1400}, duration_ms=600)

    async def test_frame_before_servo_deadline_is_rejected(self):
        original = self.rig.exchange

        async def stale(op, timeout, **fields):
            reply = await original(op, timeout, **fields)
            if op == "front_frame":
                reply["captured"] = fields["settled"]
            return reply

        self.rig.exchange = stale
        result = await self.rt.control("inspectWithPanTiltCamera", pan=5, tilt=0)
        self.assertFalse(result["ready"])
        self.assertIn("invalid post-servo frame", result["reason"])
        self.assertNotIn("jpeg", result)
        self.assertIsNone(self.rig.session.front)

    async def test_only_final_sample_checks_stability(self):
        self.rig.exchange = AsyncMock(wraps=self.rig.exchange)
        result = await self.rt.control("driveThenObserve", **ONE)
        self.assertEqual(self.rig.ops, ["sample", "drive", "stop", "sample"])
        samples = [
            call.kwargs["settle"]
            for call in self.rig.exchange.await_args_list
            if call.args[0] == "sample"
        ]
        self.assertEqual(samples, [False, True])
        self.assertEqual(self.rig.writes, [(20, 20, 0.002), (0, 0, 0)])
        self.assertTrue(result["ready"])
        self.assertGreater(result["frame"], self.rt.stopped)
        self.assertIn("frame_ms", result["timings"][-1])
        receipt = json.loads(self.rt.journal.db.execute("SELECT receipt FROM mini_turns").fetchone()[0])
        self.assertEqual(receipt["requested_ms"], 2)
        self.assertTrue(receipt["visual_stability_confirmed"])
        self.assertEqual(receipt["frames_checked"], 2)
        self.assertEqual(receipt["settle_ms"], result["settle_ms"])
        first, second = receipt["settle_trace"]
        self.assertIsNone(first["changed"])
        self.assertEqual(second["changed"], 0)
        self.assertGreaterEqual(second["edges"], 10)
        self.assertNotIn("settle_trace", result)
        self.assertNotIn("jpeg", receipt)

    async def test_stop_during_visual_check(self):
        original = self.rig.exchange
        waiting = asyncio.Event()

        async def pending(op, timeout, **fields):
            if fields.get("settle"):
                waiting.set()
                await asyncio.sleep(0)
                return {"pending": True}
            return await original(op, timeout, **fields)

        self.rig.exchange = pending
        turn = asyncio.create_task(self.rt.control("driveThenObserve", **ONE))
        await asyncio.wait_for(waiting.wait(), 1)
        self.assertTrue(self.rt.zero)
        stopped = await asyncio.wait_for(self.rt.control("stop"), 0.2)
        result = await asyncio.wait_for(turn, 0.2)
        self.assertTrue(stopped["zero_written"])
        self.assertTrue(result["latched"])
        self.assertFalse(result["ready"])
        self.assertNotIn("jpeg", result)
        self.assertTrue(self.rt.journal.latched())
        self.assertEqual(self.rig.writes, [(20, 20, 0.002), (0, 0, 0), (0, 0, 0)])

    async def test_uncertain_image_is_distinct_from_failed_braking(self):
        with patch("tuco.pi_session.thumbnail", return_value=bytes(160 * 90)):
            result = await self.rt.control("driveThenObserve", **ONE)
        self.assertTrue(result["ready"])
        self.assertTrue(result["stop_confirmed"])
        self.assertFalse(result["visual_stability_confirmed"])
        self.assertGreaterEqual(result["settle_ms"], 700)
        receipt = json.loads(self.rt.journal.db.execute("SELECT receipt FROM mini_turns").fetchone()[0])
        self.assertEqual(len(receipt["settle_trace"]), result["frames_checked"])
        self.assertEqual(receipt["settle_trace"][-1]["edges"], 0)
        self.assertIn("jpeg", result)
        self.assertFalse(self.rt.journal.latched())
        self.assertEqual(self.rig.ops.count("drive"), 1)
        fresh = await self.rt.control("observe")
        self.assertGreater(fresh["frame"], result["frame"])
        self.assertNotIn("visual_stability_confirmed", fresh)

    async def test_complete_validation_before_dispatch(self):
        with self.assertRaises(ValueError):
            await self.rt.control("drive", **ONE)
        for bad in [
            dict(actions=[ONE]),
            ONE | {"power": False},
            ONE | {"duration_ms": -1},
            LONG | {"duration_ms": 2001},
            ONE | dict(action="reverse", duration_ms=401),
        ]:
            with self.assertRaises(ValueError):
                await self.rt.control("driveThenObserve", **bad)
        self.assertEqual(self.rig.ops, [])

    async def test_sonar_informational(self):
        for value, valid in [(None, False), (65535, False), (30, True)]:
            self.rig.data["distance_mm"] = value
            result = await self.rt.control("driveThenObserve", **ONE)
            self.assertTrue(result["ready"])
            self.assertEqual(result["range_valid"], valid)

    async def test_unconfirmed_zero_ends_move(self):
        self.rig.fail_zero = True
        result = await self.rt.control("driveThenObserve", **ONE)
        self.assertFalse(result["stop_confirmed"])
        self.assertTrue(result["latched"])
        self.assertEqual(self.rig.ops, ["sample", "drive", "stop"])
        self.assertTrue(self.rt.journal.latched())

    async def test_short_move_detects_estop_at_brake(self):
        self.rig.session.estop = self.rig.moving.is_set
        result = await self.rt.control("driveThenObserve", **ONE)
        self.assertTrue(result["pi_estop"])
        self.assertTrue(result["latched"])
        self.assertTrue(result["stop_confirmed"])
        self.assertFalse(result["ready"])
        self.assertEqual(self.rig.ops, ["sample", "drive", "stop"])

    async def test_repeated_frame_after_stop(self):
        original = self.rig.exchange

        async def stale(op, timeout, **fields):
            reply = await original(op, timeout, **fields)
            if op == "sample" and self.rig.moving.is_set():
                reply["captured"] = self.rt.stopped
            return reply

        self.rig.exchange = stale
        result = await self.rt.control("driveThenObserve", **ONE)
        self.assertFalse(result["ready"])
        self.assertEqual(result["applied"], 1)
        self.assertTrue(result["stop_confirmed"])
        self.assertTrue(self.rt.journal.latched())
        self.assertNotIn("jpeg", result)

    async def test_ownership_interrupt_and_persistent_latch(self):
        first = asyncio.create_task(self.rt.control("driveThenObserve", **LONG))
        await asyncio.wait_for(self.rig.moving.wait(), 1)
        self.assertTrue(self.rt.journal.latched())
        with self.assertRaisesRegex(ValueError, "busy"):
            await self.rt.control("driveThenObserve", **ONE)
        await self.rt.control("manual")
        result = await asyncio.wait_for(first, 0.2)
        self.assertFalse(result["ready"])
        self.assertEqual(self.rig.writes, [(20, 20, 0.4), (0, 0, 0)])
        other = Runtime(Rig(), self.path)
        self.addCleanup(other.journal.db.close)
        await other.open()
        self.assertTrue(other.latched)
        with self.assertRaises(ValueError):
            await other.control("driveThenObserve", **ONE)
        other.link.session.estop = lambda: True
        with self.assertRaises(RuntimeError):
            await other.control("release")
        self.assertTrue(other.journal.latched())
        other.link.session.estop = lambda: False
        self.assertTrue((await other.control("release"))["ready"])

    async def test_power_interlock_during_continuous_move(self):
        first = asyncio.create_task(
            self.rt.control("driveThenObserve", **(ONE | dict(duration_ms=1200)))
        )
        await asyncio.wait_for(self.rig.moving.wait(), 1)
        self.rig.ready = False
        result = await first
        self.assertEqual(result["applied"], 1)
        self.assertTrue(result["latched"])
        self.assertFalse(result["ready"])
        self.assertIn("board offline", result["reason"])
        self.assertEqual(self.rig.writes[-1], (0, 0, 0))

    async def test_stop_interrupts_continuous_move(self):
        original = self.rig.exchange
        refreshed = asyncio.Event()

        async def track(op, timeout, **fields):
            reply = await original(op, timeout, **fields)
            if op == "renew":
                refreshed.set()
            return reply

        self.rig.exchange = track
        owner = asyncio.create_task(
            self.rt.control("driveThenObserve", **(ONE | dict(duration_ms=2000)))
        )
        await asyncio.wait_for(refreshed.wait(), 1)
        stopped = await asyncio.wait_for(self.rt.control("stop"), 0.2)
        result = await asyncio.wait_for(owner, 0.2)
        self.assertTrue(stopped["zero_written"] and stopped["latched"])
        self.assertEqual((result["requested"], result["applied"]), (1, 1))
        self.assertFalse(result["ready"])
        self.assertEqual(self.rig.writes, [(20, 20, 0.4), (20, 20, 0.4), (0, 0, 0)])
        self.assertTrue(self.rt.journal.latched())

    async def test_observation_only_and_power(self):
        self.rig.enabled = False
        state = await self.rt.control("observe")
        self.assertFalse(state["physical_motion_enabled"])
        self.assertIn("jpeg", state)
        with self.assertRaises(ValueError):
            await self.rt.control("driveThenObserve", **ONE)
        self.rig.enabled = True
        self.rig.data["low_voltage"] = 1
        result = await self.rt.control("driveThenObserve", **ONE)
        self.assertFalse(result["ready"])
        self.assertFalse(self.rig.moving.is_set())

    async def test_link_loss_does_not_acknowledge_stop(self):
        async def lost(op, timeout, **fields):
            if op == "drive":
                self.rig.connected = False
                raise TimeoutError
            return await Simulation.exchange(self.rig, op, timeout, **fields)

        self.rig.exchange = lost
        result = await self.rt.control("driveThenObserve", **ONE)
        self.assertFalse(result["stop_confirmed"])
        self.assertFalse(result["ready"])
        self.assertTrue(result["latched"])

    async def test_refresh_lost_does_not_retry_or_report_success(self):
        original = self.rig.exchange

        async def lost(op, timeout, **fields):
            if op == "renew":
                self.rig.connected = False
                raise ConnectionError("lost refresh")
            return await original(op, timeout, **fields)

        self.rig.exchange = lost
        result = await self.rt.control("driveThenObserve", **(LONG | dict(duration_ms=2000)))
        self.assertFalse(result["ready"] or result["stop_confirmed"])
        self.assertTrue(result["latched"])
        self.assertEqual(self.rig.writes, [(20, 20, 0.4)])
        self.assertNotIn("jpeg", result)

    async def test_exchange_timeout_kills_stream(self):
        with patch.dict("os.environ", {"TUCO_SSH": "robot.invalid"}):
            link = SSH(True)
        link.connected = True
        link.process = Mock(stdout=asyncio.StreamReader(), stdin=Mock())
        link.process.stdin.drain = AsyncMock()
        with self.assertRaises(TimeoutError):
            await link.exchange("drive", 0.01)
        self.assertFalse(link.connected)
        link.process.stdin.close.assert_called_once()
        with self.assertRaises(ConnectionError):
            await link.exchange("stop", 0.1)


class Daemon(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        ready = asyncio.Event()
        self.task = asyncio.create_task(serve(self.root, ready=ready))
        await asyncio.wait_for(ready.wait(), 2)

    async def asyncTearDown(self):
        await request(self.root, "sim", "shutdown")
        await asyncio.wait_for(self.task, 2)
        self.assertFalse((self.root / "tuco.sock").exists())

    async def wait_for_state(self, key, value):
        async with asyncio.timeout(1):
            while (await request(self.root, "sim", "status"))[key] != value:
                await asyncio.sleep(0.005)

    async def test_stop_from_another_client(self):
        owner = asyncio.create_task(
            request(self.root, "sim", "driveThenObserve", **(LONG | dict(duration_ms=2000)))
        )
        await asyncio.sleep(0.02)
        self.assertTrue((await request(self.root, "sim", "status"))["active"])
        result = await request(self.root, "sim", "stop")
        self.assertTrue(result["latched"])
        self.assertTrue(result["zero_written"])
        self.assertEqual((await owner)["applied"], 1)

    async def test_socket_disconnect(self):
        _, writer = await asyncio.open_unix_connection(self.root / "tuco.sock")
        writer.write(
            json.dumps(
                dict(op="driveThenObserve", hardware="sim", **(LONG | dict(duration_ms=2000)))
            ).encode()
            + b"\n"
        )
        await writer.drain()
        await asyncio.sleep(0.02)
        writer.close()
        await writer.wait_closed()
        await self.wait_for_state("latched", True)
        await self.wait_for_state("active", None)

    async def test_no_fallback_and_exclusive_lock(self):
        with self.assertRaises(ConnectionError):
            await request(self.root, "real", "observe")
        with self.assertRaises(RuntimeError):
            await serve(self.root)
        with self.assertRaises(ValueError):
            await serve(self.root, "sim", True)
