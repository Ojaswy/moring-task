"""Test harness. Creates a fresh database on the Postgres server in DATABASE_URL, then starts its own
stub-tool and gateway processes, so a test can kill a gateway mid-call and start a new one, like a crash."""
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
ADMIN = {"X-Admin-Token": os.environ.get("ADMIN_TOKEN", "dev-only-admin-token")}
TEST_SETTINGS = {
    "ADMIN_TOKEN": ADMIN["X-Admin-Token"], "AUDIT_KEY": os.environ.get("AUDIT_KEY", "dev-only-audit-key"),
    "CREDENTIAL_KEY": os.environ.get("CREDENTIAL_KEY", "dev-only-credential-key"),
    "TOOL_TIMEOUT_MS": "2000", "LEASE_MARGIN_MS": "1000", "LOOP_INTERVAL_MS": "200",
    "BACKOFF_BASE_MS": "100", "MAX_ATTEMPTS": "3", "RATE_LIMIT_PER_MIN": "10",
}
SEED_TOOLS = {tool["name"]: tool for tool in json.loads((ROOT / "seed.json").read_text())["tools"]}
DB_URL = ""   # this run's own database, set by the `database` fixture


def _from_dotenv(name: str) -> str:
    """For local runs: read NAME from the repo's git-ignored .env when it isn't in the environment."""
    path = ROOT.parent / ".env"
    for line in path.read_text().splitlines() if path.exists() else []:
        key, sep, value = line.partition("=")
        if sep and key.strip() == name:
            return value.strip()
    return ""


SERVER_URL = os.environ.get("DATABASE_URL") or _from_dotenv("DATABASE_URL")
if not SERVER_URL:
    pytest.exit("Set DATABASE_URL (in the environment or in .env) to a Postgres server you can create "
                "databases on, e.g. postgresql://postgres:<password>@localhost:5432/postgres", returncode=2)


async def _admin(statement: str) -> None:
    conn = await asyncpg.connect(SERVER_URL)
    try:
        await conn.execute(statement)
    finally:
        await conn.close()


@pytest.fixture(scope="session", autouse=True)
def database():
    """A fresh database per run: no state shared with a running gateway or an earlier run."""
    global DB_URL
    name = f"gateway_test_{uuid.uuid4().hex[:8]}"
    asyncio.run(_admin(f'CREATE DATABASE "{name}"'))
    DB_URL = urlsplit(SERVER_URL)._replace(path=f"/{name}").geturl()
    yield DB_URL
    asyncio.run(_admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Server:
    """One uvicorn process. kill() is a hard kill (SIGKILL / TerminateProcess): a crash, not a shutdown."""

    def __init__(self, app: str, env: dict[str, str] | None = None, args: tuple[str, ...] = ()):
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.log_path = Path(tempfile.gettempdir()) / f"{app.split('.')[0]}-{self.port}.log"
        self._log = self.log_path.open("w")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", app, "--port", str(self.port), "--no-access-log", *args],
            cwd=ROOT, env={**os.environ, **(env or {})}, stdout=self._log, stderr=subprocess.STDOUT,
        )

    def ready(self, timeout_s: float = 30) -> "Server":
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"Server exited early:\n{self.log_path.read_text()[-3000:]}")
            try:
                if httpx.get(f"{self.url}/openapi.json", timeout=1).status_code == 200:
                    return self
            except httpx.TransportError:
                pass
            time.sleep(0.1)
        raise RuntimeError(f"Server not ready after {timeout_s}s:\n{self.log_path.read_text()[-3000:]}")

    def kill(self) -> None:
        self.proc.kill()
        self.proc.wait()
        self._log.close()


def start_gateway(**overrides: str) -> Server:
    return Server("gateway.main:app", {"DATABASE_URL": DB_URL, **TEST_SETTINGS, **overrides}).ready()


@pytest.fixture(scope="session")
def stubs():
    server = Server("stubs.app:app").ready()
    yield server
    server.kill()


@pytest.fixture(scope="session")
def gateway(stubs):
    server = start_gateway()
    _register_test_tools(server.url, stubs.url)
    yield server
    server.kill()


def _register_test_tools(gateway_url: str, stubs_url: str) -> None:
    """The seed tools under a t_ prefix, pointing at this run's stubs, plus two for failure cases."""
    def register(name: str, schema_of: str, url: str, timeout_ms: int | None = None) -> None:
        body = {"name": name, "url": url, "input_schema": SEED_TOOLS[schema_of]["input_schema"],
                "timeout_ms": timeout_ms, "filters": SEED_TOOLS[schema_of].get("filters")}
        httpx.post(f"{gateway_url}/tools", json=body, headers=ADMIN).raise_for_status()

    for stub in ("echo", "flaky", "pii", "hostile"):
        register(f"t_{stub}", stub, f"{stubs_url}/{stub}")
    register("t_slow", "slow", f"{stubs_url}/slow", timeout_ms=2000)
    register("t_slow_short", "slow", f"{stubs_url}/slow", timeout_ms=300)
    # Windows takes ~2 s to refuse a closed port (Linux: instantly); 5 s keeps it a connection error.
    register("t_down", "echo", f"http://127.0.0.1:{free_port()}/nothing-listens-here", timeout_ms=5000)


# --- Helpers the tests share ----------------------------------------------------------------------

def new_agent(gateway: Server, *tools: str) -> str:
    agent = f"agent-{uuid.uuid4().hex[:12]}"
    httpx.put(f"{gateway.url}/agents/{agent}/tools", json={"tools": list(tools)}, headers=ADMIN).raise_for_status()
    return agent


def call(gateway_url: str, agent: str, tool: str, tool_input: dict, key: str | None = None) -> httpx.Response:
    return httpx.post(f"{gateway_url}/tools/{tool}/calls", json={"input": tool_input}, timeout=60,
                      headers={"X-Agent-Id": agent, "Idempotency-Key": key or uuid.uuid4().hex})


def call_many(requests: list[tuple[str, str, str, dict, str | None]]) -> list[httpx.Response]:
    """Send (gateway_url, agent, tool, input, key) requests all at once. key None: a fresh one each."""
    async def send_all() -> list[httpx.Response]:
        async with httpx.AsyncClient(timeout=60) as client:
            return await asyncio.gather(*(
                client.post(f"{url}/tools/{tool}/calls", json={"input": tool_input},
                            headers={"X-Agent-Id": agent, "Idempotency-Key": key or uuid.uuid4().hex})
                for url, agent, tool, tool_input, key in requests))
    return asyncio.run(send_all())


def stub_stats(stubs: Server, tool: str, key: str | None = None) -> dict:
    return httpx.get(f"{stubs.url}/stats/{tool}", params={"key": key} if key else None).json()


def sql(query: str, *args: Any) -> list[asyncpg.Record]:
    async def run() -> list[asyncpg.Record]:
        conn = await asyncpg.connect(DB_URL)
        try:
            return await conn.fetch(query, *args)
        finally:
            await conn.close()
    return asyncio.run(run())


def verify(gateway: Server) -> dict:
    return httpx.get(f"{gateway.url}/audit/verify").json()


def wait_for(condition: Callable[[], Any], timeout_s: float = 15) -> Any:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if result := condition():
            return result
        time.sleep(0.05)
    raise AssertionError(f"Condition not met within {timeout_s}s")
