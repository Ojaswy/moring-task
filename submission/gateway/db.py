"""Postgres connection pool and schema."""
import json
from pathlib import Path

import asyncpg

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()


async def _decode_json(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def connect(url: str) -> asyncpg.Pool:
    # min_size=10: open connections at startup, not under load, where each new one stalled calls for ~1 s.
    pool = await asyncpg.create_pool(url, min_size=10, max_size=20, init=_decode_json,
                                     server_settings={"statement_timeout": "15000"})  # no query may run away
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(1)")  # two gateways may start at once
        await conn.execute(SCHEMA)
    return pool
