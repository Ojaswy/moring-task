"""A call's life: admit it, run its attempts, record the outcome, recover after a crash.
Features 2 (rate limit), 3 (idempotency), 4 (retries) and 5 (crash safety); output filters (8) run here too,
and approvals (10).

States: pending -> running -> succeeded | failed. `running` means a request may be at the tool.
A call to a destructive tool starts as pending_approval -> pending (approved) | rejected (rejected or expired).
`attempts` counts requests started: it goes up when an attempt is claimed, just before sending.
Every state change is a fenced UPDATE (WHERE state = ... AND attempts = ...), so two workers
can never both act on the same attempt, whichever gateway process they live in.
"""
import asyncio
import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import asyncpg
import httpx

from gateway import audit, credentials, filters
from gateway.config import Settings
from gateway.registry import TOOL_COLUMNS, Tool, storable, tool_from_row

log = logging.getLogger("gateway.calls")
RATE_WINDOW_S = 60


@dataclass(frozen=True)
class Ctx:
    """Everything a call needs, passed explicitly."""
    pool: asyncpg.Pool
    settings: Settings
    http: httpx.AsyncClient


@dataclass(frozen=True)
class Reply:
    status: int
    body: str                                   # JSON text, sent exactly as stored
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Admitted:
    call_id: uuid.UUID
    new: bool                                   # False: an earlier call with this key


@dataclass(frozen=True)
class Outcome:
    ok: bool
    retry: bool = False
    result: Any = None
    error: str = ""                             # timeout | connection_error | tool_error | tool_rejected | ...
    detail: str = ""
    actions: tuple = ()                         # what the output filters flagged, changed or blocked


INTERRUPTED = Outcome(ok=False, error="interrupted",
                      detail="The gateway stopped while this attempt was in flight. "
                             "The tool may or may not have acted; it was not called again.")


def error_reply(status: int, code: str, message: str, headers: dict[str, str] | None = None, **extra: Any) -> Reply:
    return Reply(status, json.dumps({"error": {"code": code, "message": message, **extra}}), headers or {})


def request_hash(tool: str, tool_input: dict) -> str:
    return hashlib.sha256(audit.canonical({"tool": tool, "input": tool_input}).encode()).hexdigest()


def lease_seconds(settings: Settings, tool: Tool) -> float:
    return (tool.timeout_ms + settings.lease_margin_ms) / 1000


def max_call_seconds(settings: Settings, tool: Tool) -> float:
    """Longest a call can take: every attempt's lease, every backoff, plus recovery-loop slack."""
    backoffs = settings.backoff_base_ms * (2 ** (settings.max_attempts - 1) - 1) / 1000
    return settings.max_attempts * lease_seconds(settings, tool) + backoffs + 2 * settings.loop_interval_ms / 1000


# --- Admission: replay check, then rate limit, then insert, in one transaction ---------------

async def admit(ctx: Ctx, agent_id: str, tool: Tool, idem_key: str, tool_input: dict,
                input_actions: list[dict]) -> Admitted | Reply:
    digest = request_hash(tool.name, tool_input)
    async with ctx.pool.acquire() as conn, conn.transaction():
        # One lock per (agent, tool) makes "count, then insert" exact under concurrency.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"{agent_id}\n{tool.name}")
        existing = await _find(conn, agent_id, idem_key)
        if existing is None:
            used, retry_after = await _rate_window(conn, agent_id, tool.name)
            if used >= ctx.settings.rate_limit_per_min:
                log.info("rate limited", extra={"fields": {"agent_id": agent_id, "tool": tool.name}})
                return error_reply(429, "rate_limited", f"Limit is {ctx.settings.rate_limit_per_min} calls "
                                   f"per {RATE_WINDOW_S}s for this agent and tool.",
                                   headers={"Retry-After": str(retry_after)})
            call_id = uuid.uuid4()
            insert = _insert_pending_approval if tool.risk == "destructive" else _insert_running
            if await insert(conn, call_id, agent_id, tool, idem_key, digest, tool_input, input_actions, ctx.settings):
                return Admitted(call_id, new=True)
            existing = await _find(conn, agent_id, idem_key)  # same key raced in through another tool
    if existing["request_hash"] != digest:
        return error_reply(422, "idempotency_key_reused", "This Idempotency-Key was already used with different input.")
    return Admitted(existing["id"], new=False)


async def _find(conn: asyncpg.Connection, agent_id: str, idem_key: str) -> asyncpg.Record | None:
    return await conn.fetchrow(
        "SELECT id, request_hash FROM calls WHERE agent_id = $1 AND idem_key = $2", agent_id, idem_key,
    )


async def _rate_window(conn: asyncpg.Connection, agent_id: str, tool: str) -> tuple[int, int]:
    """Calls admitted in the last 60 s (a sliding log), and seconds until the oldest one leaves it.
    clock_timestamp(), not now(): now() is frozen at transaction start, stale after the lock wait."""
    row = await conn.fetchrow(
        "SELECT count(*) AS used,"
        " ceil(extract(epoch FROM min(created_at) + make_interval(secs => $3) - clock_timestamp()))::int AS wait"
        " FROM calls WHERE agent_id = $1 AND tool = $2"
        " AND created_at > clock_timestamp() - make_interval(secs => $3)",
        agent_id, tool, RATE_WINDOW_S,
    )
    return row["used"], max(row["wait"] or 1, 1)


async def _insert_running(conn: asyncpg.Connection, call_id: uuid.UUID, agent_id: str, tool: Tool, idem_key: str,
                          digest: str, tool_input: dict, input_actions: list[dict], settings: Settings) -> bool:
    """Write-ahead: the row says `running` (attempt 1) before any request leaves."""
    inserted = await conn.fetchval(
        "INSERT INTO calls (id, agent_id, tool, idem_key, request_hash, input, filter_actions, state, attempts,"
        " lease_until) VALUES ($1, $2, $3, $4, $5, $6, $7, 'running', 1, clock_timestamp() + make_interval(secs => $8))"
        " ON CONFLICT (agent_id, idem_key) DO NOTHING RETURNING id",
        call_id, agent_id, tool.name, idem_key, digest, tool_input, input_actions, lease_seconds(settings, tool),
    )
    return inserted is not None


async def _insert_pending_approval(conn: asyncpg.Connection, call_id: uuid.UUID, agent_id: str, tool: Tool,
                                   idem_key: str, digest: str, tool_input: dict, input_actions: list[dict],
                                   settings: Settings) -> bool:
    """A destructive call waits for a person: no attempt yet, and a deadline for the decision."""
    inserted = await conn.fetchval(
        "INSERT INTO calls (id, agent_id, tool, idem_key, request_hash, input, filter_actions, state, attempts,"
        " approval_expires_at) VALUES ($1, $2, $3, $4, $5, $6, $7, 'pending_approval', 0,"
        " clock_timestamp() + make_interval(secs => $8)) ON CONFLICT (agent_id, idem_key) DO NOTHING RETURNING id",
        call_id, agent_id, tool.name, idem_key, digest, tool_input, input_actions, settings.approval_ttl_s,
    )
    return inserted is not None


# --- Running attempts ---------------------------------------------------------------------------

async def run(ctx: Ctx, call_id: uuid.UUID, tool: Tool, tool_input: dict, attempt: int) -> Reply | None:
    """Run attempts until the call finishes (its final reply) or another worker takes it over (None).
    The caller must hold the claim for `attempt` (state = running, attempts = attempt)."""
    while True:
        outcome = await _send(ctx, tool, call_id, tool_input, attempt)
        if outcome.ok:
            outcome = await _filter_output(tool, outcome)
        # A destructive call is never retried: one approval allows at most one request to the tool.
        if outcome.ok or not outcome.retry or attempt >= ctx.settings.max_attempts or tool.risk == "destructive":
            return await finish(ctx, call_id, attempt, outcome)
        delay = ctx.settings.backoff_base_ms * 2 ** (attempt - 1) / 1000
        if not await _release(ctx, call_id, attempt, delay):
            return None                         # already finished elsewhere (the crash sweeper)
        await asyncio.sleep(delay)
        attempt = await claim(ctx, call_id, tool)
        if attempt is None:
            return None                         # the recovery loop claimed it and carries on


async def _send(ctx: Ctx, tool: Tool, call_id: uuid.UUID, tool_input: dict, attempt: int) -> Outcome:
    started = time.perf_counter()
    try:
        # A hard deadline for the whole attempt: httpx timeouts apply per read, so a tool
        # that trickles bytes would never trip them.
        async with asyncio.timeout(tool.timeout_ms / 1000):
            outcome = await _post(ctx, tool, call_id, tool_input, attempt)
    except TimeoutError:
        outcome = Outcome(ok=False, retry=True, error="timeout", detail=f"No answer within {tool.timeout_ms} ms.")
    except httpx.TransportError as error:
        outcome = Outcome(ok=False, retry=True, error="connection_error", detail=type(error).__name__)
    except httpx.HTTPError as error:  # e.g. a body that can't be decoded: retrying won't fix it
        outcome = Outcome(ok=False, error="bad_tool_output", detail=type(error).__name__)
    log.info("tool attempt", extra={"fields": {
        "call_id": str(call_id), "tool": tool.name, "attempt": attempt,
        "tool_ms": round((time.perf_counter() - started) * 1000, 1), "outcome": outcome.error or "ok",
    }})
    return outcome


async def _post(ctx: Ctx, tool: Tool, call_id: uuid.UUID, tool_input: dict, attempt: int) -> Outcome:
    """One HTTP request. The reply is read with a byte cap, so a huge answer can't fill memory.
    The tool's credential (feature 11) came with the tool when the call started, so every attempt of a
    call uses the same one; it's scrubbed from the result, because a tool can echo it back.
    Headers are never logged."""
    headers = {"Idempotency-Key": str(call_id), "X-Attempt": str(attempt)}
    try:
        credential = credentials.decrypt(ctx.settings.credential_key, tool.credential_enc) if tool.credential_enc else None
    except credentials.InvalidToken:      # fail closed: never call the tool without its credential
        log.error("tool credential can't be decrypted", extra={"fields": {"tool": tool.name}})
        return Outcome(ok=False, error="credential_unreadable",
                       detail="The gateway can't decrypt this tool's credential; an admin must set it again.")
    if credential:
        headers["Authorization"] = f"Bearer {credential}"
    async with ctx.http.stream("POST", tool.url, json=tool_input, headers=headers) as response:
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > ctx.settings.max_output_bytes:
                return Outcome(ok=False, error="bad_tool_output",
                               detail=f"Tool output is over {ctx.settings.max_output_bytes} bytes.")
        outcome = _judge(response.status_code, bytes(body))
    if credential and outcome.ok:
        return Outcome(ok=True, result=credentials.scrub(outcome.result, credential))
    return outcome


def _judge(status: int, body: bytes) -> Outcome:
    if status >= 500:
        return Outcome(ok=False, retry=True, error="tool_error", detail=f"Tool answered HTTP {status}.")
    if status >= 400:  # the input is wrong for the tool; trying again won't help
        return Outcome(ok=False, error="tool_rejected", detail=f"Tool answered HTTP {status}.")
    try:
        result = json.loads(body)
    except (ValueError, RecursionError):    # RecursionError: nested too deeply to parse
        return Outcome(ok=False, error="bad_tool_output", detail="Tool answered with something that isn't usable JSON.")
    if not storable(result):
        return Outcome(ok=False, error="bad_tool_output", detail="Tool output holds NaN, NUL or invalid text.")
    return Outcome(ok=True, result=result)


async def _filter_output(tool: Tool, outcome: Outcome) -> Outcome:
    """Output filters see the result before it's stored or returned. A block is final: no retry."""
    result, actions, blocked = await filters.run_filters(filters.specs(tool.filters, "output"), outcome.result)
    if blocked:
        return Outcome(ok=False, error="output_blocked", detail=actions[-1]["reason"], actions=tuple(actions))
    return Outcome(ok=True, result=result, actions=tuple(actions))


async def _release(ctx: Ctx, call_id: uuid.UUID, attempt: int, delay_s: float) -> bool:
    status = await ctx.pool.execute(
        "UPDATE calls SET state = 'pending', lease_until = NULL,"
        " next_attempt_at = clock_timestamp() + make_interval(secs => $3)"
        " WHERE id = $1 AND state = 'running' AND attempts = $2",
        call_id, attempt, delay_s,
    )
    return status == "UPDATE 1"


async def claim(ctx: Ctx, call_id: uuid.UUID, tool: Tool) -> int | None:
    """Take the next attempt of a pending call. Atomic: exactly one claimer wins."""
    return await ctx.pool.fetchval(
        "UPDATE calls SET state = 'running', attempts = attempts + 1, next_attempt_at = NULL,"
        " lease_until = clock_timestamp() + make_interval(secs => $2)"
        " WHERE id = $1 AND state = 'pending' RETURNING attempts",
        call_id, lease_seconds(ctx.settings, tool),
    )


async def finish(ctx: Ctx, call_id: uuid.UUID, attempt: int, outcome: Outcome) -> Reply | None:
    """Store the final reply and its audit record in one transaction, and return that reply.
    None if someone else finished this attempt first."""
    async with ctx.pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(  # the fence: only the holder of this attempt gets the row
            "SELECT agent_id, tool, input, filter_actions, created_at FROM calls"
            " WHERE id = $1 AND state = 'running' AND attempts = $2 FOR UPDATE",
            call_id, attempt,
        )
        if row is None:
            return None
        actions = [*row["filter_actions"], *outcome.actions]
        state, status, payload = _render(call_id, attempt, outcome, actions)
        reply = Reply(status, json.dumps(payload))    # stored as sent: replays match byte for byte
        finished_at = await conn.fetchval(
            "UPDATE calls SET state = $2, response_status = $3, response = $4, filter_actions = $5,"
            " lease_until = NULL, finished_at = clock_timestamp() WHERE id = $1 RETURNING finished_at",
            call_id, state, status, reply.body, actions,
        )
        # Personal data stays out of the audit log: the input is masked and the tool's result left out.
        outcome_only = {key: value for key, value in payload.items() if key != "result"}
        await audit.append(
            conn, ctx.settings.audit_key, event=f"call_{state}", agent_id=row["agent_id"], tool=row["tool"],
            call_id=str(call_id), body={"input": filters.mask(row["input"]), "attempts": attempt,
                                        "outcome": outcome_only, "created_at": row["created_at"],
                                        "finished_at": finished_at},
        )
    return reply


def _render(call_id: uuid.UUID, attempts: int, outcome: Outcome, actions: list[dict]) -> tuple[str, int, dict]:
    if outcome.ok:
        state, status = "succeeded", 200
        payload = {"call_id": str(call_id), "state": state, "attempts": attempts, "result": outcome.result}
    else:
        state, status = "failed", 502
        payload = {"call_id": str(call_id), "state": state, "attempts": attempts,
                   "error": {"code": outcome.error, "message": outcome.detail}}
    if actions:
        payload["filters"] = actions        # what the safety filters flagged, changed or blocked
    return state, status, payload


async def wait_for_reply(ctx: Ctx, call_id: uuid.UUID, max_wait_s: float) -> Reply:
    """The stored final reply; waits while the call is still in flight (an in-flight duplicate).
    A call waiting for approval answers 202 at once: a person may take minutes to decide."""
    give_up = time.monotonic() + max_wait_s
    while True:
        row = await ctx.pool.fetchrow("SELECT state, response_status, response FROM calls WHERE id = $1", call_id)
        if row["response"] is not None:
            return Reply(row["response_status"], row["response"])
        if row["state"] == "pending_approval" or time.monotonic() >= give_up:
            return Reply(202, json.dumps({"call_id": str(call_id), "state": row["state"]}))
        await asyncio.sleep(0.05)


async def owned_by(pool: asyncpg.Pool, call_id: uuid.UUID, agent_id: str) -> bool:
    return await pool.fetchval("SELECT EXISTS (SELECT 1 FROM calls WHERE id = $1 AND agent_id = $2)",
                               call_id, agent_id)


# --- Approval (feature 10): a person decides on each call to a destructive tool --------------------

UNAPPROVED = {  # error code -> (audit event, message) for a call that ends without ever running
    "approval_rejected": ("call_rejected", "A person rejected this call. The tool was not called."),
    "approval_expired": ("call_expired", "Nobody approved this call in time. The tool was not called."),
}


async def decide(ctx: Ctx, call_id: uuid.UUID, approver_id: str, decision: str) -> Reply:
    """Approve or reject a call that waits for approval. The row lock makes the first decision, or the
    expiry sweep, the only one that counts. An approved call becomes `pending`: the recovery loop runs it."""
    async with ctx.pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "SELECT agent_id, tool, state, input, created_at, approval_expires_at,"
            " approval_expires_at <= clock_timestamp() AS expired FROM calls WHERE id = $1 FOR UPDATE",
            call_id,
        )
        if row is None:
            return error_reply(404, "call_not_found", "No call with this ID.")
        if row["state"] != "pending_approval":
            return error_reply(409, "not_pending_approval", f"This call is {row['state']}; it can't be decided now.")
        if row["expired"]:
            await _end_unapproved(conn, ctx.settings, call_id, row, "approval_expired",
                                  {"approval_expires_at": row["approval_expires_at"]})
            return error_reply(409, "approval_expired", UNAPPROVED["approval_expired"][1])
        record = {"agent_id": row["agent_id"], "tool": row["tool"], "call_id": str(call_id),
                  "body": {"approver_id": approver_id, "decision": decision}}
        if approver_id == row["agent_id"]:  # the call stays pending, for someone else to decide
            await audit.append(conn, ctx.settings.audit_key, event="approval_refused_self", **record)
            return error_reply(403, "self_approval", "The agent that made a call can't decide on it.")
        if decision == "reject":
            await _end_unapproved(conn, ctx.settings, call_id, row, "approval_rejected", record["body"])
            return Reply(200, json.dumps({"call_id": str(call_id), "state": "rejected"}))
        await conn.execute(
            "UPDATE calls SET state = 'pending', next_attempt_at = clock_timestamp() WHERE id = $1", call_id,
        )
        await audit.append(conn, ctx.settings.audit_key, event="call_approved", **record)
        return Reply(200, json.dumps({"call_id": str(call_id), "state": "pending"}))


async def expire(ctx: Ctx, call_id: uuid.UUID) -> bool:
    """Reject a call nobody approved in time. False if a decision got to it first."""
    async with ctx.pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(  # the fence, as in finish(): only a call still waiting and overdue
            "SELECT agent_id, tool, input, created_at, approval_expires_at FROM calls WHERE id = $1"
            " AND state = 'pending_approval' AND approval_expires_at <= clock_timestamp() FOR UPDATE",
            call_id,
        )
        if row is None:
            return False
        await _end_unapproved(conn, ctx.settings, call_id, row, "approval_expired",
                              {"approval_expires_at": row["approval_expires_at"]})
    return True


async def _end_unapproved(conn: asyncpg.Connection, settings: Settings, call_id: uuid.UUID, row: asyncpg.Record,
                          code: str, audit_body: dict) -> None:
    """State `rejected`, the stored final reply (403) and the audit record, in the caller's transaction,
    which holds the row lock."""
    event, message = UNAPPROVED[code]
    payload = {"call_id": str(call_id), "state": "rejected", "attempts": 0,
               "error": {"code": code, "message": message}}
    await conn.execute(
        "UPDATE calls SET state = 'rejected', response_status = 403, response = $2, finished_at = clock_timestamp()"
        " WHERE id = $1",
        call_id, json.dumps(payload),
    )
    await audit.append(conn, settings.audit_key, event=event, agent_id=row["agent_id"], tool=row["tool"],
                       call_id=str(call_id), body={**audit_body, "input": filters.mask(row["input"]),
                                                   "created_at": row["created_at"]})


# --- Recovery: what a restarted (or any other) gateway does about unfinished calls --------------

async def recover(ctx: Ctx, tasks: asyncio.TaskGroup) -> None:
    """One pass. `running` past its lease: the gateway died mid-attempt, so the tool may have acted;
    mark it interrupted and never send it again. `pending_approval` past its deadline: reject it.
    `pending` and due: no request is out; run it."""
    for row in await ctx.pool.fetch(
        "SELECT id, attempts FROM calls WHERE state = 'running' AND lease_until < clock_timestamp()"
    ):
        await finish(ctx, row["id"], row["attempts"], INTERRUPTED)
    for row in await ctx.pool.fetch(
        "SELECT id FROM calls WHERE state = 'pending_approval' AND approval_expires_at <= clock_timestamp()"
    ):
        await expire(ctx, row["id"])
    for row in await ctx.pool.fetch(
        f"SELECT c.id, c.input, {TOOL_COLUMNS} FROM calls c"
        " JOIN tools t ON t.name = c.tool WHERE c.state = 'pending' AND c.next_attempt_at <= clock_timestamp()"
    ):
        tool = tool_from_row(row, ctx.settings.tool_timeout_ms)
        attempt = await claim(ctx, row["id"], tool)
        if attempt is not None:
            tasks.create_task(_logged(run(ctx, row["id"], tool, row["input"], attempt)))


async def _logged(work) -> None:
    try:
        await work
    except Exception:  # the call stays `running` and the sweeper ends it as interrupted
        log.exception("background attempt failed")


async def recovery_loop(ctx: Ctx) -> None:
    """Runs from startup until shutdown. Cancelling it cancels the attempts it started, too."""
    async with asyncio.TaskGroup() as tasks:
        while True:
            try:
                await recover(ctx, tasks)
            except Exception:  # a database blip must not kill the loop; the next pass retries
                log.exception("recovery pass failed")
            await asyncio.sleep(ctx.settings.loop_interval_ms / 1000)
