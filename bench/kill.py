"""Kill test: does a refund happen exactly once if things die in the middle of it?

An agent makes refunds, one for each charge. While a call is running, the gateway or the payment service is killed
(SIGKILL) at a random moment. The agent connects again and makes the same call, until it gets an answer.
Afterwards we count the refunds in the bank. `--without` runs the same agent straight against the bank.

    python bench/kill.py --kills 60 --workers 3
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import random
import signal
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

import yaml
from mcp import Client, StdioServerParameters

from undotrail.demo.run import config
from undotrail.upstream import text_of

GIVE_UP = 12  # tries for one refund


def with_pid(command: list[str], pid: Path) -> dict:
    """The same command, writing down its process id so that we can kill it."""
    return {"command": "/bin/sh", "args": ["-c", f'echo $$ > "{pid}"; exec "$@"', "sh", *command]}


async def kill_soon(pids: list[Path], rng: random.Random, spread: float) -> str:
    victim = rng.choice(pids)
    await asyncio.sleep(rng.uniform(0, spread))
    with contextlib.suppress(OSError, ValueError):
        os.kill(int(victim.read_text()), signal.SIGKILL)
    return victim.stem


async def worker(n: int, kills: int, seed: int, without: bool) -> dict:
    rng = random.Random(f"{seed}/{n}")
    out = {"kills": 0, "refunds": 0, "double": 0, "lost": 0, "unknown": 0, "killed": {}, "clean_ms": []}
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        raw = config(folder, "").model_dump(exclude_defaults=True) | {"lease": 1, "settle": 0.3}
        bank = raw["servers"]["bank"]
        bank["env"] = {"BANK_DB": str(folder / "bank.db"), "BANK_DELAY": "0.03"}
        bank |= with_pid([bank["command"], *bank["args"]], folder / "bank.pid")
        (folder / "undotrail.yaml").write_text(yaml.safe_dump(raw))
        if without:
            params = StdioServerParameters(command=bank["command"], args=bank["args"], env=bank["env"])
            pids = [folder / "bank.pid"]
        else:
            me = [sys.executable, "-m", "undotrail", "-c", str(folder / "undotrail.yaml"), "run"]
            params = StdioServerParameters(**with_pid(me, folder / "gateway.pid"))
            pids = [folder / "gateway.pid", folder / "bank.pid"]
        charge = 0
        while out["kills"] < kills:
            charge += 1
            to_kill = rng.choice([1, 1, 2])  # sometimes the second try is hit as well
            for attempt in range(GIVE_UP):
                hit = attempt < to_kill
                try:
                    async with Client(params) as agent:
                        await agent.session.list_tools()
                        started = time.perf_counter()
                        killer = asyncio.create_task(kill_soon(pids, rng, 0.15)) if hit else None
                        try:
                            answer = await agent.session.call_tool(
                                "refund", {"charge": f"c{charge}", "amount": 5}, read_timeout_seconds=20
                            )
                        finally:
                            if killer:
                                who = await killer
                                out["kills"] += 1
                                out["killed"][who] = out["killed"].get(who, 0) + 1
                        if not answer.is_error:
                            if not hit and not attempt:
                                out["clean_ms"].append((time.perf_counter() - started) * 1000)
                            break
                        if "unclear" in text_of(answer):
                            out["unknown"] += 1
                            break
                except Exception:  # the connection is gone, so the agent tries again
                    await asyncio.sleep(0.05)
        out["refunds"] = charge
        await asyncio.sleep(0.5)
        rows = dict(
            sqlite3.connect(folder / "bank.db").execute("SELECT charge, COUNT(*) FROM refunds GROUP BY charge")
        )
        counts = [rows.get(f"c{c}", 0) for c in range(1, charge + 1)]
        out["double"] = sum(c > 1 for c in counts)
        out["lost"] = sum(c == 0 for c in counts)
    return out


async def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--kills", type=int, default=60)
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--seed", type=int, default=int(time.time()))
    p.add_argument("--without", action="store_true", help="the same agent without undotrail")
    p.add_argument("--json", type=Path)
    a = p.parse_args()
    started = time.time()
    share = -(-a.kills // a.workers)
    parts = await asyncio.gather(*(worker(n, share, a.seed, a.without) for n in range(a.workers)))
    total = {k: sum(x[k] for x in parts) for k in ("kills", "refunds", "double", "lost", "unknown")}
    total["killed"] = {w: sum(x["killed"].get(w, 0) for x in parts) for w in ("gateway", "bank")}
    total |= {"undotrail": not a.without, "seed": a.seed, "seconds": round(time.time() - started)}
    clean = [ms for x in parts for ms in x["clean_ms"]]
    if clean:
        total["clean_ms_median"] = round(statistics.median(clean), 1)
    print(json.dumps(total))
    if a.json:
        a.json.write_text(json.dumps(total, indent=1) + "\n")
    return 1 if not a.without and (total["double"] or total["lost"] or total["unknown"]) else 0


sys.exit(asyncio.run(main()))
