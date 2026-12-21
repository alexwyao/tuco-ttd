"""Exercise Mini end to end over stdio with an isolated simulated daemon."""

import asyncio
import base64
import io
import json
import sqlite3
import sys
import tempfile
import tomllib
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image

from tuco.link import Simulation
from tuco.mcp import server
from tuco.runtime import Runtime
from tuco.service import request, serve


def assert_centerline(test, data):
    with Image.open(io.BytesIO(base64.b64decode(data))) as image:
        test.assertEqual(image.size, (640, 360))
        test.assertEqual(image.format, "JPEG")
        for y in (221, 347):
            cyan = [x for x in range(image.width) if min(image.getpixel((x, y))[1:]) > 200]
            test.assertEqual(cyan, [319, 320])
        for y in (41, 230):  # Above the guide and in a dash gap.
            test.assertLess(image.getpixel((320, y))[1], 100)


class CompactReceipt(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.move = dict(action="forward", power=0.2, duration_ms=2)
        rt = Runtime(Simulation(), self.root)
        self.addCleanup(rt.journal.db.close)
        self.addAsyncCleanup(rt.link.close)
        await rt.open()
        self.full = await rt.control("driveThenObserve", **self.move)

    async def test_journal_image_and_photo_reference(self):
        full = self.full
        with closing(sqlite3.connect(self.root / "history.db")) as db:
            row = db.execute("SELECT receipt FROM mini_turns WHERE id=?", (full["run"],)).fetchone()
            journal = json.loads(row[0])

        app = server(self.root)
        with patch("tuco.mcp.request", return_value=full.copy()):
            result = await app.call_tool("driveThenObserve", self.move)
        self.assertFalse(result.isError)
        meta = json.loads(result.content[0].text)
        self.assertGreaterEqual(meta.pop("server_ms"), 0)
        omitted = {
            "timings",
            "preflight_ms",
            "elapsed_ms",
            "settle_ms",
            "frames_checked",
            "requested_ms",
        }
        for key in omitted:
            self.assertEqual(journal[key], full[key])
        omitted.update({"runtime", "tv_enabled", "commanded_head_deg", "jpeg"})
        self.assertEqual(meta, {k: v for k, v in full.items() if k not in omitted})
        assert_centerline(self, result.content[1].data)
        ref = {k: meta[k] for k in ("frame", "captured_at")}
        saved = await app.call_tool("rememberFrame", ref)
        path = self.root / json.loads(saved.content[0].text)["path"]
        self.assertEqual(path.read_bytes(), base64.b64decode(full["jpeg"]))

    async def test_front_and_failed_views_stay_unmarked(self):
        app = server(self.root)
        for name, args, change in (
            ("inspectWithPanTiltCamera", dict(pan=0, tilt=0), dict(camera="front")),
            ("driveThenObserve", self.move, dict(ready=False, outcome="blocked")),
        ):
            with self.subTest(name=name), patch("tuco.mcp.request", return_value=self.full | change):
                result = await app.call_tool(name, args)
                self.assertEqual(result.content[1].data, self.full["jpeg"])

    async def test_tv_success_independent_of_motion_readiness(self):
        app = server(self.root, "real")
        result = self.full | dict(
            hardware="real",
            camera="main",
            ready=False,
            drive_block="motion disabled",
            transmission="acknowledged",
            button="home",
        )
        with patch("tuco.mcp.request", return_value=result.copy()):
            reply = await app.call_tool("tvRemote", {"button": "home"})
        self.assertFalse(reply.isError)
        self.assertEqual(reply.content[1].data, result["jpeg"])
        result.pop("jpeg")
        result.update(ready=True, drive_block=None, outcome="blocked", transmission="unconfirmed")
        with patch("tuco.mcp.request", return_value=result):
            reply = await app.call_tool("tvRemote", {"button": "home"})
        self.assertTrue(reply.isError)
        self.assertEqual(len(reply.content), 1)

    async def test_unrenderable_image_keeps_receipt(self):
        app = server(self.root)
        response = self.full | dict(jpeg="YWJj")
        with patch("tuco.mcp.request", return_value=response):
            result = await app.call_tool("driveThenObserve", self.move)
        self.assertFalse(result.isError)
        self.assertEqual(json.loads(result.content[0].text)["run"], self.full["run"])
        self.assertEqual(result.content[1].data, "YWJj")

    async def test_full_receipt_on_unexpected_status(self):
        # Exercise the hardware response shape using only the synthetic result.
        real = self.full | dict(hardware="real", camera="main", physical_motion_enabled=True)
        real["commanded_head_deg"] = dict(pan=12, tilt=0)
        app = server(self.root, "real")
        with patch("tuco.mcp.request", return_value=real.copy()):
            result = await app.call_tool("driveThenObserve", self.move)
        meta = json.loads(result.content[0].text)
        self.assertNotIn("timings", meta)
        assert_centerline(self, result.content[1].data)
        self.assertEqual(meta["commanded_head_deg"], real["commanded_head_deg"])
        for change in (
            dict(ready=False, outcome="blocked", reason="stop", instruction="End trial. Do not retry."),
            dict(visual_stability_confirmed=False),
            dict(stop_confirmed=False),
            dict(zero_written=False),
            dict(applied=0),
            dict(latched=True),
            dict(pi_estop=True),
            dict(physical_motion_enabled=False),
            dict(drive_block="busy"),
            dict(active="other"),
            dict(board_ready=False),
            dict(connected=False),
            dict(reason="unexpected"),
        ):
            response = real | change
            with self.subTest(change=change), patch("tuco.mcp.request", return_value=response.copy()):
                result = await app.call_tool("driveThenObserve", self.move)
                self.assertEqual(result.isError, not response["ready"])
                meta = json.loads(result.content[0].text)
                meta.pop("server_ms")
                self.assertEqual(meta, {k: v for k, v in response.items() if k != "jpeg"})


class MinimalMCP(unittest.IsolatedAsyncioTestCase):
    async def test_turns_and_guards(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            root = Path(folder)
            ready = asyncio.Event()
            task = asyncio.create_task(serve(root, ready=ready))
            try:
                await asyncio.wait_for(ready.wait(), 3)
                params = StdioServerParameters(
                    command=sys.executable, args=["-m", "tuco", "--root", folder, "mcp"]
                )
                async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
                    await client.initialize()
                    listed = {t.name: t for t in (await client.list_tools()).tools}
                    names = {"driveThenObserve", "observe", "stop", "rememberFrame"}
                    inspect = "inspectWithPanTiltCamera"
                    self.assertEqual(set(listed), names | {inspect, "tvRemote"})
                    tv = listed["tvRemote"].inputSchema
                    self.assertEqual(tv["required"], ["button"])
                    self.assertEqual(
                        set(tv["properties"]["button"]["enum"]),
                        {
                            "up",
                            "down",
                            "left",
                            "right",
                            "ok",
                            "home",
                            "settings",
                            "mute",
                            "volume_up",
                            "volume_down",
                            "back",
                            "power",
                        },
                    )
                    bounds = listed[inspect].inputSchema["properties"]
                    for axis, limits in [("pan", (-90, 90)), ("tilt", (-36, 81))]:
                        self.assertEqual((bounds[axis]["minimum"], bounds[axis]["maximum"]), limits)
                    self.assertIn("stationary inspection", listed[inspect].description)
                    self.assertIn("observe again before driving", listed[inspect].description)
                    self.assertEqual(set(listed[inspect].inputSchema["required"]), {"pan", "tilt"})
                    keys = ("frame", "captured_at")
                    self.assertEqual(set(listed["rememberFrame"].inputSchema["required"]), set(keys))
                    config = tomllib.loads(Path("codex.example.toml").read_text())
                    servers = config["mcp_servers"]
                    self.assertEqual(set(servers), {"mini"})
                    self.assertEqual(servers["mini"]["args"], ["-m", "tuco", "mcp"])
                    self.assertNotIn("tools", servers["mini"])
                    one = {"action": "forward", "power": 0.2, "duration_ms": 100}
                    schema = listed["driveThenObserve"].inputSchema
                    self.assertEqual(set(schema["required"]), set(one))
                    self.assertEqual(set(schema["properties"]), set(one))
                    self.assertEqual(schema["properties"]["duration_ms"]["maximum"], 2000)
                    self.assertTrue((await client.call_tool("drive", {"actions": [one]})).isError)
                    for args in (
                        {},
                        {"button": "other"},
                        {"button": 1},
                        {"button": ["home"]},
                        {"button": "home", "repeat": 3},
                        {"button": "home", "profile": "other"},
                    ):
                        self.assertTrue((await client.call_tool("tvRemote", args)).isError, args)
                    for args in (
                        {},
                        {"forward": 0.2},
                        {"actions": []},
                        {"actions": [one]},
                        {"actions": [one] * 6},
                        {"actions": [one], "turn": 0.1},
                        {"actions": json.dumps([one])},
                        {"actions": [one, {"action": "forward"}]},
                    ):
                        self.assertTrue((await client.call_tool("driveThenObserve", args)).isError, args)
                    for bad in (
                        {"power": 0},
                        {"power": -0.1},
                        {"power": 0.81},
                        {"power": True},
                        {"duration_ms": 2001},
                        {"duration_ms": 401, "action": "turn_left"},
                        {"duration_ms": 401, "action": "turn_right"},
                        {"duration_ms": 401, "action": "reverse"},
                        {"duration_ms": 0},
                        {"duration_ms": True},
                        {"duration_ms": 1.5},
                        {"duration_ms": "100"},
                        {"turn": 0.1},
                        {"action": "spin"},
                    ):
                        args = one | bad
                        self.assertTrue((await client.call_tool("driveThenObserve", args)).isError, args)
                    for args in (
                        {},
                        {"pan": 0},
                        {"pan": 0, "tilt": 0, "power": 0.2},
                        {"pan": 91, "tilt": 0},
                        {"pan": 0, "tilt": 82},
                        {"pan": 0, "tilt": -37},
                        {"pan": True, "tilt": 0},
                        {"pan": 0, "tilt": "9"},
                        {"pan": 1.5, "tilt": 0},
                    ):
                        self.assertTrue((await client.call_tool(inspect, args)).isError, args)
                    with closing(sqlite3.connect(root / "history.db")) as db:
                        self.assertEqual(db.execute("SELECT count(*) FROM mini_turns").fetchone()[0], 0)

                    for name, args in (
                        ("observe", {}),
                        ("driveThenObserve", one),
                        ("driveThenObserve", one | {"duration_ms": 2000, "power": 0.8}),
                        ("driveThenObserve", one | {"action": "turn_left"}),
                        ("driveThenObserve", one | {"action": "turn_right"}),
                        ("driveThenObserve", one | {"action": "reverse"}),
                    ):
                        result = await client.call_tool(name, args)
                        self.assertFalse(result.isError, str(result.content)[:300])
                        meta = json.loads(result.content[0].text)
                        self.assertEqual(meta["hardware"], "sim")
                        self.assertGreater(meta["server_ms"], 0)
                        self.assertEqual(len(result.content), 2)
                        self.assertIsNone(meta["active"])
                        self.assertEqual(result.content[1].mimeType, "image/jpeg")
                        assert_centerline(self, result.content[1].data)
                        self.assertTrue(meta["range_valid"])
                        self.assertEqual(meta["range_mm"], 900)
                        if name == "observe":
                            self.assertNotIn("visual_stability_confirmed", meta)
                            continue
                        self.assertTrue(meta["visual_stability_confirmed"])
                        self.assertEqual(meta["outcome"], "done")
                        self.assertTrue(meta["ready"] and meta["stop_confirmed"])
                        self.assertEqual((meta["requested"], meta["applied"]), (1, 1))
                        self.assertNotIn("timings", meta)
                        with closing(sqlite3.connect(root / "history.db")) as db:
                            row = db.execute(
                                "SELECT actions,receipt FROM mini_turns WHERE id=?", (meta["run"],)
                            ).fetchone()
                        self.assertEqual(json.loads(row[0]), [args])
                        receipt = json.loads(row[1])
                        self.assertEqual(receipt["requested_ms"], args["duration_ms"])
                        self.assertEqual(receipt["frames_checked"], 2)
                        self.assertGreaterEqual(receipt["settle_ms"], 0)
                        if args["duration_ms"] == 2000:
                            self.assertGreater(receipt["timings"][0]["refreshes"], 0)
                    tv_result = await client.call_tool("tvRemote", {"button": "home"})
                    self.assertFalse(tv_result.isError, tv_result.content[0].text)
                    tv_meta = json.loads(tv_result.content[0].text)
                    self.assertEqual(tv_meta["transmission"], "simulated")
                    self.assertEqual(tv_meta["button"], "home")
                    self.assertEqual(base64.b64decode(tv_result.content[1].data), Simulation().jpeg)
                    pose = dict(pan=0, tilt=81)
                    result = await client.call_tool(inspect, pose)
                    self.assertFalse(result.isError, result.content[0].text)
                    meta = json.loads(result.content[0].text)
                    self.assertEqual(meta["camera"], "front")
                    self.assertEqual(meta["commanded_head_deg"], pose)
                    self.assertEqual(result.content[1].mimeType, "image/jpeg")
                    front = {k: meta[k] for k in keys}
                    self.assertTrue((await client.call_tool("rememberFrame", front)).isError)
                    self.assertFalse((root / "views").exists())
                    regular = await client.call_tool("observe", {})
                    view = json.loads(regular.content[0].text)
                    self.assertEqual(view["camera"], "fixture")
                    self.assertNotEqual(result.content[1].data, regular.content[1].data)
                    ref = {k: view[k] for k in keys}
                    for invalid in (
                        {},
                        {"frame": ref["frame"]},
                        ref | {"name": "other"},
                        ref | {"frame": True},
                        ref | {"frame": str(ref["frame"])},
                        ref | {"captured_at": front["captured_at"]},
                    ):
                        self.assertTrue((await client.call_tool("rememberFrame", invalid)).isError)
                    self.assertFalse((root / "views").exists())
                    saved = await client.call_tool("rememberFrame", ref)
                    self.assertFalse(saved.isError, saved.content)
                    path = root / json.loads(saved.content[0].text)["path"]
                    self.assertEqual(path.parent, root / "views")
                    self.assertEqual(path.read_bytes(), Simulation().jpeg)
                    self.assertFalse((root / "real").exists())
                    self.assertFalse((await client.call_tool("stop", {})).isError)
                    locked = await client.call_tool("tvRemote", {"button": "power"})
                    self.assertFalse(locked.isError)
                    self.assertTrue(json.loads(locked.content[0].text)["latched"])
                    self.assertTrue((await client.call_tool(inspect, pose)).isError)
                    self.assertTrue((await client.call_tool("driveThenObserve", one)).isError)
                    self.assertTrue((await request(root, "sim", "status"))["latched"])
                    self.assertFalse((await client.call_tool("observe", {})).isError)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
