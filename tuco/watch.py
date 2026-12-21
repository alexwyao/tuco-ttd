"""Read-only camera viewer. The browser only talks to this process on loopback."""

import asyncio
import base64
import json
import secrets
import shlex
import time
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path

from .link import ssh_process
from .service import request, selected

# Separate SSH stdio from the control process. Pull one JPEG at a time so a
# slow link can't accumulate a backlog of old frames. No dashboard imports.
RELAY = """
import socket, sys
with socket.socket(socket.AF_UNIX) as sock:
    sock.connect(sys.argv[1])
    with sock.makefile('rb') as camera:
        while sys.stdin.buffer.read(1) == b'?':
            sock.sendall(b'?')
            header = camera.read(4)
            if len(header) != 4:
                break
            jpeg = camera.read(int.from_bytes(header, 'big'))
            sys.stdout.buffer.write(header + jpeg)
"""


@asynccontextmanager
async def source(root, hardware):
    try:
        info = await request(root, hardware, "watch")
    except ConnectionError as exc:
        raise RuntimeError(
            f"{exc}. Start 'tuco wake' or 'tuco wake --sim' in another terminal."
        ) from exc
    except ValueError as exc:
        raise RuntimeError(f"{exc}. Check that the running daemon supports 'watch'.") from exc
    if hardware == "sim":

        async def simulated():
            packet = await request(root, "sim", "watch")
            return base64.b64decode(packet["jpeg"], validate=True), packet.get("state")

        yield simulated
        return

    command = "cd ~/turbopi && exec .venv/bin/python -Bu -c " + shlex.join([RELAY, info["path"]])
    process = await ssh_process(info["destination"], command)
    updated = 0
    state = None

    async def capture():
        nonlocal updated, state
        process.stdin.write(b"?")
        await process.stdin.drain()
        size = int.from_bytes(await process.stdout.readexactly(4))
        if not 0 < size <= 2**20:
            raise ValueError("invalid preview size")
        jpeg = await process.stdout.readexactly(size)
        # The daemon only returns cached values. Keep the SSH address and path private.
        if "state" in info and time.monotonic() - updated >= 0.06:
            packet = await request(root, hardware, "watch")
            if packet["path"] != info["path"]:
                raise ConnectionError("Pi session changed")
            state = packet["state"]
            updated = time.monotonic()
        return jpeg, state

    try:
        yield capture
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 2)
        except TimeoutError:
            process.kill()
            await process.wait()


class Viewer:
    def __init__(self, hardware, fps=15):
        self.fps = fps
        self.started = time.monotonic()
        self.path = f"/{secrets.token_urlsafe(24)}/"
        camera = "Simulation" if hardware == "sim" else "Logitech C920"
        page = Path(__file__).with_name("watch.html").read_text()
        label = "Main camera" if hardware == "sim" else camera
        self.page = page.replace("{{camera}}", camera).replace("{{source}}", label).encode()
        self.wanted = asyncio.Event()
        self.changed = asyncio.Event()
        self.jpeg = None
        self.telemetry = b""

    async def pump(self, capture):
        loop = asyncio.get_running_loop()
        while True:
            await self.wanted.wait()
            start = loop.time()
            try:
                async with asyncio.timeout(2 if self.jpeg else 10):
                    jpeg, state = await capture()
            except (EOFError, OSError, ValueError) as exc:
                raise RuntimeError("Camera feed ended. Check the daemon and camera connection.") from exc
            if not jpeg.startswith(b"\xff\xd8"):
                raise ValueError("invalid camera JPEG")
            self.jpeg = jpeg
            metadata = dict(state=state, elapsed=int(time.monotonic() - self.started))
            self.telemetry = b"X-Tuco: " + json.dumps(metadata, allow_nan=False).encode() + b"\r\n"
            self.wanted.clear()
            self.changed.set()
            self.changed.clear()
            await asyncio.sleep(max(0, start + 1 / self.fps - loop.time()))

    async def next_frame(self):
        self.wanted.set()
        await self.changed.wait()
        if self.jpeg is None:
            raise EOFError
        return self.jpeg

    def close(self):
        # Unblock pending HTTP requests before the server waits for them to close.
        self.jpeg = None
        self.changed.set()

    async def handle(self, reader, writer):
        try:
            async with asyncio.timeout(3):
                headers = await reader.readuntil(b"\r\n\r\n")
            lines = headers.split(b"\r\n")
            method, target, _ = lines[0].decode("ascii").split()
            host = f"host: 127.0.0.1:{writer.get_extra_info('sockname')[1]}".encode()
            if method != "GET" or host not in (line.lower() for line in lines[1:]):
                target = ""
            if target == self.path:
                await self.reply(writer, "text/html; charset=utf-8", self.page)
            elif target == self.path + "frame.jpg":
                jpeg = await self.next_frame()
                await self.reply(writer, "image/jpeg", jpeg, self.telemetry)
            elif target == self.path + "stream.mjpg":
                await self.reply(writer, "multipart/x-mixed-replace; boundary=tuco", b"")
                while not reader.at_eof():
                    jpeg = await self.next_frame()
                    header = f"--tuco\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}\r\n\r\n"
                    writer.write(header.encode() + jpeg + b"\r\n")
                    async with asyncio.timeout(2):
                        await writer.drain()
            else:
                writer.write(b"HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n")
                await writer.drain()
        except TimeoutError:
            writer.transport.abort()
        except (OSError, EOFError, asyncio.LimitOverrunError, ValueError):
            pass
        finally:
            writer.close()

    @staticmethod
    async def reply(writer, mime, body, extra=b""):
        writer.write(
            f"HTTP/1.1 200 OK\r\nContent-Type: {mime}\r\nConnection: close\r\n".encode()
            + extra
            + b"Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n"
            + b"Cross-Origin-Resource-Policy: same-origin\r\nX-Frame-Options: DENY\r\n\r\n"
            + body
        )
        async with asyncio.timeout(2):
            await writer.drain()


async def watch(root, *, open_browser=True, fps=15):
    hardware = selected(root)
    viewer = Viewer(hardware, fps)
    async with source(root, hardware) as capture:
        server = await asyncio.start_server(viewer.handle, "127.0.0.1", 0, limit=8192)
        async with server:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}{viewer.path}"
            print(
                f"Tuco · {hardware} camera\n{url}\nCtrl+C to close the feed. Tuco stays awake.",
                flush=True,
            )
            try:
                if open_browser:
                    await asyncio.to_thread(webbrowser.open, url)
                await viewer.pump(capture)
            finally:
                viewer.close()
