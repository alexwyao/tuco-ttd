"""Warm MCP round trips, including stdio and a temporary simulation daemon only."""

import asyncio
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tuco.service import request, serve


async def main():
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        root = Path(folder)
        ready = asyncio.Event()
        task = asyncio.create_task(serve(root, ready=ready))
        await asyncio.wait_for(ready.wait(), 3)
        try:
            params = StdioServerParameters(
                command=sys.executable, args=["-m", "tuco", "--root", folder, "mcp"]
            )
            async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
                await client.initialize()
                await client.list_tools()
                for name, ms in [
                    ("observe", 0),
                    ("tvRemote", 0),
                    ("driveThenObserve", 100),
                    ("driveThenObserve", 400),
                    ("driveThenObserve", 1200),
                ]:
                    args = dict(action="forward", power=0.2, duration_ms=ms) if ms else {}
                    if name == "tvRemote":
                        args = {"button": "home"}
                    times = []
                    handlers = []
                    for _ in range(10):
                        start = time.perf_counter()
                        result = await client.call_tool(name, args)
                        times.append(1000 * (time.perf_counter() - start))
                        meta = json.loads(result.content[0].text)
                        ok = meta["transmission"] == "simulated" if name == "tvRemote" else meta["ready"]
                        if result.isError or meta["hardware"] != "sim" or not ok:
                            raise RuntimeError(meta)
                        handlers.append(meta["server_ms"])
                    label = f"{name} ({ms} ms)" if ms else name
                    print(
                        f"{label}, n=10, median {statistics.median(times):.1f} ms, "
                        f"max {max(times):.1f} ms, handler median {statistics.median(handlers):.2f} ms",
                        flush=True,
                    )
        finally:
            await request(root, "sim", "shutdown")
            await task


if __name__ == "__main__":
    asyncio.run(main())
