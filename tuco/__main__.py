import argparse
import asyncio
import json
import time
from pathlib import Path

from .service import DATA, request, selected


def show_motion(timestamp, event, detail):
    stamp = time.strftime("%H:%M:%S", time.localtime(timestamp))
    if event == "released":
        message = f"Latch cleared · {detail}" if detail else "Motion released · Ready"
    elif event == "blocked":
        message = "Release blocked" if detail == "release blocked" else f"Release failed · {detail}"
    else:
        message = f"Motion locked · {detail}"
    line = "".join(c for c in message if c.isprintable())
    print(f"  {stamp}  {line}", flush=True)


def show_startup(rt, folder):
    """Use the startup sample without taking another observation."""
    state = rt.status()
    real = state["hardware"] == "real"
    battery = rt.packet["battery_v"]
    voltage = f"{battery:.1f} V" if battery is not None else "Unavailable"
    motion = "Enabled" if real else "Simulated"
    if state["pi_estop"]:
        motion = "Locked (Pi emergency stop)"
    elif state["latched"]:
        motion = "Locked (local stop)"
    elif not state["ready"]:
        motion = f"Disabled ({state['drive_block']})" if rt.link.enabled else "Disabled"

    print("\n  TUCO    AWAKE\n")
    print(f"  Robot     {rt.link.destination if real else 'Simulation'}")
    print(f"  Camera    {'Logitech C920' if real else 'Synthetic'}")
    print(f"  Battery   {voltage}")
    print(f"  Motion    {motion}")
    if real:
        print("  TV        Optional remote (requires a local IR profile)")
    print(f"  Notebook  {'WORLD.md' if (folder / 'WORLD.md').is_file() else 'Empty'}")
    if not real:
        print("\n  Simulation only. No connection to the robot.")
    elif state["pi_estop"]:
        print("\n  Inspect the robot. A local release cannot clear the Pi emergency stop.")
    elif state["latched"]:
        print("\n  Inspect Tuco and resolve the cause before running `tuco release`.")
    elif state["ready"]:
        print("\n  Supervise all motion and keep the physical cutoff within reach.")
    else:
        print("\n  Use mini.observe() in Codex to check the view.")
    print("  Ctrl+C to shut down.\n", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Tuco Mini")
    parser.add_argument("--root", type=Path, default=DATA)
    commands = parser.add_subparsers(dest="op", required=True)
    wake = commands.add_parser(
        "wake",
        help="start Mini on the real robot or in simulation",
        description="Use the camera and TV remote with motion disabled by default. Ctrl+C shuts down.",
        allow_abbrev=False,
    )
    mode = wake.add_mutually_exclusive_group()
    mode.add_argument("--drive", action="store_true", help="enable real motion for driving or wandering")
    mode.add_argument("--sim", action="store_true", help="use only simulated hardware")
    wake.add_argument(
        "--hd", action="store_true", help="request 720p for watch, keep navigation at 360p"
    )
    wake.add_argument("--tv", action="store_true", help=argparse.SUPPRESS)
    viewer = commands.add_parser(
        "watch", help="view the running daemon's main camera in a local browser", allow_abbrev=False
    )
    viewer.add_argument(
        "--no-open", action="store_true", help="print the private URL without opening it"
    )
    viewer.add_argument(
        "--fps", type=int, choices=(15, 24, 30), default=15, help="frame rate cap (default 15)"
    )
    for op in ("status", "stop", "manual", "release", "shutdown"):
        commands.add_parser(op)
    daemon = commands.add_parser("serve")
    daemon.add_argument("--hardware", choices=("sim", "real"), default="sim")
    daemon.add_argument("--camera", choices=("main",), default="main")
    daemon.add_argument("--enable-motion", action="store_true")
    daemon.add_argument("--enable-tv", action="store_true", help=argparse.SUPPRESS)
    commands.add_parser("mcp").add_argument("--real", action="store_true")
    args = parser.parse_args()
    try:
        if args.op in ("wake", "serve"):
            from .service import serve

            if args.op == "wake":
                hardware = "sim" if args.sim else "real"
                asyncio.run(
                    serve(
                        args.root,
                        hardware,
                        args.drive,
                        on_start=show_startup,
                        on_motion=show_motion,
                        hd=args.hd,
                    )
                )
            else:
                asyncio.run(serve(args.root, args.hardware, args.enable_motion))
        elif args.op == "watch":
            from .watch import watch

            asyncio.run(watch(args.root, open_browser=not args.no_open, fps=args.fps))
        elif args.op == "mcp":
            from .mcp import server

            server(args.root, "real" if args.real else "sim").run()
        else:
            result = asyncio.run(request(args.root, selected(args.root), args.op))
            print(json.dumps(result, indent=2))
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc or type(exc).__name__}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
