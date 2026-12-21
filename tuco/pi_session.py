"""Self-contained Pi endpoint, run from memory over a single SSH connection."""

import asyncio
import base64
import io
import json
import math
import select
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

try:
    from PIL import Image
except ImportError:
    # Some Pi dashboard environments provide OpenCV instead of Pillow.
    import cv2
    import numpy as np

    Image = None

SIGNS = {"forward": (1, 1), "reverse": (-1, -1), "turn_left": (-1, 1), "turn_right": (1, -1)}
FORWARD_MS = 2000
SHORT_MS = 400
LEASE_MS = 400  # Independent UART worker accepts deadlines no more than 410 ms ahead.

TV_BUTTONS = (
    "power", "ok", "up", "down", "left", "right", "volume_up", "volume_down",
    "mute", "settings", "back", "home",
)


def tv_button(fields):
    if (
        set(fields) != {"button"}
        or type(fields["button"]) is not str
        or fields["button"] not in TV_BUTTONS
    ):
        raise ValueError("expected one TV button")
    return fields["button"]


class FlipperTV:
    """Keep BLE off the Pi command loop. Reuse the dashboard's link, never its HTTP server."""

    def __init__(self):
        self.link = self.loop = self.thread = None

    def start(self, button, allowed):
        if self.loop is None:
            from flipper_control import FlipperLink

            self.link = FlipperLink()
            self.loop = asyncio.new_event_loop()
            self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
            self.thread.start()
        return asyncio.run_coroutine_threadsafe(self.press(button, allowed), self.loop)

    async def press(self, button, allowed):
        # Only the Pi operator supplies the profile. MCP accepts a button name only.
        profile = Path("tv_navigation.ir").read_text(encoding="utf-8")
        if f"name: {button}" not in profile.splitlines():
            raise ValueError("button missing from tv_navigation.ir")
        async with self.link.session() as client:
            remote = await self.link.prepare_remote(client, content=profile)
            # A cold Bluetooth connection can outlive the requesting client.
            if not allowed():
                raise RuntimeError("TV request expired")
            await remote.send(button)
            return time.monotonic()

    def close(self):
        if self.loop is not None:
            closing = asyncio.run_coroutine_threadsafe(self.link.close(), self.loop)
            try:
                closing.result(timeout=1.5)
            except Exception:
                closing.cancel()
            finally:
                self.loop.call_soon_threadsafe(self.loop.stop)
                self.thread.join(timeout=0.2)
                if not self.thread.is_alive():
                    self.loop.close()


SETTLE_LIMIT = 0.700
# Yield the command channel roughly once per nominal Logitech frame while waiting.
SAMPLE_SLICE = 1 / 30
# Stagger the samples across rows, leaving a one-pixel border for the Laplacian.
SAMPLE_POINTS = tuple(i for i in range(161, 160 * 90 - 161, 7) if i % 160 not in (0, 159))


def navigation_jpeg(jpeg):
    """Reduce a 720p capture only on the control path. Never change its timestamp."""
    if Image is None:
        frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_REDUCED_COLOR_2)
        if frame is None:
            raise ValueError("invalid Logitech image")
        if frame.shape[:2] == (180, 320):
            return jpeg  # Camera stayed at 360p. The Mac validates the original.
        if frame.shape[:2] != (360, 640):
            raise ValueError("unexpected Logitech resolution")
        ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 90])
        if not ok:
            raise ValueError("Logitech resize failed")
        return encoded.tobytes()
    with Image.open(io.BytesIO(jpeg), formats=["JPEG"]) as image:
        if image.size == (640, 360):
            return jpeg
        if image.size != (1280, 720):
            raise ValueError("unexpected Logitech resolution")
        image.draft("RGB", (640, 360))
        output = io.BytesIO()
        image.save(output, "JPEG", quality=90)
        return output.getvalue()


def thumbnail(jpeg):
    """Decode luminance at quarter resolution, keeping the original JPEG for the client."""
    if Image is None:
        gray = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_REDUCED_GRAYSCALE_4)
        if gray is None or gray.shape != (90, 160):
            raise ValueError("invalid Logitech image")
        return gray.tobytes()
    with Image.open(io.BytesIO(jpeg), formats=["JPEG"]) as image:
        image.draft("L", (160, 90))
        if image.size != (160, 90) or image.mode != "L":
            raise ValueError("invalid Logitech image")
        return image.tobytes()


class Stability:
    """One final brake. Only compare distinct post-brake camera reads."""

    def __init__(self, stopped):
        self.stopped = self.stamp = stopped
        self.previous = None
        self.trace = []

    def check(self, stamp, jpeg):
        if stamp <= self.stamp:
            return False
        gray = thumbnail(jpeg)
        self.stamp = stamp
        samples = bytes(gray[i] for i in SAMPLE_POINTS)
        mean = sum(samples) / len(samples)
        contrast = math.sqrt(max(0, sum(v * v for v in samples) / len(samples) - mean * mean))
        changed = None
        if self.previous is not None:
            # Match global exposure without aligning landmarks or amplifying flat-field noise.
            prior, old_mean, old_contrast = self.previous
            gain = (
                min(2.0, max(0.5, contrast / old_contrast)) if min(contrast, old_contrast) >= 8 else 1.0
            )
            expected = [mean + gain * (v - old_mean) for v in range(256)]
            changed = sum(abs(v - expected[u]) > 10 for u, v in zip(prior, samples, strict=True))
        self.previous = samples, mean, contrast

        # Score sharpness on the unmodified frame, including the first read.
        edges = 0
        for i in SAMPLE_POINTS:
            center = gray[i]
            laplacian = 4 * center - gray[i - 1] - gray[i + 1] - gray[i - 160] - gray[i + 160]
            edges += abs(laplacian) >= 48
        self.trace.append(
            dict(
                ms=round((stamp - self.stopped) * 1000, 2),
                changed=changed,
                edges=edges,
                mean=round(mean, 2),
                contrast=round(contrast, 2),
            )
        )
        return changed is not None and changed <= 40 and edges >= 10


SERVO_MS = 600
# The 10 Hz USB camera can still be delivering blurred frames at the end of the command.
FRONT_SETTLE_MS = 200
PAN_LIMIT = 90
TILT_MIN, TILT_MAX = -36, 81


def servo_targets(pan, tilt):
    """Absolute nominal degrees, positive left/up. Pi PWM channels 2 (pan) and 1 (tilt)."""
    if (
        type(pan) is not int
        or type(tilt) is not int
        or abs(pan) > PAN_LIMIT
        or not TILT_MIN <= tilt <= TILT_MAX
    ):
        raise ValueError(f"expected integer pan ±{PAN_LIMIT} and tilt {TILT_MIN}..{TILT_MAX}")
    return {2: round(1500 + pan * 100 / 9), 1: round(1500 - tilt * 100 / 9)}


def open_front():
    from dashboard import FRONT_CAMERA, Camera

    return Camera(FRONT_CAMERA, size=(640, 480), fps=10)


def duties(action):
    if type(action) is not dict or action.keys() != {"action", "power", "duration_ms"}:
        raise ValueError("expected action, power, duration_ms")
    name, power, ms = action["action"], action["power"], action["duration_ms"]
    if type(name) is not str or name not in SIGNS:
        raise ValueError("invalid action")
    if type(power) not in (int, float) or not 0 < power <= 0.8:
        raise ValueError("power must be in (0, 0.8]")
    limit = FORWARD_MS if name == "forward" else SHORT_MS
    if type(ms) is not int or not 1 <= ms <= limit:
        raise ValueError(f"{name} duration_ms must be an integer in [1, {limit}]")
    left, right = SIGNS[name]
    return left * power * 100, right * power * 100


def board_error(ready, sensors, estop):
    if estop:
        return "Pi emergency stop latched"
    if ready is not True:
        return "motor board offline"
    if sensors.get("low_voltage") != 0:
        return "power alarm or missing power status"


class Session:
    """A wheel command consumes one observation. Only a confirmed zero ends the pulse."""

    def __init__(
        self, board, camera, sensors, enabled, estop=None, front_factory=open_front, tv=None, *, hd=False
    ):
        self.board, self.camera, self.sensors = board, camera, sensors
        self.hd = hd
        self.enabled = enabled
        self.front_factory = front_factory
        self.front = self.front_thread = self.settled = None
        self.estop = estop or Path("emergency-stop.latched").exists
        self.latest = self.fault = None
        self.motion = None
        self.stability = None
        self.stopped = self.previous = 0.0
        self.zero = False
        self.tv = tv
        self.tv_job = self.tv_token = None
        self.tv_expires = 0.0

    def cancel_tv(self):
        self.tv_token = None
        if self.tv_job is not None:
            self.tv_job.cancel()
            self.tv_job = None

    def television(self, op, fields):
        if op == "tv_cancel":
            self.cancel_tv()
            return {"cancelled": True}
        if op == "tv_frame":
            stamp, jpeg = self.camera.latest
            if not jpeg:
                return {"error": "no Logitech image"}
            if self.hd:
                jpeg = navigation_jpeg(jpeg)
            return dict(
                captured=stamp,
                sent=time.monotonic(),
                wall=time.time(),
                jpeg=base64.b64encode(jpeg).decode(),
            )
        if self.tv is None:
            return {"error": "no TV adapter"}
        if op == "tv_start":
            if self.tv_job is not None:
                return {"error": "TV remote busy"}
            button = tv_button(fields)
            token = self.tv_token = object()

            def allowed():
                return self.tv_token is token and time.monotonic() < self.tv_expires

            self.tv_expires = time.monotonic() + 0.75
            self.tv_job = self.tv.start(button, allowed)
        elif self.tv_job is None or fields:
            return {"error": "no matching TV request"}
        if self.tv_job.done():
            job, self.tv_job = self.tv_job, None
            self.tv_token = None
            return {"acknowledged_at": job.result()}
        if time.monotonic() >= self.tv_expires:
            self.cancel_tv()
            return {"error": "TV request expired"}
        self.tv_expires = time.monotonic() + 0.75
        return {"pending": True}

    def close_front(self):
        if self.front is not None:
            self.front.quit.set()
            self.front = self.settled = None

    def inspect(self, op, fields):
        # Never wait for USB startup or servo travel in the command loop. Stop stays available.
        if not self.enabled or not self.zero or self.fault or self.estop():
            raise ValueError("inspection blocked")
        if op == "front_open":
            if self.front or (self.front_thread and self.front_thread.is_alive()):
                raise ValueError("front camera busy")
            self.front = self.front_factory()
            self.front_thread = threading.Thread(target=self.front.capture, daemon=True)
            self.front_thread.start()
            return {"opened": True}
        if self.front is None:
            raise ValueError("front camera closed")
        stamp, jpeg = self.front.latest
        if not jpeg or not 0 <= time.monotonic() - stamp < 0.5:
            return {"pending": True}
        if op == "front_ready":
            return {"available": True}
        if self.settled is None or fields["settled"] != self.settled:
            raise ValueError("missing servo acknowledgement")
        if stamp <= self.settled:
            return {"pending": True}
        state = self.telemetry()
        error = board_error(state["board_ready"], state["sensors"], state["estop"])
        if error:
            raise ValueError(error)
        return dict(
            camera="front",
            captured=stamp,
            jpeg=base64.b64encode(jpeg).decode(),
            wall=time.time(),
            sent=time.monotonic(),
        )

    def brake(self):
        self.motion = None
        self.cancel_tv()
        self.close_front()
        self.stability = None
        self.latest = None
        self.zero = self.board.write_wheels(0, 0) is True
        self.stopped = time.monotonic()
        return dict(zero_written=self.zero, stopped=self.stopped, fault=self.fault, estop=self.estop())

    def telemetry(self):
        sampled = time.monotonic()
        self.board.poll()
        return dict(
            sampled=sampled,
            sensors=self.sensors.read(),
            board_ready=self.board.ready,
            battery_v=self.board.battery if self.board.ready else None,
            estop=self.estop(),
        )

    def guard(self):
        """Poll locally during motion, independently of network round trips and UART expiry."""
        state = self.telemetry()
        self.fault = board_error(state["board_ready"], state["sensors"], state["estop"])
        stamp, jpeg = self.camera.latest
        now = time.monotonic()
        if not jpeg or not 0 <= now - stamp < 0.5:
            self.fault = "camera stalled"
        if self.motion and now >= self.motion["expires"]:
            self.fault = "motor refresh expired"
        if self.fault and not self.brake()["zero_written"]:
            raise RuntimeError("interlock zero unconfirmed")

    def renew(self, frame, seq):
        """Only the current, unexpired move may continue at its original duty and deadline."""
        move = self.motion
        if (
            not move
            or self.zero
            or self.fault
            or not self.enabled
            or frame != move["frame"]
            or type(seq) is not int
            or seq != move["seq"] + 1
        ):
            raise ValueError(self.fault or "invalid motor refresh")
        self.guard()
        if self.fault:
            raise ValueError(self.fault)
        if getattr(self.board, "watchdog_stop", None) != move["watchdog"]:
            raise ValueError("UART watchdog stopped motion")
        now = time.monotonic()
        # Leave margin for the motor RPC. Never restart a wheel command after a missed refresh.
        if now + 0.05 >= move["expires"]:
            raise ValueError("late motor refresh")
        duration = min(LEASE_MS / 1000, move["end"] - now)
        if not self.board.write_wheels(move["left"], move["right"], duration=duration):
            raise ValueError("UART motor refresh failed")
        final = move["end"] - now <= LEASE_MS / 1000
        move.update(seq=seq, expires=now + duration)
        if final:
            self.motion = None
        return dict(written=True, frame=frame, seq=seq, final=final)

    def sample(self, settle=False):
        deadline = time.monotonic() + 0.45
        if settle:
            if self.stability is None:
                self.stability = Stability(self.stopped)
            deadline = self.stopped + SETTLE_LIMIT
            yield_at = time.monotonic() + SAMPLE_SLICE
        metrics = {}
        reduced_stamp = reduced = None
        while True:
            stamp, jpeg = self.camera.latest
            now = time.monotonic()
            if stamp > max(self.stopped, self.previous) and jpeg:
                if self.hd:
                    if stamp != reduced_stamp:
                        reduced_stamp, reduced = stamp, navigation_jpeg(jpeg)
                    jpeg = reduced
                if not settle:
                    break
                stable = self.stability.check(stamp, jpeg)
                if stable or now >= deadline:
                    metrics = dict(
                        settle_ms=round((time.monotonic() - self.stopped) * 1000, 2),
                        frames_checked=len(self.stability.trace),
                        settle_trace=self.stability.trace,
                        visual_stability_confirmed=stable and stamp <= deadline,
                    )
                    break
            elif now >= deadline:
                raise RuntimeError("no new Logitech frame")
            if settle and now >= yield_at and deadline - now > 0.010:
                return {"pending": True}
            time.sleep(min(0.002, deadline - now))
        state = self.telemetry()
        if not 0 <= time.monotonic() - stamp < 0.5:
            raise RuntimeError("stale camera")
        self.stability = None
        self.previous = stamp
        self.latest = dict(state, captured=stamp)
        return dict(
            self.latest,
            jpeg=base64.b64encode(jpeg).decode(),
            wall=time.time(),
            sent=time.monotonic(),
            **metrics,
        )

    def handle(self, op, **fields):
        sample, self.latest = self.latest, None
        if op == "stop":
            result = self.brake()
            self.fault = None
            return result
        if op == "ping":
            self.board.poll()
            stamp = self.camera.latest[0]
            return dict(
                estop=self.estop(),
                camera_ok=0 <= time.monotonic() - stamp < 0.5,
                battery_v=self.board.battery if self.board.ready else None,
            )
        if op == "sample" and self.zero:
            return self.sample(settle=fields.get("settle", False))
        if op in ("tv_start", "tv_poll", "tv_cancel", "tv_frame"):
            try:
                return self.television(op, fields)
            except Exception as exc:
                self.cancel_tv()
                return {"error": str(exc)[:180] or type(exc).__name__}
        if self.tv_job is not None:
            return {"error": "TV remote busy"}
        if op == "front_close":
            self.close_front()
            return {"closed": True}
        if op in ("front_open", "front_ready", "front_frame"):
            try:
                return self.inspect(op, fields)
            except (KeyError, ValueError, ImportError, OSError, RuntimeError) as exc:
                return {"error": str(exc)}
        try:
            if op == "renew":
                return self.renew(fields["frame"], fields["seq"])
            if op not in ("drive", "aim") or not self.enabled or not self.zero or self.fault:
                raise ValueError("motion disabled or unconfirmed stop")
            if not sample or sample["captured"] != fields["frame"]:
                raise ValueError("expired or duplicate motion")
            if op == "aim":
                targets = servo_targets(fields["pan"], fields["tilt"])
                if self.front is None or self.settled is not None:
                    raise ValueError("inspection unavailable")
                stamp, jpeg = self.front.latest
                if not jpeg or not 0 <= time.monotonic() - stamp < 0.5:
                    raise ValueError("front camera stale")
            else:
                if self.front is not None:
                    raise ValueError("inspection in progress")
                action = fields["action"]
                left, right = duties(action)
            now = self.telemetry()
            for data in (sample, now):
                error = board_error(data["board_ready"], data["sensors"], data["estop"])
                if error:
                    raise ValueError(error)
            start = time.monotonic()
            if not 0 <= start - sample["sampled"] < 0.35 or not 0 <= start - sample["captured"] < 0.6:
                raise ValueError("expired Pi observation")
            if op == "aim":
                if self.board.set_targets(targets, duration_ms=SERVO_MS) is not True:
                    raise ValueError("UART servo write failed")
                self.settled = time.monotonic() + (SERVO_MS + FRONT_SETTLE_MS) / 1000
                return dict(
                    written=True,
                    frame=sample["captured"],
                    settled=self.settled,
                    pan=fields["pan"],
                    tilt=fields["tilt"],
                )
            ms = action["duration_ms"]
            self.zero = False
            if ms > LEASE_MS:
                self.motion = dict(
                    frame=sample["captured"],
                    seq=0,
                    left=left,
                    right=right,
                    end=start + ms / 1000,
                    expires=start + LEASE_MS / 1000,
                    watchdog=getattr(self.board, "watchdog_stop", None),
                )
            if not self.board.write_wheels(left, right, duration=min(ms, LEASE_MS) / 1000):
                raise ValueError("UART motor write failed")
            return dict(written=True, frame=sample["captured"], left=left, right=right, duration_ms=ms)
        except (KeyError, TypeError, ValueError) as exc:
            return dict(self.brake(), error=str(exc))


def preview(listener, camera):
    """One private reader. Never touch the session, UART or control pipe."""
    with listener:
        while not camera.quit.is_set():
            try:
                client, _ = listener.accept()
                with client:
                    previous = 0
                    while client.recv(1) == b"?" and not camera.quit.is_set():
                        stamp, jpeg = camera.latest
                        while stamp == previous and 0 <= time.monotonic() - stamp < 0.5:
                            if camera.quit.wait(0.002):
                                return
                            stamp, jpeg = camera.latest
                        if not jpeg or not 0 <= time.monotonic() - stamp < 0.5:
                            break
                        client.sendall(len(jpeg).to_bytes(4, "big") + jpeg)
                        previous = stamp
            except OSError:
                # A viewer can go away halfway through a frame.
                continue


def open_preview(camera, folder):
    path = str(Path(folder) / "camera.sock")
    listener = socket.socket(socket.AF_UNIX)
    try:
        listener.bind(path)
        listener.listen(1)
        threading.Thread(target=preview, args=(listener, camera), daemon=True).start()
    except BaseException:
        listener.close()
        raise
    return path


def main():
    import subprocess

    from dashboard import MAIN_CAMERA, Camera, MotorBoard, Sensors

    flags = sys.argv[1:]
    if flags not in ([], ["--enable-motion"], ["--hd"], ["--enable-motion", "--hd"]):
        raise ValueError("unexpected Pi session options")
    if (
        subprocess.run(
            ["systemctl", "--user", "is-active", "turbopi"], capture_output=True
        ).stdout.strip()
        != b"inactive"
    ):
        raise RuntimeError("dashboard must be inactive")
    if subprocess.run(["fuser", "/dev/ttyAMA0"], capture_output=True).returncode != 1:
        raise RuntimeError("UART in use")
    hd = "--hd" in flags
    camera = Camera(MAIN_CAMERA, size=(1280, 720) if hd else (640, 360), fps=30, mjpeg=True)
    sensors = Sensors()
    thread = threading.Thread(target=camera.capture, daemon=True)
    thread.start()
    board = session = folder = None
    try:
        deadline = time.monotonic() + 5
        while not camera.latest[1]:
            if time.monotonic() > deadline:
                raise RuntimeError("camera unavailable")
            time.sleep(0.05)
        try:
            folder = tempfile.TemporaryDirectory(dir="/tmp")
            preview_path = open_preview(camera, folder.name)
        except (OSError, RuntimeError):
            preview_path = None  # Optional viewer unavailable.
        board = MotorBoard()
        session = Session(
            board,
            camera,
            sensors,
            "--enable-motion" in flags,
            tv=FlipperTV(),
            hd=hd,
        )
        idle = time.monotonic() + 5
        while time.monotonic() < idle:
            if not select.select([sys.stdin], [], [], 5 if session.zero else 0.05)[0]:
                if not session.zero:
                    session.guard()
                continue
            line = sys.stdin.readline()
            if not line:
                break
            response = session.handle(**json.loads(line))
            if preview_path:
                response["preview_path"] = preview_path
                preview_path = None
            print(json.dumps(response, allow_nan=False), flush=True)
            idle = time.monotonic() + 5
    finally:
        camera.quit.set()
        if session:
            session.cancel_tv()
            session.close_front()
        if board:
            board.close()
        if session and session.tv:
            session.tv.close()
        thread.join(timeout=1)
        if folder:
            folder.cleanup()


if __name__ == "__main__":
    main()
