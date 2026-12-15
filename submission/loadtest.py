"""Feature 13: open-loop load test against the instant `echo` stub, with every check on.

Starts its own stubs and gateway on a fresh database (as tests/conftest.py does), sends calls at a fixed
rate for a fixed time, then reports errors, latency, the time the gateway adds and the gateway's memory.
Exits 1 if a target is missed: p95 added time under 50 ms, no errors, at least 97.5% of the rate.

    python loadtest.py --rate 200 --duration 300
"""
import argparse
import asyncio
import itertools
import json
import statistics
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import psutil

from tests.conftest import ADMIN, SEED_TOOLS, SERVER_URL, TEST_SETTINGS, Server, _admin

AGENT_EVERY_S = 10          # each agent calls once every 10 s (6 a minute, under the limit of 10): 2,000 at 200/s
CONNECTIONS = 100           # calls in flight at most; at 200/s that is room for 500 ms replies before calls queue here
TIMEOUT_S = 30              # longer than the gateway's slowest call (3 attempts of 5 s, plus margins)
ADDED_P95_TARGET_MS = 50
MIN_RATE_SHARE = 0.975
RSS_EVERY_S = 10


@dataclass
class Run:
    """What the client saw during one run."""
    statuses: Counter = field(default_factory=Counter)  # HTTP status, or why there was no reply
    latency_ms: list[float] = field(default_factory=list)
    rss_mb: list[float] = field(default_factory=list)
    sent: int = 0
    last_sent: float = 0.0
    rate: float = 0.0


async def setup(client: httpx.AsyncClient, stubs_url: str, agent_count: int) -> list[str]:
    """Register echo with the default filters (every check on) and the agents allowed to call it."""
    echo = {"name": "echo", "url": f"{stubs_url}/echo", "input_schema": SEED_TOOLS["echo"]["input_schema"]}
    (await client.post("/tools", json=echo, headers=ADMIN)).raise_for_status()
    agents = [f"load-agent-{n}" for n in range(agent_count)]
    for batch in itertools.batched(agents, 100):
        replies = await asyncio.gather(*(
            client.put(f"/agents/{agent}/tools", json={"tools": ["echo"]}, headers=ADMIN) for agent in batch))
        for reply in replies:
            reply.raise_for_status()
    return agents


async def call(client: httpx.AsyncClient, n: int, agent: str, due: float, run: Run) -> None:
    """One call. Latency counts from when the call was due, so time spent queued in this client counts too."""
    if time.perf_counter() - due > TIMEOUT_S:   # queued here past the timeout: an error, and it keeps runs bounded
        run.statuses["never sent"] += 1
        return
    run.sent, run.last_sent = run.sent + 1, time.perf_counter()
    headers = {"X-Agent-Id": agent, "Idempotency-Key": uuid.uuid4().hex, "X-Request-Id": f"load-{n}"}
    try:
        reply = await client.post("/tools/echo/calls", json={"input": {"text": f"load test call {n}"}},
                                  headers=headers)
        run.statuses[reply.status_code] += 1
    except httpx.HTTPError as error:
        run.statuses[type(error).__name__] += 1
    run.latency_ms.append((time.perf_counter() - due) * 1000)


async def worker(client: httpx.AsyncClient, queue: asyncio.Queue, run: Run) -> None:
    while (item := await queue.get()) is not None:
        await call(client, *item, run)


async def send_at_rate(client: httpx.AsyncClient, agents: list[str], rate: float, duration: float, run: Run) -> None:
    """Open loop, as wrk2 does it: call n is due at start + n/rate whatever earlier calls are doing, and its
    latency counts from then, so a slow gateway can't hide its queue (coordinated omission). Fixed workers,
    not a task per call: httpx's pool rescans every waiting request on each event and stalled the client."""
    queue: asyncio.Queue = asyncio.Queue()
    workers = [asyncio.create_task(worker(client, queue, run)) for _ in range(CONNECTIONS)]
    start = time.perf_counter()
    for n in range(int(rate * duration)):
        due = start + n / rate
        await asyncio.sleep(max(0.0, due - time.perf_counter()))
        queue.put_nowait((n, agents[n % len(agents)], due))
    for _ in workers:
        queue.put_nowait(None)
    await asyncio.gather(*workers)
    run.rate = run.sent / max(run.last_sent - start, duration)  # longer than duration only if sending lagged


def rss_mb(pid: int) -> float:
    """Memory of the process tree: on Windows a venv's python.exe is a launcher, the gateway its child."""
    root = psutil.Process(pid)
    return sum(process.memory_info().rss for process in [root, *root.children(recursive=True)]) / 2**20


async def sample_rss(pid: int, run: Run) -> None:
    while True:
        run.rss_mb.append(rss_mb(pid))
        await asyncio.sleep(RSS_EVERY_S)


async def load(gateway: Server, stubs_url: str, rate: float, duration: float) -> Run:
    run = Run()
    limits = httpx.Limits(max_connections=CONNECTIONS, max_keepalive_connections=CONNECTIONS)
    async with httpx.AsyncClient(base_url=gateway.url, timeout=TIMEOUT_S, limits=limits) as client:
        agents = await setup(client, stubs_url, max(1, round(rate * AGENT_EVERY_S)))
        sampler = asyncio.create_task(sample_rss(gateway.proc.pid, run))
        await send_at_rate(client, agents, rate, duration, run)
        sampler.cancel()
    run.rss_mb.append(rss_mb(gateway.proc.pid))
    return run


def added_ms(log_path: Path) -> list[float]:
    """Per load call, from the gateway's JSON log: the request's `ms` minus its tool attempts' `tool_ms`."""
    total: dict[str, float] = {}
    tool: defaultdict[str, float] = defaultdict(float)
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        entry = json.loads(line) if line.startswith("{") else {}   # uvicorn's own lines aren't JSON
        request_id = entry.get("request_id", "")
        if request_id.startswith("load-") and entry["msg"] == "request":
            total[request_id] = entry["ms"]
        elif request_id.startswith("load-") and entry["msg"] == "tool attempt":
            tool[request_id] += entry["tool_ms"]
    return [ms - tool[request_id] for request_id, ms in total.items()]


def percentiles(values: list[float]) -> tuple[float, float, float]:
    """p50, p95, p99; NaN (which fails every target) when there are too few values."""
    if len(values) < 2:
        return float("nan"), float("nan"), float("nan")
    cuts = statistics.quantiles(values, n=100, method="inclusive")
    return cuts[49], cuts[94], cuts[98]


def report(run: Run, added: list[float], rate: float) -> list[str]:
    """Print the numbers; return the targets missed."""
    errors = sum(count for status, count in run.statuses.items() if status != 200)
    c50, c95, c99 = percentiles(run.latency_ms)
    a50, a95, a99 = percentiles(added)
    print(f"sent            {run.sent} of {sum(run.statuses.values())} at {run.rate:.1f}/s (target {rate:g}/s)")
    print(f"statuses        {dict(run.statuses)}")
    print(f"client latency  p50 {c50:.1f}  p95 {c95:.1f}  p99 {c99:.1f} ms")
    print(f"gateway adds    p50 {a50:.1f}  p95 {a95:.1f}  p99 {a99:.1f} ms  ({len(added)} calls found in its log)")
    print(f"gateway RSS     start {run.rss_mb[0]:.0f}  end {run.rss_mb[-1]:.0f}  max {max(run.rss_mb):.0f} MB "
          f"({len(run.rss_mb)} samples)")
    missed = [f"{errors} errors"] if errors else []
    if not a95 < ADDED_P95_TARGET_MS:
        missed.append(f"p95 added {a95:.1f} ms, target under {ADDED_P95_TARGET_MS} ms")
    if run.rate < MIN_RATE_SHARE * rate:
        missed.append(f"sent {run.rate:.1f}/s, target at least {MIN_RATE_SHARE * rate:.1f}/s")
    return missed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rate", type=float, default=200, help="calls per second (default 200)")
    parser.add_argument("--duration", type=float, default=300, help="seconds of sending (default 300)")
    args = parser.parse_args()
    if args.rate <= 0 or args.duration <= 0:
        parser.error("--rate and --duration must be positive")

    name = f"gateway_load_{uuid.uuid4().hex[:8]}"
    asyncio.run(_admin(f'CREATE DATABASE "{name}"'))
    env = {"DATABASE_URL": urlsplit(SERVER_URL)._replace(path=f"/{name}").geturl(),  # the rest: gateway defaults
           "ADMIN_TOKEN": TEST_SETTINGS["ADMIN_TOKEN"], "AUDIT_KEY": TEST_SETTINGS["AUDIT_KEY"]}
    stubs, gateway = Server("stubs.app:app"), Server("gateway.main:app", env)
    try:
        run = asyncio.run(load(gateway.ready(), stubs.ready().url, args.rate, args.duration))
    finally:
        stubs.kill()
        gateway.kill()
        asyncio.run(_admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))

    missed = report(run, added_ms(gateway.log_path), args.rate)
    print(f"gateway log     {gateway.log_path}")
    print("FAIL: " + "; ".join(missed) if missed else "PASS: every target met")
    return 1 if missed else 0


if __name__ == "__main__":
    raise SystemExit(main())
