"""Single-owner, interruptible turns. No action queue or worker processes."""

import asyncio
import base64
import io
import json
import sqlite3
import time
import uuid

from PIL import Image

from .pi_session import (
    FRONT_SETTLE_MS,
    LEASE_MS,
    SERVO_MS,
    SETTLE_LIMIT,
    board_error,
    duties,
    servo_targets,
    tv_button,
)

SAMPLE_TIMEOUT = 0.85
TV_TIMEOUT = 30  # Allow cold Bluetooth setup inside the 35 s local request timeout.


def elapsed(start):
    return round((time.monotonic() - start) * 1000, 2)


def validate_jpeg(packet, size):
    with Image.open(io.BytesIO(base64.b64decode(packet["jpeg"], validate=True))) as image:
        if image.format != "JPEG" or image.size != size:
            raise ValueError("unexpected camera image")
        image.load()


class Journal:
    """Save compact receipts and the operator latch, without writing camera data."""

    def __init__(self, directory, hardware):
        self.db = sqlite3.connect(directory / "history.db", timeout=0.1)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS settings(key PRIMARY KEY, value);
            CREATE TABLE IF NOT EXISTS mini_turns(
                id TEXT PRIMARY KEY, started REAL, actions TEXT, receipt TEXT);
        """)
        settings = dict(self.db.execute("SELECT key,value FROM settings"))
        if "hardware" in settings and json.loads(settings["hardware"]) != hardware:
            raise ValueError("hardware directory mismatch")
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO settings VALUES('hardware',?)", (json.dumps(hardware),)
            )

    def latched(self):
        row = self.db.execute("SELECT value FROM settings WHERE key='latched'").fetchone()
        return row is not None and json.loads(row[0]) is not False

    def latch(self, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES('latched',?)", (json.dumps(value),))

    def begin(self, run, actions, *, motion=True):
        # Only motor and servo turns own the durable stop. IR never changes it.
        with self.db:
            if motion:
                self.db.execute("INSERT OR REPLACE INTO settings VALUES('latched','true')")
            self.db.execute(
                "INSERT INTO mini_turns VALUES(?,?,?,NULL)", (run, time.time(), json.dumps(actions))
            )

    def finish(self, run, receipt, *, motion=True):
        with self.db:
            self.db.execute("UPDATE mini_turns SET receipt=? WHERE id=?", (json.dumps(receipt), run))
            if motion and receipt["ready"]:
                self.db.execute("INSERT OR REPLACE INTO settings VALUES('latched','false')")


class Runtime:
    def __init__(self, link, directory):
        self.link = link
        self.journal = Journal(directory, link.hardware)
        self.latched = self.journal.latched()
        self.io = asyncio.Lock()
        self.idle = asyncio.Event()
        self.idle.set()
        self.interrupt = asyncio.Event()
        self.active = self.packet = self.estop = self.head = None
        self.tv_run = None
        self.zero = self.closing = False
        self.stopping = 0
        self.stopped = self.last_frame = 0.0
        self.error = None
        self.motion_events = None
        self.watch_command = None
        self.watch_voltage = None
        self.watch_sampled = 0.0
        self.inspecting = False

    def watch_state(self):
        """Only cached values. Never acquire the control lock or sample for the browser."""
        now = time.monotonic()
        connected = self.link.connected and not self.closing
        locked = self.latched or self.estop or self.stopping
        mode = "drive" if self.link.enabled else "stationary"
        if not connected:
            mode = "offline"
        elif locked:
            mode = "locked"
        elif self.link.hardware == "sim":
            mode = "simulation"
        power = 0 if connected and self.zero else None
        if not connected or locked:
            action = mode
        elif self.watch_command and now < self.watch_command[2]:
            action, power, _ = self.watch_command
        elif not self.zero:
            action = "transition"
        elif self.inspecting:
            action = "inspect"
        elif self.tv_run:
            action = "tv"
        else:
            action = "observe"
        voltage = self.watch_voltage if connected and now - self.watch_sampled < 4 else None
        return dict(mode=mode, action=action, power=power, battery_v=voltage)

    async def open(self):
        await self.link.open()
        await self.brake(timeout=18)
        await self.sample()

    def motion_event(self, event, detail):
        # Never wait on the console in the control loop. Prefer recent events if output stalls.
        events = self.motion_events
        if events is not None:
            if events.full():
                events.get_nowait()
            events.put_nowait((time.time(), event, detail))

    def latch(self, reason):
        self.interrupt.set()
        changed = not self.latched
        self.latched = True
        self.error = reason
        # An active turn already has a durable latch. Do not put disk I/O ahead of its brake.
        if not self.active:
            self.journal.latch(True)
        if changed:
            self.motion_event("locked", reason)

    async def brake(self, timeout=0.5):
        async with self.io:
            self.watch_command = None
            self.zero = False
            try:
                reply = await self.link.exchange("stop", timeout)
                self.stopped = reply["stopped"]
                self.zero = reply["zero_written"] is True
                self.estop = reply["estop"]
                if self.estop:
                    self.latch("Pi emergency stop latched")
                if not self.zero or reply.get("fault"):
                    raise RuntimeError(reply.get("fault") or "zero write unconfirmed")
            except BaseException as exc:
                self.latch(str(exc) or "zero write unconfirmed")
                raise

    async def stop(self, reason="stop"):
        self.stopping += 1
        try:
            try:
                self.latch(reason)
            finally:
                await self.brake()
        finally:
            self.stopping -= 1
        return self.status()

    async def sample(self, *, settle=False):
        # Budget for the final JPEG transfer separately, keeping each exchange bounded.
        deadline = time.monotonic() + (SETTLE_LIMIT + 0.4 if settle else SAMPLE_TIMEOUT)
        while True:
            async with self.io:
                if settle and self.interrupt.is_set():
                    raise RuntimeError(self.error or "interrupted")
                if not self.zero:
                    raise RuntimeError("zero write unconfirmed")
                start = time.monotonic()
                if start >= deadline:
                    raise RuntimeError("post-brake sample timeout")
                timeout = min(SAMPLE_TIMEOUT, deadline - start)
                packet = await self.link.exchange("sample", timeout, settle=settle)
                if not (settle and packet.get("pending")):
                    return self.accept_sample(packet, start)
            # Leave the channel available to stop/manual between Pi sampling intervals.
            await asyncio.sleep(0)

    def accept_sample(self, packet, start):
        # Compare Pi timestamps only to one another. Include the whole round trip in age.
        captured = packet["captured"]
        if not self.stopped < captured <= packet["sent"] or not captured > self.last_frame:
            raise RuntimeError("stale, repeated or pre-brake frame")
        if not packet["sampled"] <= packet["sent"]:
            raise RuntimeError("invalid telemetry timestamp")
        packet["stamp"] = start - (packet["sent"] - captured)
        packet["telemetry"] = start - (packet["sent"] - packet["sampled"])
        validate_jpeg(packet, (640, 360))
        self.last_frame = captured
        self.packet = packet
        self.watch_voltage = packet["battery_v"]
        self.watch_sampled = packet["telemetry"]
        self.estop = packet["estop"]
        if self.estop:
            self.latch("Pi emergency stop latched")
        if not 0 <= elapsed(packet["stamp"]) < 600:
            raise RuntimeError("camera stale")
        return packet

    def block(self):
        if not self.link.connected or self.closing:
            return "offline"
        if self.latched or self.stopping:
            return self.error or "stop latched"
        if not self.link.enabled:
            return "motion disabled"
        if not self.zero:
            return "zero write unconfirmed"
        p = self.packet
        if not p or p["captured"] <= self.stopped:
            return "fresh frame required"
        if not 0 <= elapsed(p["stamp"]) < 600:
            return "camera stale"
        if not 0 <= elapsed(p["telemetry"]) < 350:
            return "board telemetry stale"
        return board_error(p["board_ready"], p["sensors"], p["estop"])

    def status(self):
        real = self.link.hardware == "real"
        block = "busy" if self.active or self.tv_run else self.block()
        return dict(
            runtime="mini",
            hardware=self.link.hardware,
            camera="main" if real else "fixture",
            commanded_head_deg=self.head,
            connected=self.link.connected,
            physical_motion_enabled=real
            and self.link.enabled
            and self.link.connected
            and not self.latched
            and not self.closing,
            active=self.active or self.tv_run,
            tv_enabled=True,
            zero_written=self.zero,
            latched=self.latched,
            pi_estop=self.estop,
            drive_block=block,
            ready=block is None,
        )

    def observation(self):
        p = self.packet
        sensors = p["sensors"]
        mm = sensors.get("distance_mm")
        valid = (
            sensors.get("range_status") == "ok"
            and type(mm) is int
            and 20 <= mm <= 4000
            and 0 <= elapsed(p["telemetry"]) < 350
        )
        return dict(
            frame=p["captured"],
            captured_at=p["wall"] - (p["sent"] - p["captured"]),
            frame_age_ms=elapsed(p["stamp"]),
            range_valid=valid,
            range_mm=mm if valid else None,
            battery_v=p["battery_v"],
            board_ready=p["board_ready"],
            jpeg=p["jpeg"],
        )

    async def heartbeat(self):
        while not self.closing and self.link.connected:
            await asyncio.sleep(1)
            if self.closing or not self.idle.is_set() or self.stopping:
                continue
            try:
                async with self.io:
                    state = await self.link.exchange("ping", 0.5)
                self.watch_voltage = state.get("battery_v")
                self.watch_sampled = time.monotonic()
                self.estop = state["estop"]
                if not self.latched and (self.estop or not state["camera_ok"]):
                    await self.stop("Pi emergency stop latched" if state["estop"] else "camera stalled")
            except Exception as exc:
                self.latch(str(exc) or "Pi heartbeat lost")
                return

    def check(self):
        if self.interrupt.is_set():
            raise RuntimeError(self.error or "interrupted")
        if reason := self.block():
            raise RuntimeError(reason)

    async def pulse(self, action, info):
        async with self.io:
            self.check()
            start = time.monotonic()
            self.zero = False
            frame = self.packet["captured"]
            reply = await self.link.exchange("drive", 0.4, action=action, frame=frame)
            if "error" in reply:
                self.estop = reply.get("estop")
                self.zero = reply.get("zero_written") is True
                self.latch(reply["error"])
                raise RuntimeError(reply["error"])
            if (
                reply.get("written") is not True
                or reply.get("frame") != frame
                or reply.get("duration_ms") != action["duration_ms"]
                or (reply.get("left"), reply.get("right")) != duties(action)
            ):
                raise RuntimeError(reply.get("error", "drive unconfirmed"))
            info["applied"] += 1
            self.watch_command = (action["action"], action["power"], start + action["duration_ms"] / 1000)
            timing = dict(ack_ms=elapsed(start))
            info["timings"].append(timing)
        start = time.monotonic()
        end = start + action["duration_ms"] / 1000
        # An extended move requires a live controller. The Pi fixes the end time at dispatch.
        remaining = action["duration_ms"] > LEASE_MS
        while remaining:
            try:
                await asyncio.wait_for(self.interrupt.wait(), 0.16)
            except TimeoutError:
                pass
            async with self.io:
                if self.interrupt.is_set() or time.monotonic() >= end:
                    raise RuntimeError(self.error or "movement expired before refresh")
                seq = timing.get("refreshes", 0) + 1
                ack = await self.link.exchange("renew", 0.18, frame=frame, seq=seq)
                if "error" in ack:
                    self.estop = ack.get("estop")
                    self.zero = ack.get("zero_written") is True
                    self.latch(ack["error"])
                    raise RuntimeError(ack["error"])
                if (
                    ack.get("frame") != frame
                    or ack.get("seq") != seq
                    or type(ack.get("final")) is not bool
                    or ack.get("written") is not True
                ):
                    raise RuntimeError("motor refresh unconfirmed")
                timing["refreshes"] = seq
                remaining = not ack["final"]
        try:
            await asyncio.wait_for(self.interrupt.wait(), max(0, end - time.monotonic()))
        except TimeoutError:
            pass
        if self.interrupt.is_set():
            raise RuntimeError("interrupted")
        timing["hold_ms"] = elapsed(start)
        start = time.monotonic()
        await self.brake()
        timing["brake_ms"] = elapsed(start)

    async def front_request(self, op, **fields):
        async with self.io:
            if self.interrupt.is_set() and op != "front_close":
                raise RuntimeError("inspection interrupted")
            if op in ("front_open", "aim"):
                self.check()
            reply = await self.link.exchange(op, 0.65, **fields)
            if "error" in reply:
                if "zero_written" in reply:
                    self.zero = reply["zero_written"] is True
                    self.estop = reply["estop"]
                    self.latch(reply["error"])
                raise RuntimeError(reply["error"])
            return reply

    async def wait_front(self, op, timeout, **fields):
        deadline = time.monotonic() + timeout
        while True:
            start = time.monotonic()
            reply = await self.front_request(op, **fields)
            if not reply.get("pending"):
                return start, reply
            if time.monotonic() >= deadline:
                raise RuntimeError("no fresh pan/tilt camera frame")
            await asyncio.sleep(0.05)

    async def inspect_front(self, pose, info):
        try:
            if (await self.front_request("front_open")).get("opened") is not True:
                raise RuntimeError("front camera unavailable")
            _, state = await self.wait_front("front_ready", 4)
            if state.get("available") is not True:
                raise RuntimeError("front camera unavailable")
            # USB startup can outlive the original clearance frame. Recheck before the only write.
            await self.sample()
            frame = self.packet["captured"]
            self.head = None
            ack = await self.front_request("aim", frame=frame, **pose)
            if (
                ack.get("written") is not True
                or ack.get("frame") != frame
                or any(ack.get(k) != v for k, v in pose.items())
            ):
                raise RuntimeError("servo write unconfirmed")
            self.head = dict(pose)
            info.update(applied=1, commanded_head_deg=self.head)
            try:
                await asyncio.wait_for(self.interrupt.wait(), (SERVO_MS + FRONT_SETTLE_MS) / 1000)
            except TimeoutError:
                pass
            start, shot = await self.wait_front("front_frame", 1, settled=ack["settled"])
            age = shot["sent"] - shot["captured"]
            if shot["camera"] != "front" or not ack["settled"] < shot["captured"] <= shot["sent"]:
                raise RuntimeError("invalid post-servo frame")
            validate_jpeg(shot, (640, 480))
        finally:
            # A stop also closes the secondary camera at the Pi.
            if self.link.connected:
                await self.front_request("front_close")
        await self.sample()
        self.check()
        age_ms = elapsed(start - age)
        if not 0 <= age_ms < 600:
            raise RuntimeError("front camera stale")
        info.update(frame=shot["captured"], captured_at=shot["wall"] - age, frame_age_ms=age_ms)
        return shot["jpeg"]

    async def run_turn(self, action, *, inspection=False):
        if inspection:
            if set(action) != {"pan", "tilt"}:
                raise ValueError("supply only pan and tilt")
            servo_targets(**action)
            record = dict(action="inspectWithPanTiltCamera", duration_ms=SERVO_MS, **action)
        else:
            duties(action)
            record = action
        if self.latched or not self.link.enabled or not self.zero or not self.link.connected:
            raise ValueError(self.block() or "unavailable")
        start = time.monotonic()
        self.active = uuid.uuid4().hex
        info = dict(
            run=self.active,
            requested=1,
            requested_ms=record["duration_ms"],
            applied=0,
            timings=[],
            outcome="blocked",
        )
        self.journal.begin(self.active, [record])  # Preserve the existing journal format.
        self.inspecting = inspection
        try:
            await self.sample()
            info["preflight_ms"] = elapsed(start)
            if inspection:
                jpeg = await self.inspect_front(action, info)
            else:
                await self.pulse(action, info)
                mark = time.monotonic()
                packet = await self.sample(settle=True)
                info["timings"][0]["frame_ms"] = elapsed(mark)
                info.update(
                    settle_ms=packet["settle_ms"],
                    frames_checked=packet["frames_checked"],
                    settle_trace=packet["settle_trace"],
                    visual_stability_confirmed=packet["visual_stability_confirmed"],
                )
                self.check()
            info["outcome"] = "done"
        except BaseException as exc:
            info["reason"] = str(exc) or type(exc).__name__
            if not self.interrupt.is_set():
                if self.zero or not self.link.connected:
                    self.latch(info["reason"])
                else:
                    await self.stop(info["reason"])
            if not isinstance(exc, Exception):
                raise
        finally:
            self.inspecting = False
            self.watch_command = None
            run, self.active = self.active, None
            ok = info["outcome"] == "done" and self.zero and not self.latched
            info.update(ready=ok, stop_confirmed=self.zero, elapsed_ms=elapsed(start))
            try:
                self.journal.finish(run, info)
            except sqlite3.Error:
                self.latch("receipt storage failed")
                raise
        # The journal keeps per-frame diagnostics. Only send the summary over MCP.
        info.pop("settle_trace", None)
        if not ok:
            info["instruction"] = "End trial. Do not retry."
        if ok and inspection:
            return self.status() | info | dict(camera="front", jpeg=jpeg)
        if ok:
            info.update(self.observation())
        return self.status() | info

    async def send_tv(self, button, deadline):
        # Only tv_start transmits. Polling leaves the shared transport available to stop.
        op, args = "tv_start", {"button": button}
        while True:
            async with self.io:
                if self.interrupt.is_set() or self.closing or time.monotonic() >= deadline:
                    await self.link.exchange("tv_cancel", 0.65)
                    if self.interrupt.is_set() or self.closing:
                        raise RuntimeError("TV request cancelled")
                    raise TimeoutError("Flipper timed out")
                reply = await self.link.exchange(op, 0.65, **args)
            if reply.get("pending") is not True:
                return reply
            op, args = "tv_poll", {}
            await asyncio.sleep(0.06)

    async def tv_preview(self, ack):
        # This image is optional and never supplies a drive preflight frame.
        await asyncio.sleep(0.35)
        async with self.io:
            if self.interrupt.is_set() or self.closing:
                return {}
            start = time.monotonic()
            shot = await self.link.exchange("tv_frame", SAMPLE_TIMEOUT)
        if "error" in shot:
            raise RuntimeError(shot["error"])
        age = shot["sent"] - shot["captured"]
        age_ms = elapsed(start - age)
        if not ack < shot["captured"] <= shot["sent"] or not 0 <= age_ms < 600:
            raise RuntimeError("no fresh post-press Logitech frame")
        validate_jpeg(shot, (640, 360))
        return dict(
            frame=shot["captured"],
            captured_at=shot["wall"] - age,
            frame_age_ms=age_ms,
            jpeg=shot["jpeg"],
        )

    async def press_tv(self, button):
        if not self.link.connected:
            raise ValueError("Pi offline")
        start = time.monotonic()
        run = uuid.uuid4().hex
        self.journal.begin(run, [dict(action="tvRemote", button=button)], motion=False)
        self.tv_run = run
        info = dict(run=run, button=button, transmission="unconfirmed", outcome="failed")
        preview = {}
        try:
            reply = await self.send_tv(button, start + TV_TIMEOUT)
            if "error" in reply:
                raise RuntimeError(reply["error"])
            ack = reply.get("acknowledged_at")
            if type(ack) not in (int, float) or not ack > 0:
                raise RuntimeError("invalid Flipper acknowledgement")
            info["transmission"] = "simulated" if self.link.hardware == "sim" else "acknowledged"
            info["outcome"] = "done"
            preview = await self.tv_preview(ack)
        except BaseException as exc:
            key = "preview_error" if info["outcome"] == "done" else "reason"
            info[key] = str(exc) or type(exc).__name__
            # A lost SSH channel affects the entire robot. BLE errors affect only this press.
            if not self.link.connected and not self.latched:
                self.latch("Pi connection lost")
            if not isinstance(exc, Exception):
                raise
        finally:
            self.tv_run = None
            info["elapsed_ms"] = elapsed(start)
            self.journal.finish(run, info, motion=False)
        return self.status() | info | preview

    async def control(self, op, **fields):
        if op in ("stop", "manual"):
            return await self.stop(op)
        if fields and op not in ("driveThenObserve", "inspectWithPanTiltCamera", "tvRemote"):
            raise ValueError("unexpected arguments")
        if op == "status" and (
            not self.idle.is_set() or self.stopping or not self.link.connected or not self.zero
        ):
            return self.status()
        if not self.idle.is_set() or self.stopping or self.closing:
            raise ValueError("busy or shutting down")
        self.idle.clear()
        self.interrupt.clear()
        try:
            if op == "shutdown":
                self.closing = True
                return {"shutting_down": True}
            if op == "tvRemote":
                return await self.press_tv(tv_button(fields))
            if op in ("driveThenObserve", "inspectWithPanTiltCamera"):
                return await self.run_turn(fields, inspection=op == "inspectWithPanTiltCamera")
            if op not in ("observe", "status", "release"):
                raise ValueError("unknown command")
            if op == "release":
                await self.brake()
            await self.sample()
            if op == "release":
                p = self.packet
                if (
                    self.interrupt.is_set()
                    or not 0 <= elapsed(p["telemetry"]) < 350
                    or board_error(p["board_ready"], p["sensors"], p["estop"])
                ):
                    raise RuntimeError("release blocked")
                self.journal.latch(False)
                self.latched = False
                self.error = None
            return self.status() | (self.observation() if op == "observe" else {})
        except Exception as exc:
            if self.active or op in ("observe", "status", "release"):
                self.active = None
                self.latch(str(exc) or type(exc).__name__)
            raise
        finally:
            self.idle.set()
