# Design note

- **Setup:** FastAPI, Postgres, a stub app with 5 tools plus `echo` (always 200, cap ≥ 10), and a webhook receiver.
  - `docker compose up` starts it. `docker compose run --rm tests` runs the tests.
  - `GET /health`. Logs are JSON lines carrying a request ID; every tool attempt logs `tool_ms`, which covers latency per tool.
- **All state lives in Postgres.** Nothing is kept in memory, so it stays correct after a restart and with several processes.
- **Environment settings:** timeouts, attempts, backoff, rate limit, body size and depth, breaker, approval TTL, webhook allowlist, database URL. Secrets: `AUDIT_KEY`, `CREDENTIAL_KEY`, `WEBHOOK_SECRET`, `ADMIN_TOKEN`.

## 1. Data model
- **`tools`:** url, input/output schema, risk, `max_in_flight`, `timeout_ms`, `filters` (jsonb), breaker (`failures`, `open_until`), `credential_enc`.
- **`permissions`:** (agent, tool). Comes from a seed file or an admin endpoint that needs `ADMIN_TOKEN`, so agents can't register tools.
- **`calls`:** one row per call.
  - Columns: agent, tool, `idem_key`, `request_hash`, raw `input` (never logged or returned), `state`, `attempts`, `lease_until`, `next_attempt_at`, and the final `response` stored as sent text, so replays match byte for byte. Webhook and approval columns come with features 9 and 10.
  - UNIQUE (agent, `idem_key`).
- **`audit`:** `seq` (no gaps), `ts_us`, agent, tool, `call_id`, `event`, `body` (canonical JSON stored as text), `prev_mac` (UNIQUE), `mac`.
  - Only text and bigint columns, so stored bytes hash the same on every read.
- **`audit_head`:** one signed row with the last `seq` and `mac`, plus the checkpoint.

## 2. Rate limit
- **Sliding-window log over `calls` rows**, inside the admission transaction:
  1. `pg_advisory_xact_lock(agent, tool)`.
  2. Count rows newer than `clock_timestamp() - 60s`.
  3. Insert if under 10, else 429 with `Retry-After`.
- **Why it's exact:** the lock serializes concurrent calls. The rows and the database clock survive a restart. We use `clock_timestamp()` because `now()` would be stale after waiting for the lock.
- **Why a log:** a fixed window allows 20 across a minute boundary, and a token bucket about 20 per 60 seconds. Only a log enforces "at most 10 in any 60 seconds".
- **Refused calls and replays don't count:** they insert no row.

## 3. No double runs
- **States:** `pending_approval → pending → running → succeeded | failed | rejected`. `attempts` counts HTTP requests actually sent, which the chat says they check.
- **Idempotency key:** required, scoped to the agent.
  - The insert uses `ON CONFLICT DO NOTHING`. A duplicate gets the original response: sync duplicates wait up to the longest a call can take (every attempt's lease plus every backoff), and a 202 is just `{call_id}`.
  - Same key with different input → 422, and nothing runs.
  - 429 and 503 roll back, so the key stays free.
- **Write-ahead:** a call is committed as `running` before the request leaves, inline for a sync first attempt.
  - Retries and async calls use one atomic claim: `UPDATE … WHERE state='pending'`. The winner runs the attempt; everyone else waits.
- **Fenced finish:** `UPDATE … WHERE state='running' AND attempts=$n`. If the handler and the crash sweeper race, the loser updates 0 rows and drops its result.
- **After a crash** (the loop runs at startup, then every `LOOP_INTERVAL_MS`): `pending` calls run. `running` calls past their lease (timeout plus margin) become `failed: interrupted` and are never re-sent.
- **Timeouts retry, crashes don't.** Feature 4 requires timeout retries, and each attempt sends `Idempotency-Key: <call_id>` to the tool. After a crash we choose at most once: if the tool committed but we died, the result is 1 effect, 1 attempt, `interrupted`.

## 4. Audit chain
- **Recorded:** admitted calls (who, tool, input, outcome, timestamps, attempts, filter actions), filter blocks, 403s for registered tools, and approval events.
  - The outcome excludes the tool's result, which can hold personal data. Input gets masked once feature 8 exists.
  - 400, 413, 422, 429, 503 and 403s for unknown tools go to the logs only, so junk floods never take the chain lock.
- **`mac = HMAC(AUDIT_KEY, canonical JSON including prev_mac)`.** The key isn't in the database, so SQL access can't re-sign an edited chain. A plain hash can be recomputed.
- **No forks:** the append happens in the finish transaction under `audit_head FOR UPDATE`, taken last, with `seq = head + 1`. `UNIQUE(prev_mac)` backs this up.
- **`/audit/verify`** returns `ok` or the first broken `seq`:
  - MAC mismatch → the record was edited.
  - Gap → a middle record was deleted.
  - Last record doesn't match the head → newest records were deleted.
  - Head missing → the whole log was wiped. A restart won't start a fresh chain while calls exist.
- **Why no gaps:** numbering under the lock makes `seq` order match commit order, so deletions show up and pages stay stable. A Postgres sequence would skip numbers on rollback.
- **Personal data:** only masked values are stored. No raw hash either, because a phone number's hash can be brute-forced.
- **Limit:** restoring the whole database from an older copy still verifies. Catching that needs a checkpoint outside the database.

## 5. Concurrency
- **A slot is a `running` row with a live lease**, so a crash can't leak one. The lease expires when the abandoned request would have timed out anyway.
- **The cap:** the claim locks the tool row and counts live rows. When full, a sync call gets 503. Async calls and retries reschedule until their `deadline`, without using an attempt.
- **Breaker:** after `BREAKER_THRESHOLD` failures in a row (5xx, timeout, connection; never 4xx), set `open_until`. While open, sync calls get 503 immediately and spend no quota.
  - After the cooldown, the first claim extends `open_until` and becomes the single probe. Success closes the breaker; failure reopens it.
  - The breaker is written only when its state changes.
- **Retries use the same claim**, so they also take a slot and respect the breaker.
- **The slow stub stops on disconnect**, so a timeout can't push the tool over its cap. A real tool might keep working after we hang up; we state that openly.

## 6. Safety filters
- **Shape:** one function each in `filters.py`, `(value, cfg) → allow | flag | modify | block`, plus a reason. All are listed in one dict.
  - Adding a filter = one function + one dict line + one entry in the tool's config.
- **Per tool:** the tool's `filters` config chooses its filters and whether each blocks or flags.
  - Fail closed: an error or an unknown filter name blocks the call.
  - Every action goes into the audit record.
- **Size limit:** bytes and depth, checked on the raw body before parsing (Python's JSON parser crashes on deep nesting). Misses: many small calls; the rate limit covers those.
- **URL guard:** URLs in the input, and webhook URLs. Allows only http(s), normalizes IP forms, resolves the host asynchronously, then blocks private, loopback, link-local, metadata and IPv6 addresses. Misses: DNS rebinding and redirects.
- **Injection check:** flags path traversal, shell and SQL patterns. Misses: encoded payloads. False positives: names like "O'Brien".
- **Personal-data masking:** replaces emails with `[email]` and phone numbers with `[phone]`, in the result and the audit log. Misses: names, addresses and written-out forms. It may also mask ID numbers.
- **Untrusted output:** a size cap, the tool's output schema, and phrases like "ignore previous instructions". A block returns 502; a flag adds `warnings`. Misses: paraphrased injections.
- **Credential scrub:** always on, because a tool can echo its key back.

## 7. Order of checks
1. **Size and depth → 413.** Cheapest check, and it protects the rest.
2. **Agent and permission → 403.** An unknown tool also gets 403. Done before schema validation so a refused agent learns nothing about the tool.
3. **Schema → 422,** naming the field.
4. **Input filters → 400.**
5. **Admission transaction:** replay → rate limit 429 → breaker 503 → cap 503 → insert.
   - Replays cost no quota, and refusals roll back. Destructive calls return 202 here, pending approval.
6. **Tool call:** a hard `asyncio` deadline per attempt (httpx times out per read, not per call), backoff, at most 3 attempts, then 502.
7. **Output filters,** masking and credential scrub, before anything is stored.
8. **Finish transaction:** state, result and audit record.

## 8. Features 9–13
- **9. Async calls and webhooks:**
  - `"mode": "async"` returns 202. The loop claims the call with `SKIP LOCKED`; the agent can poll `GET /calls/{id}`.
  - The webhook is queued in the same commit as the result. `Webhook-Id = call_id`, signed with `HMAC(secret, ts.body)`, retried until 2xx.
  - URL-guarded at submit and again at send; no redirects followed.
- **10. Approvals:**
  - Approve needs `ADMIN_TOKEN` and `X-Approver-Id`, then `SELECT … FOR UPDATE` and a branch: expired → rejected, already decided → 409, self-approval → 403 (audited).
  - The loop expires overdue calls.
- **11. Credentials:**
  - Fernet encryption (no encryption in the standard library), set through a write-only endpoint.
  - Decrypted per attempt, so rotating means one `UPDATE` and in-flight requests keep the old key.
  - A test searches every response, log line and audit row for the key.
- **12. Audit at scale:**
  - Keyset pages on `seq` (`?agent&tool&from&to&after`), stable while new records are written.
  - The signed head catches deletion of the newest records.
  - `?since=checkpoint` is the fast mode; the full walk stays the default.
- **13. Performance:**
  - An open-loop generator sends 200 calls a second to `echo` for 5 minutes, with all checks on and 2,000 agents to stay inside the rate limit.
  - Reports p50/p95/p99 of the time we add (total minus tool time), errors and memory.
  - Likely bottleneck: the `audit_head` lock.

## 9. Not building
- **Left out:** real authentication (agents identify themselves by header, as the brief allows), Redis, an ORM or migrations, re-running a call after a crash, masking names, an audit checkpoint outside the database, and running several gateway processes.
- **Build order after features 1–6:** 8 → 7 → 12 → 11 → 10 → 13 → 9. That's most points per minute first; 9 is cut first if time runs short.

## Changes during the day
- **Chat, checks 16–17:** the interviewers will use our webhook receiver. → It ships in Compose, allowed by `WEBHOOK_ALLOWLIST`.
- **Chat, check 5:** they check the HTTP attempt count as well as committed effects. → A call that may have reached the tool is never re-sent.
- **What we told them:**
  - An in-flight duplicate waits and returns the original response.
  - The load test keeps the rate limit on: 2,000 agents at about 6 calls a minute each.
  - Verify covers edits, deleted middle records and deleted newest records. A full database rollback needs an outside checkpoint.
- **After code review (features 1–6):**
  - Audit records leave out tool results.
  - A 403 is audited only for registered tools.
  - An agent's `GET /tools` lists only the tools it may call.
  - Verify reports a wiped log.
  - Input that Postgres can't store (NUL characters, NaN) gets a 422.
  - Per-tool latency is a log line rather than a `/metrics` endpoint.

## What I've proven

| # | Feature | Pts | Proven by (`submission/tests/`) |
|---|---|---|---|
| 1 | Tool registry | 4 | `test_registry.py`: check 8 (a bad field is named; the tool is never called) |
| 2 | Policy engine | 10 | `test_policy.py`: check 9; check 1 (exactly 10 of 50, across two gateways); still exact after a restart |
| 3 | Idempotency | 10 | `test_idempotency.py`: check 2 (identical replies during and after; 1 attempt); 8 simultaneous first requests run once |
| 4 | Retries | 6 | `test_retries.py`: check 3 (growing waits; every call finishes); check 4 (timeout fires, gateway stays responsive); 4xx not retried |
| 5 | Crash safety | 10 | `test_crash.py`: check 5 (real kill mid-call → interrupted, 1 attempt); a kill during backoff resumes and runs once |
| 6 | Audit chain | 10 | `test_audit.py`: checks 6, 7, 20; two gateways writing at once never fork; a wiped log is reported |
| | **Total so far** | **50** | 32 tests, real Postgres, real process kills |
