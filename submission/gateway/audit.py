"""Feature 6: tamper-evident audit log.

Each record stores the MAC of the one before it. MAC = HMAC-SHA256 with AUDIT_KEY, which lives
outside the database, so someone with SQL access can't re-sign the chain after editing it.
A signed head row (last seq + mac) catches deletion of the newest records.
"""
import hashlib
import hmac
import json
import time
from typing import Any

import asyncpg

GENESIS = "0" * 64
_SIGNED_FIELDS = ("seq", "ts_us", "event", "agent_id", "tool", "call_id", "body", "prev_mac")


def canonical(value: Any) -> str:
    """One fixed JSON spelling of a value, so equal data always hashes the same."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _sign(key: bytes, text: str) -> str:
    return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()


def record_mac(key: bytes, record: Any) -> str:
    return _sign(key, canonical({field: record[field] for field in _SIGNED_FIELDS}))


def head_sig(key: bytes, seq: int, mac: str) -> str:
    return _sign(key, f"head:{seq}:{mac}")


async def ensure_head(conn: asyncpg.Connection, key: bytes) -> None:
    """Start a chain on a fresh database only. If calls exist but the head is gone, someone wiped
    the log: verify must report that, not quietly start a new, empty chain."""
    await conn.execute(
        "INSERT INTO audit_head (id, seq, mac, sig) SELECT 1, 0, $1, $2"
        " WHERE NOT EXISTS (SELECT 1 FROM calls) ON CONFLICT DO NOTHING",
        GENESIS, head_sig(key, 0, GENESIS),
    )


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())  # bytes: str only compares ASCII safely


async def append(conn: asyncpg.Connection, key: bytes, *, event: str, agent_id: str, tool: str,
                 call_id: str | None, body: dict) -> int:
    """Add one record inside the caller's transaction. Call it last: the head lock is held until
    commit, which serializes writers (no fork) and makes seq order equal commit order."""
    head = await conn.fetchrow("SELECT seq, mac FROM audit_head WHERE id = 1 FOR UPDATE")
    if head is None:
        raise RuntimeError("Audit head is missing: the log was tampered with. Refusing to write.")
    record = {
        "seq": head["seq"] + 1, "ts_us": time.time_ns() // 1000, "event": event, "agent_id": agent_id,
        "tool": tool, "call_id": call_id, "body": canonical(body), "prev_mac": head["mac"],
    }
    mac = record_mac(key, record)
    await conn.execute(
        "INSERT INTO audit (seq, ts_us, event, agent_id, tool, call_id, body, prev_mac, mac)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
        record["seq"], record["ts_us"], event, agent_id, tool, call_id, record["body"], record["prev_mac"], mac,
    )
    await conn.execute(
        "UPDATE audit_head SET seq = $1, mac = $2, sig = $3 WHERE id = 1",
        record["seq"], mac, head_sig(key, record["seq"], mac),
    )
    return record["seq"]


async def write(pool: asyncpg.Pool, key: bytes, **record: Any) -> int:
    """Append one record in its own transaction (for events that aren't part of a call's finish)."""
    async with pool.acquire() as conn, conn.transaction():
        return await append(conn, key, **record)


def _broken(seq: int | None, reason: str) -> dict:
    return {"ok": False, "seq": seq, "reason": reason}


async def verify(pool: asyncpg.Pool, key: bytes, batch: int = 5000) -> dict:
    """Walk the whole chain in one snapshot. Returns {"ok": True, "records": n} or the first problem."""
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        head = await conn.fetchrow("SELECT seq, mac, sig FROM audit_head WHERE id = 1")
        if head is None:
            return _broken(None, "head_missing")
        if not _same(head["sig"], head_sig(key, head["seq"], head["mac"])):
            return _broken(None, "head_signature_invalid")
        expected, prev = 1, GENESIS
        while expected <= head["seq"]:
            rows = await conn.fetch(
                "SELECT * FROM audit WHERE seq BETWEEN $1 AND $2 ORDER BY seq LIMIT $3", expected, head["seq"], batch,
            )
            if not rows:
                return _broken(expected, "newest_records_missing") | {"missing_through": head["seq"]}
            for row in rows:
                if row["seq"] != expected:
                    return _broken(expected, "record_missing")
                if row["prev_mac"] != prev:
                    return _broken(expected, "chain_link_broken")
                if not _same(row["mac"], record_mac(key, row)):
                    return _broken(expected, "record_edited")
                expected, prev = expected + 1, row["mac"]
        if prev != head["mac"]:
            return _broken(head["seq"], "head_mismatch")
        return {"ok": True, "records": head["seq"]}
