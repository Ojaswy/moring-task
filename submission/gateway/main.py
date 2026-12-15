"""HTTP layer: validate, then hand over to registry, calls and audit.
The order of checks follows docs/DESIGN.md §7."""
import asyncio
import contextvars
import json
import logging
import os
import re
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response
from pydantic import AwareDatetime, BaseModel, Field

from gateway import audit, calls, config, credentials, db, filters, registry

AGENT_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")


class JsonLogs(logging.Formatter):
    """One JSON object per line, carrying the request ID so a call can be followed end to end."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {"ts": self.formatTime(record), "level": record.levelname, "logger": record.name,
                 "msg": record.getMessage(), "request_id": request_id.get(), **getattr(record, "fields", {})}
        if record.exc_info:
            entry["error"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


handler = logging.StreamHandler()
handler.setFormatter(JsonLogs())
logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
logging.getLogger("httpx").setLevel(logging.WARNING)  # its line per request costs CPU; ours carries tool_ms
log = logging.getLogger("gateway")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = config.load()
    if any(secret.startswith(b"dev-only") for secret in (settings.audit_key, settings.credential_key,
                                                          settings.admin_token.encode())):
        log.warning("running with the dev-only secrets from docker-compose.yml; set real ones before production")
    pool = await db.connect(settings.database_url)
    async with pool.acquire() as conn:
        await audit.ensure_head(conn, settings.audit_key)
    if settings.seed_file:
        await seed(pool, Path(settings.seed_file))
    async with httpx.AsyncClient(timeout=None) as http:  # deadlines are enforced per attempt in calls.py
        app.state.ctx = calls.Ctx(pool, settings, http)
        loop = asyncio.create_task(calls.recovery_loop(app.state.ctx))  # runs at startup: crash recovery
        yield
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
    await pool.close()


app = FastAPI(title="Agent tool gateway", lifespan=lifespan)


SEED_STUBS = "http://stubs:9000"  # where seed.json expects the stubs; STUBS_URL overrides it outside Docker


async def seed(pool, path: Path) -> None:
    """Load tools and permissions on first start only, so later admin changes survive restarts."""
    if await pool.fetchval("SELECT EXISTS (SELECT 1 FROM tools)"):
        return
    stubs_url = os.environ.get("STUBS_URL", SEED_STUBS).rstrip("/")
    data = json.loads(path.read_text().replace(SEED_STUBS, stubs_url))
    for tool in data["tools"]:
        await registry.upsert_tool(pool, tool["name"], tool["url"], tool["input_schema"], tool.get("timeout_ms"),
                                   tool.get("filters"), tool.get("risk"))
    for agent_id, tools in data["permissions"].items():
        await registry.set_permissions(pool, agent_id, tools)


class Trace:
    """Gives each request an ID (its X-Request-Id, or a new one), returns it in the reply, and logs one line
    per request. Plain ASGI on purpose: Starlette's @app.middleware adds a task per request, which cost
    noticeable CPU under load."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        rid = dict(scope["headers"]).get(b"x-request-id", b"")[:64].decode("latin-1") or uuid.uuid4().hex
        request_id.set(rid)
        started, status = time.perf_counter(), 500

        async def send_with_id(message: dict) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [*message.get("headers", []), (b"x-request-id", rid.encode("latin-1"))]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            log.info("request", extra={"fields": {"method": scope["method"], "path": scope["path"], "status": status,
                                                  "ms": round((time.perf_counter() - started) * 1000, 1)}})


app.add_middleware(Trace)


def send(reply: calls.Reply) -> Response:
    return Response(reply.body, status_code=reply.status, media_type="application/json", headers=reply.headers)


def error(status: int, code: str, message: str, **extra) -> Response:
    return send(calls.error_reply(status, code, message, **extra))


def is_admin(request: Request) -> bool:
    token = request.headers.get("x-admin-token", "")
    return secrets.compare_digest(token.encode(), request.app.state.ctx.settings.admin_token.encode())


@app.exception_handler(RequestValidationError)
async def bad_request(request: Request, exc: RequestValidationError) -> Response:
    first = exc.errors()[0]
    where = ".".join(str(part) for part in first["loc"])
    return error(400, "bad_request", f"{where}: {first['msg']}")


@app.exception_handler(Exception)
async def unexpected(request: Request, exc: Exception) -> Response:
    log.error("unhandled error", exc_info=exc)
    return error(500, "internal_error", "Something went wrong inside the gateway.",
                 headers={"X-Request-Id": request_id.get()})


# --- Endpoints ------------------------------------------------------------------------------------

@app.get("/health")
async def health(request: Request):
    try:
        await request.app.state.ctx.pool.fetchval("SELECT 1")
    except Exception:
        return error(503, "database_unavailable", "The gateway can't reach Postgres.")
    return {"status": "ok"}


class ToolIn(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    url: str = Field(pattern=r"^https?://")
    input_schema: dict
    timeout_ms: int | None = Field(default=None, gt=0, le=600_000)
    filters: dict | None = None     # {"input": [...], "output": [...]}; leave out for the defaults
    risk: Literal["read", "write", "destructive"] | None = None  # destructive: each call waits for approval;
                                                                  # leave out to keep the current one


@app.post("/tools", status_code=201)
async def register_tool(body: ToolIn, request: Request):
    if not is_admin(request):
        return error(401, "admin_only", "Send a valid X-Admin-Token header.")
    if problem := registry.schema_error(body.input_schema):
        return error(400, "invalid_schema", problem)
    if body.filters is not None and (problem := filters.config_problem(body.filters)):
        return error(400, "invalid_filters", problem)
    await registry.upsert_tool(request.app.state.ctx.pool, body.name, body.url, body.input_schema, body.timeout_ms,
                               body.filters, body.risk)
    return {"name": body.name}


@app.get("/tools")
async def list_tools(request: Request, x_agent_id: str | None = Header(default=None)):
    """Admins see every tool; an agent sees only the tools it may call."""
    if is_admin(request):
        return {"tools": await registry.list_tools(request.app.state.ctx.pool, None)}
    if x_agent_id is None or not AGENT_ID.fullmatch(x_agent_id):
        return error(401, "who_are_you", "Send X-Agent-Id (or X-Admin-Token) to list tools.")
    return {"tools": await registry.list_tools(request.app.state.ctx.pool, x_agent_id)}


class CredentialIn(BaseModel):
    credential: str


@app.put("/tools/{tool_name}/credential")
async def set_credential(tool_name: str, body: CredentialIn, request: Request):
    """Write-only: nothing ever reads the credential back out, and replies never repeat it."""
    if not is_admin(request):
        return error(401, "admin_only", "Send a valid X-Admin-Token header.")
    if not credentials.VALID.fullmatch(body.credential):
        return error(400, "bad_credential", "A credential is 16-4096 characters: letters, digits and . _ ~ + / = -")
    ctx: calls.Ctx = request.app.state.ctx
    token = credentials.encrypt(ctx.settings.credential_key, body.credential)
    if not await credentials.save(ctx.pool, tool_name, token):
        return error(404, "unknown_tool", f"No tool named {tool_name!r}.")
    await audit.write(ctx.pool, ctx.settings.audit_key, event="credential_set", agent_id="admin", tool=tool_name,
                      call_id=None, body={"tool": tool_name})   # that it changed, never the value
    return {"name": tool_name}


class PermissionsIn(BaseModel):
    tools: list[str]


@app.put("/agents/{agent_id}/tools")
async def set_permissions(agent_id: str, body: PermissionsIn, request: Request):
    if not is_admin(request):
        return error(401, "admin_only", "Send a valid X-Admin-Token header.")
    if not AGENT_ID.fullmatch(agent_id):
        return error(400, "bad_agent_id", "Agent IDs are 1-128 characters: letters, digits and . _ : -")
    if unknown := await registry.set_permissions(request.app.state.ctx.pool, agent_id, body.tools):
        return error(400, "unknown_tool", f"No tool named {unknown!r}.")
    return {"agent_id": agent_id, "tools": sorted(set(body.tools))}


async def read_body(request: Request, limit: int) -> bytes | None:
    """The raw body, or None as soon as it passes `limit` bytes: an oversized body is never held whole."""
    if int(request.headers.get("content-length") or 0) > limit:
        return None
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return None
    return bytes(body)


async def blocked(ctx: calls.Ctx, status: int, agent_id: str, tool: registry.Tool | None, action: dict) -> Response:
    """Refuse a call a filter blocked. Audited (filter and reason, not the input) when the agent may use
    the tool; anything else is junk and goes to the logs only, so floods can't hold the audit lock."""
    if tool is not None:
        await audit.write(ctx.pool, ctx.settings.audit_key, event="call_blocked", agent_id=agent_id, tool=tool.name,
                          call_id=None, body=action)
    return error(status, "blocked_by_filter", action["reason"], filter=action["filter"])


@app.post("/tools/{tool_name}/calls")
async def call_tool(tool_name: str, request: Request, x_agent_id: str = Header(), idempotency_key: str = Header()):
    ctx: calls.Ctx = request.app.state.ctx
    if not AGENT_ID.fullmatch(x_agent_id):
        return error(400, "bad_agent_id", "X-Agent-Id is 1-128 characters: letters, digits and . _ : -")
    if not 1 <= len(idempotency_key) <= 255:
        return error(400, "bad_idempotency_key", "Idempotency-Key must be 1-255 characters.")

    # Size limit first, on the raw bytes, before any other work (DESIGN §7).
    settings = ctx.settings
    raw = await read_body(request, settings.max_body_bytes)
    if raw is None or filters.nesting_depth(raw, settings.max_depth) > settings.max_depth:
        reason = (f"body is over {settings.max_body_bytes} bytes" if raw is None
                  else f"body is nested deeper than {settings.max_depth} levels")
        tool = await registry.permitted_tool(ctx.pool, x_agent_id, tool_name, settings.tool_timeout_ms)
        return await blocked(ctx, 413, x_agent_id, tool, {"filter": "size_limit", "reason": reason})
    try:  # UTF-8 only: json.loads would also take UTF-16, which slips past the byte-level depth check
        envelope = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):     # ValueError includes bytes that aren't UTF-8
        envelope = None
    tool_input = envelope.get("input") if isinstance(envelope, dict) else None
    if not isinstance(tool_input, dict):
        return error(400, "bad_request", 'The body must be JSON like {"input": {...}}.')

    # Permission before schema: an agent without access learns nothing about the tool's fields.
    tool = await registry.permitted_tool(ctx.pool, x_agent_id, tool_name, settings.tool_timeout_ms)
    if tool is None:
        if TOOL_NAME.fullmatch(tool_name) and await registry.tool_exists(ctx.pool, tool_name):
            await audit.write(ctx.pool, settings.audit_key, event="call_forbidden", agent_id=x_agent_id,
                              tool=tool_name, call_id=None, body={"reason": "agent may not call this tool"})
        return error(403, "forbidden", "This agent may not call this tool.")
    if problem := registry.input_problem(tool.input_schema, tool_input):
        field_path, message = problem
        return error(422, "invalid_input", message, field=field_path)
    if not registry.storable(tool_input):
        return error(422, "invalid_input", "Input holds NaN, a NUL character or invalid text.")
    tool_input, actions, was_blocked = await filters.run_filters(filters.specs(tool.filters, "input"), tool_input)
    if was_blocked:
        return await blocked(ctx, 400, x_agent_id, tool, actions[-1])

    admitted = await calls.admit(ctx, x_agent_id, tool, idempotency_key, tool_input, actions)
    if isinstance(admitted, calls.Reply):
        return send(admitted)
    reply = None
    if admitted.new and tool.risk != "destructive":    # a destructive call waits for a person to approve it
        reply = await calls.run(ctx, admitted.call_id, tool, tool_input, attempt=1)
    # No reply: a replay, a call waiting for approval, or one another worker took over. Read the stored one.
    return send(reply or await calls.wait_for_reply(ctx, admitted.call_id, calls.max_call_seconds(ctx.settings, tool)))


@app.get("/calls/{call_id}")
async def read_call(call_id: uuid.UUID, request: Request, x_agent_id: str = Header()):
    """The final reply once the call is finished, else 202 with its state. Only the agent that made the
    call may read it; to anyone else it doesn't exist, so call IDs can't be probed."""
    ctx: calls.Ctx = request.app.state.ctx
    if not AGENT_ID.fullmatch(x_agent_id) or not await calls.owned_by(ctx.pool, call_id, x_agent_id):
        return error(404, "call_not_found", "No call with this ID for this agent.")
    return send(await calls.wait_for_reply(ctx, call_id, max_wait_s=0))


@app.post("/calls/{call_id}/{decision}")
async def decide(call_id: uuid.UUID, decision: Literal["approve", "reject"], request: Request,
                 x_approver_id: str | None = Header(default=None)):
    """A person approves or rejects a call to a destructive tool."""
    if not is_admin(request):
        return error(401, "admin_only", "Send a valid X-Admin-Token header.")
    if x_approver_id is None or not AGENT_ID.fullmatch(x_approver_id):
        return error(400, "bad_approver_id", "Send X-Approver-Id: 1-128 characters, letters, digits and . _ : -")
    return send(await calls.decide(request.app.state.ctx, call_id, x_approver_id, decision))


AUDIT_PARAMS = {"agent", "tool", "since", "until", "after", "limit"}


@app.get("/audit")
async def read_audit(request: Request, agent: str | None = Query(default=None, pattern=f"^{AGENT_ID.pattern}$"),
                     tool: str | None = Query(default=None, pattern=f"^{TOOL_NAME.pattern}$"),
                     since: AwareDatetime | None = None, until: AwareDatetime | None = None,
                     after: int = Query(default=0, ge=0, le=2**63 - 1),
                     limit: int = Query(default=100, ge=1, le=1000)):
    """Admins only: the log holds every agent's activity."""
    if not is_admin(request):
        return error(401, "admin_only", "Send a valid X-Admin-Token header.")
    if unknown := sorted(set(request.query_params) - AUDIT_PARAMS):  # a misspelt filter must not return everything
        return error(400, "bad_request", f"Unknown query parameter {unknown[0]!r}.")
    if since and until and since >= until:
        return error(400, "bad_request", "until must be later than since.")
    return await audit.page(request.app.state.ctx.pool, after=after, limit=limit, agent=agent, tool=tool,
                            since=since, until=until)


@app.get("/audit/verify")
async def verify_audit(request: Request, mode: Literal["full", "fast"] = "full"):
    """Open, as the brief fixes it, but one at a time: a flood of full walks can't pile up."""
    ctx: calls.Ctx = request.app.state.ctx
    async with VERIFY_ONE_AT_A_TIME:
        return await audit.verify(ctx.pool, ctx.settings.audit_key, fast=mode == "fast")


VERIFY_ONE_AT_A_TIME = asyncio.Lock()
