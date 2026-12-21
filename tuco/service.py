"""One Unix socket request per turn. The client never starts hardware."""

import asyncio
import base64
import json
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
DATA = PROJECT / "data"


def directory(root, hardware):
    return root / "real" if hardware == "real" else root


def selected(root):
    profile = root / ".hardware"
    return profile.read_text().strip() if profile.exists() else "sim"


async def request(root, hardware, op, **fields):
    path = directory(root, hardware) / "tuco.sock"
    try:
        reader, writer = await asyncio.open_unix_connection(path, limit=2**20)
    except (FileNotFoundError, ConnectionRefusedError):
        raise ConnectionError(f"{hardware} daemon offline") from None
    try:
        async with asyncio.timeout(35 if op == "tvRemote" else 12):
            writer.write(
                json.dumps(dict(op=op, hardware=hardware, **fields), allow_nan=False).encode() + b"\n"
            )
            await writer.drain()
            line = await reader.readline()
            if not line:
                raise ConnectionError("daemon disconnected, outcome unknown")
            response = json.loads(line)
            if "error" in response:
                raise ValueError(response["error"])
            return response["ok"]
    finally:
        writer.close()


async def handle(rt, reader, writer, shutdown):
    """Watch the owning socket for cancellation, including loss of the stdio client."""
    drive = lost = op = None
    try:
        async with asyncio.timeout(2):
            payload = json.loads(await reader.readline())
        if payload.pop("hardware", None) != rt.link.hardware:
            raise ValueError("wrong backend")
        op = payload.pop("op")
        if op == "watch":
            # Discovery must not sample the camera or acquire a control turn.
            if payload or rt.closing or not rt.link.connected:
                raise ValueError("preview unavailable")
            if rt.link.hardware == "sim":
                result = dict(jpeg=base64.b64encode(rt.link.latest[1]).decode())
            elif rt.link.preview_path:
                result = dict(destination=rt.link.destination, path=rt.link.preview_path)
            else:
                raise ValueError("Pi preview unavailable")
            result["state"] = rt.watch_state()
        elif op in ("driveThenObserve", "inspectWithPanTiltCamera", "tvRemote"):
            drive = asyncio.create_task(rt.control(op, **payload))
            lost = asyncio.create_task(reader.read(1))
            await asyncio.wait([drive, lost], return_when=asyncio.FIRST_COMPLETED)
            if not drive.done():
                if op == "tvRemote":
                    rt.interrupt.set()
                else:
                    await rt.stop("driver disconnected")
            result = await drive
        else:
            releasing = op == "release" and rt.latched
            result = await rt.control(op, **payload)
            if releasing and not result["latched"]:
                rt.motion_event("released", result["drive_block"])
        reply = dict(ok=result)
    except Exception as exc:
        reply = dict(error=str(exc)[:200] or type(exc).__name__)
        if op == "release":
            rt.motion_event("blocked", "Pi emergency stop" if rt.estop else reply["error"])
    finally:
        if lost:
            lost.cancel()
        if rt.closing:
            shutdown.set()
    try:
        writer.write(json.dumps(reply, allow_nan=False).encode() + b"\n")
        await writer.drain()
    except ConnectionError:
        pass
    finally:
        writer.close()


async def report_motion(events, display):
    while event := await events.get():
        try:
            await asyncio.to_thread(display, *event)
        except (OSError, ValueError):
            # A closed terminal must not affect the robot or client receipts.
            continue


async def serve(
    root,
    hardware="sim",
    enable_motion=False,
    ready=None,
    *,
    on_start=None,
    on_motion=None,
    hd=False,
):
    import fcntl
    import os

    from .link import SSH, Simulation
    from .runtime import Runtime

    if hardware not in ("real", "sim") or (enable_motion and hardware != "real"):
        raise ValueError("--enable-motion requires --hardware real")
    if hardware == "real":
        if not (PROJECT / "pyproject.toml").is_file():
            raise ValueError("real hardware requires an editable install from the Tuco checkout")
        if root.resolve() != DATA:
            raise ValueError("real hardware requires the project's data directory and operator latch")
    folder = directory(root, hardware)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "tuco.sock"
    with (root / "daemon.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("daemon already running") from None
        link = SSH(enable_motion, hd=hd) if hardware == "real" else Simulation(hd=hd)
        rt = Runtime(link, folder)
        shutdown = asyncio.Event()
        heartbeat = reporter = None
        try:
            try:
                await rt.open()
            except BaseException:
                rt.latch("startup failed")
                raise
            server = await asyncio.start_unix_server(
                lambda r, w: handle(rt, r, w, shutdown), path=path, limit=8192, start_serving=False
            )
            async with server:
                os.chmod(path, 0o600)
                profile = root / ".hardware.tmp"
                profile.write_text(hardware)
                profile.replace(root / ".hardware")
                await server.start_serving()
                heartbeat = asyncio.create_task(rt.heartbeat())
                if on_start:
                    on_start(rt, folder)
                else:
                    print("Tuco Mini", json.dumps(rt.status()), flush=True)
                if on_motion:
                    rt.motion_events = asyncio.Queue(maxsize=32)
                    reporter = asyncio.create_task(report_motion(rt.motion_events, on_motion))
                if ready:
                    ready.set()
                await shutdown.wait()
        finally:
            rt.closing = True
            try:
                if not rt.idle.is_set():
                    await rt.stop("shutdown during turn")
                    await rt.idle.wait()
                elif rt.link.connected:
                    await rt.brake()
            except Exception:
                rt.latch("shutdown zero unconfirmed")
                raise
            finally:
                if heartbeat:
                    heartbeat.cancel()
                    await asyncio.gather(heartbeat, return_exceptions=True)
                await rt.link.close()
                rt.journal.db.close()
                if path.is_socket():
                    path.unlink(missing_ok=True)
                if reporter and not reporter.done():
                    await rt.motion_events.put(None)
                    await reporter
