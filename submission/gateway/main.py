"""HTTP layer: validate, then hand over to registry, calls and audit.
The order of checks follows docs/DESIGN.md §7."""
import asyncio
import contextvars
import json
import logging
import re
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response
from pydantic import BaseModel, Field

from gateway import audit, calls, config, db, registry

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
log = logging.getLogger("gateway")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = config.load()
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


async def seed(pool, path: Path) -> None:
    """Load tools and permissions on first start only, so later admin changes survive restarts."""
    if await pool.fetchval("SELECT EXISTS (SELECT 1 FROM tools)"):
        return
    data = json.loads(path.read_text())
    for tool in data["tools"]:
        await registry.upsert_tool(pool, tool["name"], tool["url"], tool["input_schema"], tool.get("timeout_ms"))
    for agent_id, tools in data["permissions"].items():
        await registry.set_permissions(pool, agent_id, tools)


@app.middleware("http")
async def trace(request: Request, call_next):
    request_id.set(request.headers.get("x-request-id") or uuid.uuid4().hex)
    started, status = time.perf_counter(), 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers["X-Request-Id"] = request_id.get()
        return response
    finally:
        log.info("request", extra={"fields": {"method": request.method, "path": request.url.path, "status": status,
                                              "ms": round((time.perf_counter() - started) * 1000, 1)}})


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


@app.post("/tools", status_code=201)
async def register_tool(body: ToolIn, request: Request):
    if not is_admin(request):
        return error(401, "admin_only", "Send a valid X-Admin-Token header.")
    if problem := registry.schema_error(body.input_schema):
        return error(400, "invalid_schema", problem)
    await registry.upsert_tool(request.app.state.ctx.pool, body.name, body.url, body.input_schema, body.timeout_ms)
    return {"name": body.name}


@app.get("/tools")
async def list_tools(request: Request, x_agent_id: str | None = Header(default=None)):
    """Admins see every tool; an agent sees only the tools it may call."""
    if is_admin(request):
        return {"tools": await registry.list_tools(request.app.state.ctx.pool, None)}
    if x_agent_id is None or not AGENT_ID.fullmatch(x_agent_id):
        return error(401, "who_are_you", "Send X-Agent-Id (or X-Admin-Token) to list tools.")
    return {"tools": await registry.list_tools(request.app.state.ctx.pool, x_agent_id)}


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


class CallIn(BaseModel):
    input: dict


@app.post("/tools/{tool_name}/calls")
async def call_tool(tool_name: str, body: CallIn, request: Request,
                    x_agent_id: str = Header(), idempotency_key: str = Header()):
    ctx: calls.Ctx = request.app.state.ctx
    if not AGENT_ID.fullmatch(x_agent_id):
        return error(400, "bad_agent_id", "X-Agent-Id is 1-128 characters: letters, digits and . _ : -")
    if not 1 <= len(idempotency_key) <= 255:
        return error(400, "bad_idempotency_key", "Idempotency-Key must be 1-255 characters.")

    # Permission before schema: an agent without access learns nothing about the tool's fields.
    tool = await registry.permitted_tool(ctx.pool, x_agent_id, tool_name, ctx.settings.tool_timeout_ms)
    if tool is None:
        if TOOL_NAME.fullmatch(tool_name) and await registry.tool_exists(ctx.pool, tool_name):
            await audit.write(ctx.pool, ctx.settings.audit_key, event="call_forbidden", agent_id=x_agent_id,
                              tool=tool_name, call_id=None, body={"reason": "agent may not call this tool"})
        return error(403, "forbidden", "This agent may not call this tool.")
    if problem := registry.input_problem(tool.input_schema, body.input):
        field_path, message = problem
        return error(422, "invalid_input", message, field=field_path)
    if not registry.storable(body.input):
        return error(422, "invalid_input", "Input holds NaN, a NUL character or invalid text.")

    admitted = await calls.admit(ctx, x_agent_id, tool, idempotency_key, body.input)
    if isinstance(admitted, calls.Reply):
        return send(admitted)
    if admitted.new:
        await calls.run(ctx, admitted.call_id, tool, body.input, attempt=1)
    return send(await calls.wait_for_reply(ctx, admitted.call_id, calls.max_call_seconds(ctx.settings, tool)))


@app.get("/audit/verify")
async def verify_audit(request: Request):
    ctx: calls.Ctx = request.app.state.ctx
    return await audit.verify(ctx.pool, ctx.settings.audit_key)
