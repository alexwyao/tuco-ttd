"""The entire model-facing interface. No hardware access except through the selected daemon."""

import asyncio
import json
import time
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ImageContent, TextContent
from pydantic import Field

from .pi_session import FORWARD_MS, PAN_LIMIT, TILT_MAX, TILT_MIN, TV_BUTTONS, duties, tv_button
from .service import directory, request
from .views import RecentFrames, navigation_preview, save_view

Timestamp = Annotated[float, Field(strict=True, allow_inf_nan=False, gt=0)]


def _compact_drive_observation(result, duration_ms):
    """Trim only a routine success. The daemon already journaled the full receipt."""
    if not (
        result.get("runtime") == "mini"
        and result.get("requested") == result.get("applied") == 1
        and result.get("requested_ms") == duration_ms
        and result.get("outcome") == "done"
        and result.get("ready") is True
        and result.get("connected") is True
        and result.get("physical_motion_enabled") is (result["hardware"] == "real")
        and result.get("active", "unknown") is None
        and result.get("drive_block", "unknown") is None
        and result.get("latched") is False
        and result.get("pi_estop") is False
        and result.get("board_ready") is True
        and result.get("zero_written") is True
        and result.get("stop_confirmed") is True
        and result.get("visual_stability_confirmed") is True
        and "reason" not in result
        and "instruction" not in result
    ):
        return result

    omit = {
        "runtime",
        "tv_enabled",
        "requested_ms",
        "timings",
        "preflight_ms",
        "elapsed_ms",
        "settle_ms",
        "frames_checked",
    }
    if result.get("commanded_head_deg") is None:
        omit.add("commanded_head_deg")
    return {key: value for key, value in result.items() if key not in omit}


class Mini(FastMCP):
    async def call_tool(self, name, arguments):
        # Validate before FastMCP can coerce strings or discard extra fields.
        if name == "driveThenObserve":
            duties(arguments)
        if name == "tvRemote":
            tv_button(arguments)
        if name == "inspectWithPanTiltCamera" and (
            set(arguments) != {"pan", "tilt"} or any(type(v) is not int for v in arguments.values())
        ):
            raise ValueError("Supply only integer pan and tilt angles in degrees")
        if name == "rememberFrame" and (
            set(arguments) != {"frame", "captured_at"}
            or any(type(v) not in (float, int) for v in arguments.values())
        ):
            raise ValueError("Supply only the exact numeric frame and captured_at from one view")
        return await super().call_tool(name, arguments)


def server(root, hardware="sim"):
    app = Mini("Tuco Mini", log_level="WARNING")
    recent = RecentFrames()

    async def call(op, **fields):
        start = time.monotonic()
        try:
            result = await request(root, hardware, op, **fields)
            inspection = op == "inspectWithPanTiltCamera"
            failed = (op == "driveThenObserve" or inspection) and not result["ready"]
            if op == "tvRemote":
                failed = result["outcome"] != "done"
            expected = (
                "front" if inspection and not failed else ("main" if hardware == "real" else "fixture")
            )
            if result["hardware"] != hardware or result["camera"] != expected:
                raise ValueError("unexpected backend or camera")
        except (ValueError, OSError, KeyError) as exc:
            failed = True
            result = dict(
                ready=False,
                reason=str(exc) or type(exc).__name__,
                instruction="Check the screen with observe."
                if op == "tvRemote"
                else "End trial. Do not retry.",
            )
        jpeg = result.pop("jpeg", None)
        if jpeg and not failed and op in ("observe", "driveThenObserve"):
            recent.add(result["frame"], result["captured_at"], jpeg)
            jpeg = await asyncio.to_thread(navigation_preview, jpeg)
            if op == "driveThenObserve":
                result = _compact_drive_observation(result, fields["duration_ms"])
        result["server_ms"] = round((time.monotonic() - start) * 1000, 2)
        blocks = [TextContent(type="text", text=json.dumps(result, separators=(",", ":")))]
        if jpeg:
            blocks.append(ImageContent(type="image", mimeType="image/jpeg", data=jpeg))
        return CallToolResult(isError=failed, content=blocks)

    @app.tool()
    async def observe():
        """Fresh Logitech JPEG, battery, status and informational sonar. No echo does not imply clearance.
        Cyan dashes mark image center only. They do not predict the wheel path.
        """
        return await call("observe")

    @app.tool()
    async def driveThenObserve(
        action: Literal["forward", "turn_left", "turn_right", "reverse"],
        power: Annotated[
            float, Field(strict=True, gt=0, le=0.8, description="Wheel duty fraction, 0.55 for 55%")
        ],
        duration_ms: Annotated[
            int,
            Field(strict=True, ge=1, le=FORWARD_MS, description="Forward up to 2000 ms, others 400 ms"),
        ],
    ):
        """One move, brake, then a fresh Logitech view. Judge clearance for this move through braking.
        Require active supervision for all real motion.
        Cyan dashes mark image center only. They do not predict the wheel path.
        Check each travel power on this surface at up to 400 ms first. Extend only on a clear path
        with steady tracking and ample space to brake.
        Shorten near obstacles, crossing traffic and surface changes. Check rear clearance before reversing.
        Check status, braking and image. If stability is unconfirmed, observe while still. Never retry a block.
        """
        return await call("driveThenObserve", action=action, power=power, duration_ms=duration_ms)

    @app.tool()
    async def tvRemote(button: Literal[*TV_BUTTONS]):
        """Press a configured TV button. Works even with motion disabled or locked.
        Power toggles. Acknowledgement is from the Flipper. Check the returned image
        when available or use observe to see how the TV responded.
        """
        return await call("tvRemote", button=button)

    @app.tool()
    async def stop():
        """Interrupt the move, brake and latch. Never releases a latch."""
        return await call("stop")

    @app.tool()
    async def rememberFrame(frame: Timestamp, captured_at: Timestamp) -> CallToolResult:
        """While stopped, save the original Logitech JPEG without the centerline.
        Require explicit permission to save photos, including during exploration.
        Only save a reviewed view, never people, pets or sensitive details.
        Copy both numbers exactly from the same recent result. No motion or new capture.
        Returns a path relative to the notebook. A failed save does not change robot state.
        """
        try:
            jpeg = recent.lookup(frame, captured_at)
            path = await asyncio.to_thread(save_view, directory(root, hardware), jpeg)
        except (ValueError, OSError) as exc:
            return CallToolResult(isError=True, content=[TextContent(type="text", text=str(exc))])
        return CallToolResult(content=[TextContent(type="text", text=json.dumps({"path": path}))])

    @app.tool()
    async def inspectWithPanTiltCamera(
        pan: Annotated[
            int,
            Field(
                strict=True, ge=-PAN_LIMIT, le=PAN_LIMIT, description="Absolute degrees, positive left"
            ),
        ],
        tilt: Annotated[
            int,
            Field(strict=True, ge=TILT_MIN, le=TILT_MAX, description="Absolute degrees, positive up"),
        ],
    ):
        """Optional stationary inspection during a supervised drive.
        Look up at an object or examine a tight spot before recovery. Keep routine driving on the Logitech.
        Check observe, wheel zero and head clearance first. Returns one front JPEG and holds the pose.
        Call observe again before driving. The front image alone cannot establish wheel clearance.
        """
        return await call("inspectWithPanTiltCamera", pan=pan, tilt=tilt)

    return app
