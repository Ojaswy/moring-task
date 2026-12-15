"""Feature 1 (tool registry) and permissions (feature 2): which tools exist, who may call them,
and whether an input matches the tool's JSON Schema."""
import json
from dataclasses import dataclass
from functools import lru_cache

import asyncpg
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, best_match


@dataclass(frozen=True)
class Tool:
    name: str
    url: str
    input_schema: dict
    timeout_ms: int
    filters: dict | None = None     # None: the default filters (filters.DEFAULTS)
    risk: str = "read"              # read | write | destructive (each call waits for approval)
    credential_enc: bytes | None = None   # loaded once per call, so a call keeps the credential it started with


TOOL_COLUMNS = "t.name, t.url, t.input_schema, t.timeout_ms, t.filters, t.risk, t.credential_enc"


def tool_from_row(row: asyncpg.Record, default_timeout_ms: int) -> Tool:
    return Tool(row["name"], row["url"], row["input_schema"], row["timeout_ms"] or default_timeout_ms,
                row["filters"], row["risk"], row["credential_enc"])


def schema_error(schema: dict) -> str | None:
    """Why a JSON Schema can't be registered, or None if it's valid."""
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as error:
        return error.message
    return None


@lru_cache(maxsize=256)
def _validator(schema_json: str) -> Draft202012Validator:
    # Compiling a validator is the costly part; each distinct schema is compiled once.
    return Draft202012Validator(json.loads(schema_json))


def strings(value: object):
    """Every string in a JSON value, keys included, at any depth."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def storable(value: object) -> bool:
    """False for JSON that Postgres jsonb or strict JSON can't hold: NaN/Infinity, NUL, lone surrogates."""
    try:
        json.dumps(value, allow_nan=False)
        for text in strings(value):
            text.encode("utf-8")
            if "\x00" in text:
                return False
    except (ValueError, UnicodeEncodeError):
        return False
    return True


def input_problem(schema: dict, value: object) -> tuple[str, str] | None:
    """(field, message) for the most relevant schema violation, or None when the input is valid."""
    error = best_match(_validator(json.dumps(schema, sort_keys=True)).iter_errors(value))
    if error is None:
        return None
    path = list(error.absolute_path)
    if error.validator == "required":  # the error sits on the parent; name the missing field itself
        path.append(next(name for name in error.validator_value if name not in error.instance))
    return "/" + "/".join(map(str, path)), error.message


async def upsert_tool(pool: asyncpg.Pool, name: str, url: str, input_schema: dict, timeout_ms: int | None,
                      filters: dict | None, risk: str | None) -> None:
    """risk None keeps a tool's current risk ('read' for a new tool), so re-registering a destructive
    tool can't silently drop its approval step. A new URL drops the credential, so it can never be
    sent to a different host."""
    await pool.execute(
        "INSERT INTO tools (name, url, input_schema, timeout_ms, filters, risk)"
        " VALUES ($1, $2, $3, $4, $5, COALESCE($6, 'read')) ON CONFLICT (name) DO UPDATE SET"
        " url = $2, input_schema = $3, timeout_ms = $4, filters = $5, risk = COALESCE($6, tools.risk),"
        " credential_enc = CASE WHEN tools.url = $2 THEN tools.credential_enc END",
        name, url, input_schema, timeout_ms, filters, risk,
    )


async def list_tools(pool: asyncpg.Pool, agent_id: str | None) -> list[dict]:
    """Name and input schema of each tool; only the agent's own tools when agent_id is given.
    Tool URLs stay private."""
    rows = await pool.fetch(
        "SELECT name, input_schema FROM tools WHERE $1::text IS NULL"
        " OR name IN (SELECT tool FROM permissions WHERE agent_id = $1) ORDER BY name",
        agent_id,
    )
    return [dict(row) for row in rows]


async def tool_exists(pool: asyncpg.Pool, name: str) -> bool:
    return await pool.fetchval("SELECT EXISTS (SELECT 1 FROM tools WHERE name = $1)", name)


async def set_permissions(pool: asyncpg.Pool, agent_id: str, tools: list[str]) -> str | None:
    """Replace an agent's tool list. Returns the first unknown tool name instead, changing nothing."""
    async with pool.acquire() as conn, conn.transaction():
        unknown = await conn.fetchval(
            "SELECT t FROM unnest($1::text[]) AS t WHERE t NOT IN (SELECT name FROM tools) LIMIT 1", tools,
        )
        if unknown:
            return unknown
        await conn.execute("DELETE FROM permissions WHERE agent_id = $1", agent_id)
        await conn.executemany(  # ON CONFLICT: two gateways seeding at once must not crash startup
            "INSERT INTO permissions (agent_id, tool) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            [(agent_id, tool) for tool in set(tools)],
        )
    return None


async def permitted_tool(pool: asyncpg.Pool, agent_id: str, name: str, default_timeout_ms: int) -> Tool | None:
    """The tool, if this agent may call it. Unknown and forbidden look the same, on purpose."""
    row = await pool.fetchrow(
        f"SELECT {TOOL_COLUMNS} FROM tools t"
        " JOIN permissions p ON p.tool = t.name WHERE p.agent_id = $1 AND t.name = $2",
        agent_id, name,
    )
    return None if row is None else tool_from_row(row, default_timeout_ms)
