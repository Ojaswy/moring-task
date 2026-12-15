"""Feature 6: tamper-evident audit log.

Each record stores the MAC of the one before it. MAC = HMAC-SHA256 with AUDIT_KEY, which lives
outside the database, so someone with SQL access can't re-sign the chain after editing it.
A signed head row (last seq + mac) catches deletion of the newest records.
Feature 12: keyset pages on seq, and a signed checkpoint so a fast verify reads only new records.
"""
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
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


def checkpoint_sig(key: bytes, seq: int, mac: str) -> str:
    return _sign(key, f"checkpoint:{seq}:{mac}")  # own prefix: a copied head signature is no checkpoint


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
    await conn.execute(  # one statement for both writes: every round trip here is time the lock is held
        "WITH added AS (INSERT INTO audit (seq, ts_us, event, agent_id, tool, call_id, body, prev_mac, mac)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9))"
        " UPDATE audit_head SET seq = $1, mac = $9, sig = $10 WHERE id = 1",
        record["seq"], record["ts_us"], event, agent_id, tool, call_id, record["body"], record["prev_mac"], mac,
        head_sig(key, record["seq"], mac),
    )
    return record["seq"]


async def write(pool: asyncpg.Pool, key: bytes, **record: Any) -> int:
    """Append one record in its own transaction (for events that aren't part of a call's finish)."""
    async with pool.acquire() as conn, conn.transaction():
        return await append(conn, key, **record)


def _micros(moment: datetime) -> int:
    return (moment - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(microseconds=1)


async def page(pool: asyncpg.Pool, *, after: int, limit: int, agent: str | None = None, tool: str | None = None,
               since: datetime | None = None, until: datetime | None = None) -> dict:
    """Records with seq > after, oldest first, matching every filter given (since inclusive, until exclusive).

    Pages stay stable while records are written: seq is assigned under the audit_head lock, held until
    commit, so commit order equals seq order. Once a reader sees seq n, every lower seq is already
    committed, and no record can ever appear behind its cursor. next_after is null when the page isn't
    full: the end as of now; to follow new records, ask again after the last seq seen.
    """
    conditions, args = ["seq > $1"], [after]
    for condition, value in (("agent_id =", agent), ("tool =", tool),
                             ("ts_us >=", since and _micros(since)), ("ts_us <", until and _micros(until))):
        if value is not None:
            args.append(value)
            conditions.append(f"{condition} ${len(args)}")
    # Only the filters given go into the SQL, so Postgres can pick the index that matches them.
    sql = f"SELECT * FROM audit WHERE {' AND '.join(conditions)} ORDER BY seq LIMIT ${len(args) + 1}"
    # body stays the stored JSON text: exactly what was signed, and a tampered row can't break reading.
    records = [dict(row) for row in await pool.fetch(sql, *args, limit)]
    return {"records": records, "next_after": records[-1]["seq"] if len(records) == limit else None}


def _broken(seq: int | None, reason: str) -> dict:
    return {"ok": False, "seq": seq, "reason": reason}


async def verify(pool: asyncpg.Pool, key: bytes, *, fast: bool = False, batch: int = 500) -> dict:
    """Check the chain in one snapshot. Returns {"ok": True, "records": n, "checked": k} or the first problem.

    Full mode (the default) walks every record, and when it passes records a signed checkpoint.
    Fast mode starts from that checkpoint, so its cost grows only with records written since.
    Fast mode can't see edits or deletions of records before the checkpoint: only a full verify can.
    """
    async with pool.acquire() as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            head = await conn.fetchrow("SELECT seq, mac, sig FROM audit_head WHERE id = 1")
            if head is None:
                return _broken(None, "head_missing")
            if not _same(head["sig"], head_sig(key, head["seq"], head["mac"])):
                return _broken(None, "head_signature_invalid")
            start = await _checkpoint(conn, key) if fast else await _rolled_back(conn, key, head)
            if isinstance(start, dict):
                return start
            result = await _walk(conn, key, head, *start, batch)
        if result["ok"] and not fast and head["seq"] > 0:
            # Last writer wins, never "only forward": a full verify must be able to overwrite a forged row.
            await conn.execute(
                "INSERT INTO audit_checkpoint (id, seq, mac, sig) VALUES (1, $1, $2, $3) ON CONFLICT (id)"
                " DO UPDATE SET seq = EXCLUDED.seq, mac = EXCLUDED.mac, sig = EXCLUDED.sig",
                head["seq"], head["mac"], checkpoint_sig(key, head["seq"], head["mac"]),
            )
    return result


async def _rolled_back(conn: asyncpg.Connection, key: bytes, head: asyncpg.Record) -> tuple[int, str] | dict:
    """Full mode starts at the beginning, but first: a genuine checkpoint past the head means the newest
    records were deleted and the head set back to an older signed copy. Report it rather than let this
    verify pass and overwrite the evidence. (Batches of 500 keep hashing from stalling other requests.)"""
    checkpoint = await conn.fetchrow("SELECT seq, mac, sig FROM audit_checkpoint WHERE id = 1")
    if (checkpoint and checkpoint["seq"] > head["seq"]
            and _same(checkpoint["sig"], checkpoint_sig(key, checkpoint["seq"], checkpoint["mac"]))):
        return _broken(head["seq"] + 1, "newest_records_missing") | {"missing_through": checkpoint["seq"]}
    return 0, GENESIS


async def _checkpoint(conn: asyncpg.Connection, key: bytes) -> tuple[int, str] | dict:
    """Where fast mode starts: the checkpoint's seq and mac once it and its record check out, the
    start of the chain if no full verify has passed yet, or the problem found."""
    checkpoint = await conn.fetchrow("SELECT seq, mac, sig FROM audit_checkpoint WHERE id = 1")
    if checkpoint is None:
        return 0, GENESIS
    seq, mac = checkpoint["seq"], checkpoint["mac"]
    if not _same(checkpoint["sig"], checkpoint_sig(key, seq, mac)):
        return _broken(None, "checkpoint_signature_invalid")
    row = await conn.fetchrow("SELECT * FROM audit WHERE seq = $1", seq)
    if row is None:
        return _broken(seq, "record_missing")
    if not (_same(row["mac"], mac) and _same(mac, record_mac(key, row))):
        return _broken(seq, "record_edited")
    return seq, mac


async def _walk(conn: asyncpg.Connection, key: bytes, head: asyncpg.Record, seq: int, prev: str, batch: int) -> dict:
    """Check every record after `seq` (whose mac is `prev`) up to the head."""
    expected = seq + 1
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
    return {"ok": True, "records": head["seq"], "checked": head["seq"] - seq}
