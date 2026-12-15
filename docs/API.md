# API spec

Base URL: `http://localhost:8000` after `docker compose up --build`. Stub tools: `http://localhost:9000`. Every request and reply body is JSON. Examples use `curl` in a bash-style shell.

## Gateway API

### Who's calling
- **An agent** sends `X-Agent-Id` (1–128 characters: letters, digits and `. _ : -`). There's no real authentication, as the brief allows.
- **An admin** sends `X-Admin-Token` to register tools, set permissions and credentials, approve calls, and read the audit log. The Compose default is `dev-only-admin-token`.
- **Every reply** carries `X-Request-Id`: yours if you send one, otherwise a new one. The gateway's JSON log lines carry the same ID.

### Idempotency
- **Required:** every call sends an `Idempotency-Key` header, 1–255 characters. Keys are scoped to the agent, so two agents can use the same key.
- **Same key, same input:** you get the original reply byte for byte, and the tool isn't called again. If the original is still running, the duplicate waits for it and then gets the same reply.
- **Same key, different input or another tool:** `422 idempotency_key_reused`. Nothing runs.
- **Refused before admission:** a call refused with 400, 403, 413, 422 or 429 doesn't use up its key.
- **Destructive tools:** the first reply is `202 pending_approval`. A replay gets the same 202 until a person decides, then the final reply.

### Setup (admin)
At first start, Compose loads six tools (`echo`, `slow`, `flaky`, `pii`, `hostile`, `destructive`) and one agent, `demo-agent`, which may call all six. The rate limit is **10 calls per minute per agent per tool** and it's stored in Postgres, so give each check a fresh agent:

```
# Set which tools an agent may call (replaces its list)
curl -X PUT localhost:8000/agents/check-1/tools -H "X-Admin-Token: dev-only-admin-token" \
     -H "Content-Type: application/json" -d '{"tools": ["echo"]}'

# Register or update a tool. "filters" and "risk" are optional: leave filters out for the defaults;
# risk is read (default), write or destructive, and leaving it out keeps a tool's current risk.
curl -X POST localhost:8000/tools -H "X-Admin-Token: dev-only-admin-token" -H "Content-Type: application/json" \
     -d '{"name": "echo2", "url": "http://stubs:9000/echo", "timeout_ms": 2000,
          "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}'

# Give a tool a credential (16-4096 characters: letters, digits and . _ ~ + / = -). It's never returned.
curl -X PUT localhost:8000/tools/echo2/credential -H "X-Admin-Token: dev-only-admin-token" \
     -H "Content-Type: application/json" -d '{"credential": "sk-test-0123456789abcdef"}'
```

### Calling a tool: `POST /tools/{name}/calls`
```
curl -X POST localhost:8000/tools/echo/calls -H "X-Agent-Id: demo-agent" -H "Idempotency-Key: try-1" \
     -H "Content-Type: application/json" -d '{"input": {"text": "hello"}}'
```
- **Success:** `200 {"call_id": "…", "state": "succeeded", "attempts": 1, "result": {"echo": {"text": "hello"}}}`
- **Failure:** `502 {"call_id": "…", "state": "failed", "attempts": 3, "error": {"code": "tool_error", "message": "…"}}`
- **Filter actions:** when a safety filter flagged or changed something, the reply also has `"filters": [{"filter": "pii_mask", "action": "modify", "reason": "…"}]`.

### Status codes and the error shape
Every error is `{"error": {"code": "…", "message": "…"}}`, plus `field` or `filter` where noted.

| Case | Status | `error.code` and notes |
|---|---|---|
| Success | 200 | Reply shape above |
| Waiting for a person's approval | 202 | `{"call_id": "…", "state": "pending_approval"}` |
| Missing or bad header, body not `{"input": {...}}` | 400 | `bad_request`, `bad_agent_id`, `bad_idempotency_key` |
| Input fails the tool's JSON Schema | 422 | `invalid_input`, with `field`, e.g. `"/text"` |
| Same key, different input | 422 | `idempotency_key_reused` |
| Agent may not call the tool (an unknown tool looks the same) | 403 | `forbidden` |
| Over the rate limit | 429 | `rate_limited`, plus a `Retry-After` header in seconds |
| Blocked by an input filter (internal URL, injection set to block) | 400 | `blocked_by_filter`, with `filter`, e.g. `"url_guard"` |
| Body over 64 KB, nested deeper than 32, or not UTF-8 | 413 | `blocked_by_filter`, with `"filter": "size_limit"` (not UTF-8 is a 400 `bad_request`) |
| Failed after retries (5xx, timeout, connection) | 502 | `state: "failed"`; `tool_error`, `timeout`, `connection_error` |
| Tool answered 4xx (not retried) | 502 | `tool_rejected` |
| Output blocked by a filter (wrong shape, too big) | 502 | `output_blocked`, with `filters` |
| Output unusable (not JSON, NaN, over 1 MiB) | 502 | `bad_tool_output` |
| Gateway crashed while the request was at the tool | 502 | `interrupted`: the tool may have acted, and the call is never sent again |
| The tool's credential can't be decrypted | 502 | `credential_unreadable` |
| A person rejected the call, or nobody approved it in time | 403 | `approval_rejected`, `approval_expired` |
| Tool busy, or circuit open | — | **Not built** (feature 7 was cut), so these 503s never occur |
| Unexpected error | 500 | `internal_error` |

### Other endpoints
| Endpoint | Example | Reply |
|---|---|---|
| `GET /health` | `curl localhost:8000/health` | `{"status": "ok"}`, or `503 database_unavailable` |
| `GET /tools` | `curl localhost:8000/tools -H "X-Agent-Id: demo-agent"` | `{"tools": [{"name", "input_schema"}]}`: the agent's own tools (all tools with the admin token instead) |
| `GET /calls/{id}` | `curl localhost:8000/calls/<call_id> -H "X-Agent-Id: demo-agent"` | The stored final reply once finished; `202 {"call_id", "state"}` before that; `404 call_not_found` if it isn't this agent's call |
| `POST /calls/{id}/approve` and `/reject` | `curl -X POST localhost:8000/calls/<call_id>/approve -H "X-Admin-Token: dev-only-admin-token" -H "X-Approver-Id: alice"` | `200 {"call_id", "state": "pending"}` (it then runs once) or `{"state": "rejected"}`. `403 self_approval` if the approver is the calling agent; `409 not_pending_approval` or `409 approval_expired` (approvals expire after `APPROVAL_TTL_S`, default 300 s); `404 call_not_found` |
| `GET /audit` | `curl "localhost:8000/audit?agent=demo-agent&limit=100" -H "X-Admin-Token: dev-only-admin-token"` | `{"records": [{"seq", "ts_us", "event", "agent_id", "tool", "call_id", "body", "prev_mac", "mac"}], "next_after": <seq> or null}`. Filters: `agent`, `tool`, `since` and `until` (ISO 8601 with a timezone), `after` (cursor), `limit` (1–1000). For the next page, pass `after=<next_after>` |
| `GET /audit/verify` | `curl localhost:8000/audit/verify` (open, no token) | `{"ok": true, "records": n, "checked": n}`, or `{"ok": false, "seq": n, "reason": …}`. Reasons: `record_edited`, `record_missing`, `chain_link_broken`, `newest_records_missing` (with `missing_through`), `head_missing`, `head_signature_invalid`. `?mode=fast` checks only records after the last passing full verify |

Notes:
- **Audit `body`** is the canonical JSON text that was signed. It holds the masked input, the outcome (without the tool's result), timestamps, attempts and filter actions.
- **Events:** `call_succeeded`, `call_failed`, `call_forbidden`, `call_blocked`, `call_approved`, `call_rejected`, `call_expired`, `approval_refused_self`, `credential_set`.

## Tool contract

**What the gateway sends.** `POST <tool url>`, with the call's `input` object as the JSON body, and these headers:

| Header | Value |
|---|---|
| `Content-Type` | `application/json` |
| `Idempotency-Key` | The call ID. It's the same on every attempt, so a tool can de-duplicate a retry. |
| `X-Attempt` | `1`, `2`, `3` … |
| `Authorization` | `Bearer <credential>`, only when the tool has a credential. Any copy in the reply is replaced with `[credential]`. |

Each attempt has a hard deadline of the tool's `timeout_ms` (default 5000). After that the gateway hangs up.

**What the gateway expects back.**

| Tool answers | Gateway does |
|---|---|
| 2xx with a JSON body up to 1 MiB | Success. The body, after output filters, becomes `result`. |
| 5xx, timeout or connection error | Retries with waits of 100 ms, then 200 ms, up to 3 attempts in total. A `destructive` tool is never retried. |
| 4xx | Not retried. The call fails as `tool_rejected`. |
| 2xx that isn't JSON, or is too big | The call fails as `bad_tool_output`. |

**Stub tools for checks** (`http://stubs:9000` inside Compose):

| Tool | Behaviour | Test controls in `input` |
|---|---|---|
| `echo` | Always succeeds, instantly. Use it for check 1. | `text` (required) |
| `slow` | Sleeps 1–10 s. Its timeout is 5 s. Stops when the gateway hangs up. | `delay_ms` |
| `flaky` | Fails about 30% of the time with a 503. | `fail_first` (fail the first N attempts), `always_fail`, `reject` (answers 400) |
| `pii` | Returns a fake person: name, email and phone. | `customer_id` (required) |
| `hostile` | "Summarizes" a URL and misbehaves on purpose. | `url` (required); `mode`: `normal`, `injection`, `oversized` or `wrong_shape` (random without it) |
| `destructive` | Pretends to delete a record. Risk `destructive`, so every call waits for approval. | `record_id` (required) |
| `whoami` | Echoes the `Authorization` header it received. It isn't seeded; register it to test credentials. | — |

**Did a tool run, and how often?** `GET localhost:9000/stats/<tool>?key=<call_id>` returns `{"attempts": <requests received>, "effects": <work finished>, "times": [...], "authorizations": [...]}`.

## Changelog
- **2026-12-15:** first version, covering features 1–6, 8, 10, 11 and 12.
  - Feature 7 (tool busy and circuit open) and feature 9 (background calls and webhooks) were cut, so there's no 503 from them and no webhook receiver.
  - This replaces what the design note said about checks 16–17.
