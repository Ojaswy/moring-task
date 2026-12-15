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
- **Shape:** one async function each in `filters.py`, `(value, config) → Verdict(allow | flag | modify | block, reason)`. All are listed in one dict, `FILTERS`.
  - Adding a filter = one function + one dict line + one entry in the tool's config.
- **Per tool:** the tool's `filters` column, `{"input": [...], "output": [...]}`, chooses its filters, in order, and their settings (`block`, `max_bytes`, `schema`).
  - It's set at registration (`POST /tools`), so changing it needs no code change.
  - A tool with no config gets the defaults: input `url_guard`, `injection_check`; output `untrusted_output`, `pii_mask`.
  - Fail closed: an exception, or an unknown filter name, blocks the call. Unknown names are also refused at registration.
  - Every action is recorded: a block as its own `call_blocked` audit record, and flags and changes in the call's audit record. The reply lists them under `filters`.
- **Size limit:** always on, not per tool, because it protects the gateway itself.
  - It checks bytes (`MAX_BODY_BYTES`, also for chunked bodies) and depth (`MAX_DEPTH`) on the raw body, before parsing. Python's JSON parser crashes on deep nesting.
  - Tool replies are read with a byte cap too (`MAX_OUTPUT_BYTES`).
  - Misses: many small calls; the rate limit covers those.
- **URL guard:** URLs anywhere in the input (also %-decoded, and overlapping, so a URL inside a URL is checked), bare internal hosts like `127.0.0.1`, and later webhook URLs.
  - Allows only http(s) and normalizes IP forms, including NAT64 and IPv4-mapped IPv6.
  - Refuses backslashes and credentials in URLs, because parsers disagree about where those hosts end.
  - Resolves names asynchronously, at most 10 URLs per input, then blocks anything that isn't globally routable.
  - Misses: DNS rebinding, redirects the tool follows, and a URL split across fields.
- **Injection check:** flags path traversal, shell and SQL patterns. Misses: encoded payloads. False positives: prose with semicolons.
- **Performance:** every pattern can only start at the start of a word, so each scan is linear. The security review found crafted 60 KB strings that took 4–10 s; they now take milliseconds.
- **Personal-data masking:** replaces emails with `[email]` and phone numbers with `[phone]` in the result. The audit log always stores masked input and never the result. Misses: names, addresses, written-out forms and bare digit runs. It deliberately skips dates.
- **Untrusted output:** a size limit, an expected output schema (from the filter's config), and phrases like "ignore previous instructions".
  - A wrong shape or size returns 502 `output_blocked`. The reason gives only where the shape broke, never the output itself.
  - Instructions are flagged unless the config says block.
  - The reply lists what was flagged or changed under `filters`.
  - Misses: paraphrased or translated injections.
- **Credential scrub:** comes with feature 11 (always on, because a tool can echo its key back).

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
- **Left out:**
  - Feature 7 (concurrency cap and breaker): the largest of the remaining features, so it lost to the four faster ones.
  - Feature 9 (background calls and webhooks).
  - Real authentication: agents and approvers identify themselves by header, as the brief allows.
  - Redis, an ORM, and migrations: the schema assumes a fresh database (`docker compose down -v` after a schema change).
  - Re-running a call after a crash, masking names, and an audit checkpoint outside the database.
- **Build order after features 1–6:** 8, then 10, 11, 12 and 13 in parallel, each in its own git worktree. Each was merged, reviewed independently and fixed.

## Changes during the day
- **Chat, checks 16–17:** the interviewers will use our webhook receiver. → It ships in Compose, allowed by `WEBHOOK_ALLOWLIST`.
- **Chat, check 5:** they check the HTTP attempt count as well as committed effects. → A call that may have reached the tool is never re-sent.
- **What we told them:**
  - An in-flight duplicate waits and returns the original response.
  - The load test keeps the rate limit on: 2,000 agents at about 6 calls a minute each.
  - Verify covers edits, deleted middle records and deleted newest records. A full database rollback needs an outside checkpoint.
- **Features 10–13, as built:**
  - **Approvals (10):**
    - `POST /calls/{id}/approve|reject` needs the admin token and `X-Approver-Id`, and is refused for the calling agent.
    - Destructive calls are never retried, so one approval allows at most one request.
    - `GET /calls/{id}` is for the calling agent only.
    - A replay after the decision returns the final reply, not the original 202.
  - **Credentials (11):**
    - Fernet encryption, loaded with the tool when a call starts, so a call keeps its credential through its retries.
    - Credentials must be 16 or more token characters, so the scrub can't be dodged by escaping.
    - A new URL drops the credential, and setting one is audited (without the value).
  - **Audit at scale (12):**
    - The checkpoint lives in its own table, `audit_checkpoint`, and the fast mode is `?mode=fast`.
    - A full verify reports a head rolled back behind the checkpoint.
    - Verify runs one at a time, in batches of 500.
  - **Performance (13):**
    - The gateway runs 4 processes (`--workers 4`): one Python process tops out near 160 calls/s.
    - Per-call CPU is lower, and connections open at startup.
    - `loadtest.py` spreads the sending across processes, so the generator isn't the bottleneck.
- **Feature 8, as built:**
  - The size limit is global and always on, not per tool.
  - A size block is audited when the agent may use the tool, and logged otherwise.
  - The output schema lives in the `untrusted_output` filter's config, not in a new registry column.
  - The hostile stub tool shows a per-tool config: an expected shape and a 20 KB limit.
  - After the security review:
    - All patterns now scan in linear time.
    - Any unexpected verdict blocks the call.
    - Bodies must be UTF-8.
    - Block records hold the filter and reason, not the input.
    - Keys are masked.
    - A config for one side keeps the defaults on the other.
    - Filter options are checked at registration.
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
| 8 | Safety filters | 12 | `test_filters.py`: check 12 (31 internal-address forms and tricks blocked; the tool is never called); check 13 (masked in the reply, absent from the audit log); check 14 (hostile output flagged or blocked, and audited); check 15 (413 in under 2 s, gateway healthy, UTF-16 refused); fail closed, including bad verdicts; linear-time scanning; per-tool config |
| 10 | Human approval | 5 | `test_approval.py`: check 18 (self-approval refused and audited; an expired call ends rejected and audited); approved runs once; racing approvers; never retried |
| 11 | Credentials | 5 | `test_credentials.py`: check 19 (never in a reply, log line, audit row or the calls table); rotation keeps calls in flight, and their retries, on the old value |
| 12 | Audit at scale | 5 | `test_audit_scale.py`: check 21 (paging while writing: nothing skipped or repeated); filters; fast verify; a rolled-back head is caught. Check 20 is in `test_audit.py`. |
| 13 | Performance | (0) | Measured, not yet proven over 5 minutes: see the README |
| | **Total proven** | **77** | 136 tests, real Postgres, real process kills |
