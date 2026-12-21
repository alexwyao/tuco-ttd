"""Two transports for the same bounded Pi command protocol."""

import asyncio
import io
import json
import os
import shlex
import threading
import time
from concurrent.futures import Future
from pathlib import Path

from PIL import Image, ImageDraw

from .pi_session import Session


async def ssh_process(destination, command):
    return await asyncio.create_subprocess_exec(
        "ssh",
        "-T",
        "-oBatchMode=yes",
        "-oForwardAgent=no",
        "-oClearAllForwardings=yes",
        "-oStrictHostKeyChecking=yes",
        "-oConnectTimeout=6",
        "-oServerAliveInterval=3",
        "-oServerAliveCountMax=2",
        "--",
        destination,
        command,
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        limit=2**20,
    )


class SSH:
    hardware = "real"
    connected = False
    process = None
    preview_path = None

    def __init__(self, enabled, *, hd=False):
        self.enabled = enabled
        self.hd = hd
        self.destination = os.environ.get("TUCO_SSH")
        if (
            not self.destination
            or self.destination.startswith("-")
            or any(c.isspace() or not c.isprintable() for c in self.destination)
        ):
            raise ValueError("TUCO_SSH must be a single SSH host alias or user@host")

    async def open(self):
        source = Path(__file__).with_name("pi_session.py").read_text()
        command = f"cd ~/turbopi && exec .venv/bin/python -Bu -c {shlex.quote(source)}"
        if self.enabled:
            command += " --enable-motion"
        if self.hd:
            command += " --hd"
        self.process = await ssh_process(self.destination, command)
        self.connected = True

    async def exchange(self, op, timeout, **fields):
        if not self.connected:
            raise ConnectionError("Pi offline")
        try:
            async with asyncio.timeout(timeout):
                self.process.stdin.write(
                    json.dumps(dict(op=op, **fields), allow_nan=False).encode() + b"\n"
                )
                await self.process.stdin.drain()
                line = await self.process.stdout.readline()
                if not line:
                    raise ConnectionError("Pi session ended. Check SSH, camera and UART ownership.")
                response = json.loads(line)
                if "preview_path" in response:
                    self.preview_path = response.pop("preview_path")
                return response
        except BaseException:
            # A late response must never be interpreted as the next command's acknowledgement.
            self.connected = False
            self.process.stdin.close()
            raise

    async def close(self):
        self.connected = False
        if self.process:
            self.process.stdin.close()
            try:
                await asyncio.wait_for(self.process.wait(), 3)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()


class SimFront:
    """Produce a distinct synthetic image only on the optional inspection path."""

    def __init__(self):
        self.quit = threading.Event()
        self.pose = None

    def capture(self):
        self.quit.wait()

    @property
    def latest(self):
        image = Image.new("RGB", (640, 480), "#472348")
        ImageDraw.Draw(image).text(
            (25, 190), f"SIM / FRONT / PWM {self.pose}", font_size=24, fill="white"
        )
        buf = io.BytesIO()
        image.save(buf, "JPEG")
        return time.monotonic(), buf.getvalue()


class SimTV:
    def start(self, button, allowed):
        ack = Future()
        ack.set_result(time.monotonic())
        return ack


class Simulation:
    """Synthetic camera and UART acknowledgements. No model of distance or traction."""

    hardware = "sim"
    enabled = ready = True
    connected = False
    battery = 7.7

    def __init__(self, *, hd=False):
        scale = 2 if hd else 1
        image = Image.new("RGB", (640 * scale, 360 * scale), "#192f43")
        ImageDraw.Draw(image).text(
            (40 * scale, 150 * scale), "TUCO  /  SIMULATION", fill="white", font_size=46 * scale
        )
        buf = io.BytesIO()
        image.save(buf, "JPEG")
        self.jpeg = buf.getvalue()
        self.session = Session(
            self,
            self,
            self,
            self.enabled,
            estop=lambda: False,
            front_factory=SimFront,
            tv=SimTV(),
            hd=hd,
        )

    @property
    def latest(self):
        return time.monotonic(), self.jpeg

    def read(self):
        return dict(low_voltage=0, range_status="ok", distance_mm=900)

    def poll(self):
        pass

    def set_targets(self, positions, duration_ms):
        self.session.front.pose = positions
        return True

    def write_wheels(self, left, right, duration=0):
        return True

    async def open(self):
        self.connected = True

    async def exchange(self, op, timeout, **fields):
        return self.session.handle(op, **fields)

    async def close(self):
        self.connected = False
