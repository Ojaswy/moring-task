# Agent Tool Gateway

A small service that sits between AI agents and the tools they call. Every tool call passes through it. The gateway:

- checks that the agent may use the tool;
- holds each agent to 10 calls a minute per tool;
- never runs a repeated call twice;
- retries a failing tool;
- survives a crash without running a call twice;
- filters what goes in and out: internal URLs, injection patterns, oversized bodies, personal data, and instructions planted in tool output;
- holds calls to destructive tools until a person approves them;
- attaches each tool's encrypted credential without ever showing it;
- writes every call to an audit log that reveals any later edit or deletion.

Built for a timed interview brief (in `brief/`). **Status:** features 1–6, 8, 10, 11 and 12 are built and proven by tests (77 points). Feature 13 is measured but not yet proven over 5 minutes. Features 7 and 9 were cut.

## How to run

```
docker compose up --build
```

This starts Postgres, the stub tools (port 9000) and the gateway (port 8000, 4 processes), with a demo agent and six tools already loaded. Try a call:

```
curl -X POST http://localhost:8000/tools/echo/calls -H "Content-Type: application/json" -H "X-Agent-Id: demo-agent" -H "Idempotency-Key: try-1" -d "{\"input\": {\"text\": \"hello\"}}"
```

You get back `{"call_id": "...", "state": "succeeded", "attempts": 1, "result": {...}}`. Send the same command again and you get the identical answer, without the tool being called a second time. (In Windows PowerShell, type `curl.exe`, not `curl`.)

**Without Docker** (local Postgres, two terminals, from the `submission` folder):

```
..\.venv\Scripts\python -m uvicorn stubs.app:app --port 9000
```

```
$env:DATABASE_URL = "postgresql://postgres:<password>@localhost:5432/postgres"
$env:AUDIT_KEY = "dev-only-audit-key"; $env:ADMIN_TOKEN = "dev-only-admin-token"; $env:CREDENTIAL_KEY = "dev-only-credential-key"
$env:SEED_FILE = "seed.json"; $env:STUBS_URL = "http://127.0.0.1:9000"
..\.venv\Scripts\python -m uvicorn gateway.main:app --port 8000
```

## Demo agent

A free AI model (through OpenRouter) that can act only through the gateway. Put your key in `.env` as `OPENROUTER_API_KEY=...`. With the gateway running, start it from the `submission` folder:

```
..\.venv\Scripts\python demo_agent.py "Find the email of customer C-42, and echo 'hello gateway'."
```

It prints each tool call as it goes through the gateway, then the model's answer and how many model requests that took (usually 2).

The free tier allows about 50 requests a day, and providers also rate-limit free models on their own, so the agent:
- fetches its tool list from the gateway once per run;
- sends one request per turn, with a fallback model listed in that same request;
- lets the model make several tool calls per turn;
- stops after 6 turns.

Prompt caching wouldn't help here: free models are limited by request count, not by tokens.

## How to test

**With Docker:** `docker compose run --rm tests`

**Without Docker** (any Postgres where you can create databases):

1. Put the database address in `.env`, which git ignores:
   `DATABASE_URL=postgresql://postgres:<password>@localhost:5432/postgres`
   If the password contains `@`, write it as `%40`.
2. Then run:

```
python -m venv .venv
.venv\Scripts\pip install -r submission\requirements.txt
cd submission
..\.venv\Scripts\python -m pytest
```

It takes about two minutes. Each run creates its own fresh database and deletes it at the end. The tests start their own gateway and stub-tool processes, and kill them to simulate crashes.

The stub tools count two things for every call: attempts (requests received) and effects (work actually finished). That way "the tool ran once" is measured, not assumed.

| Feature | Test file | Brief checks |
|---|---|---|
| 1 Tool registry, health, logs | `test_registry.py` | 8 |
| 2 Permissions, rate limit | `test_policy.py` | 1 (across two gateways), 9 |
| 3 Idempotency | `test_idempotency.py` | 2 |
| 4 Retries, timeouts | `test_retries.py` | 3, 4 |
| 5 Crash safety | `test_crash.py` | 5 (real process kills) |
| 6 Audit log | `test_audit.py` | 6, 7, 20 |
| 8 Safety filters | `test_filters.py` | 12, 13, 14, 15 |
| 10 Human approval | `test_approval.py` | 18 |
| 11 Credentials | `test_credentials.py` | 19 |
| 12 Audit at scale | `test_audit_scale.py` | 21 (and 20 in `test_audit.py`) |
| 13 Performance | `loadtest.py` (not pytest) | 22 |

[docs/DESIGN.md](docs/DESIGN.md) ("What I've proven") maps each feature to its points.

## Where things are

| Path | What's in it |
|---|---|
| `docker-compose.yml` | Starts everything. The `tests` service runs the test suite. |
| `submission/gateway/main.py` | The web endpoints, and the order in which every call is checked. |
| `submission/gateway/registry.py` | Tools, which agent may use which tool, and checking input against a tool's schema. |
| `submission/gateway/calls.py` | Rate limit, repeated calls, retries, and recovery after a crash. |
| `submission/gateway/audit.py` | The tamper-evident audit log and `/audit/verify`. |
| `submission/gateway/filters.py` | The safety filters: URL guard, injection check, personal-data masking, untrusted output, size limit. |
| `submission/gateway/credentials.py` | Encrypting tool credentials, and scrubbing them from anything a tool sends back. |
| `submission/gateway/schema.sql` | The five database tables. |
| `submission/gateway/config.py`, `db.py` | Settings read from environment variables, and the database connection. |
| `submission/stubs/app.py` | Fake tools (echo, slow, flaky, personal data, hostile) that count every request and every finished effect. |
| `submission/seed.json` | The tools (each schema's `description` says what the tool does) and the demo agent's permissions, loaded at first start. |
| `submission/demo_agent.py` | The demo: a free OpenRouter model that calls tools only through the gateway. |
| `submission/loadtest.py` | The performance test: 200 calls a second for 5 minutes, with the gateway's added time and memory. |
| `submission/tests/` | One test file per feature. |
| `docs/` | `DESIGN.md` (the design note), `API.md`, `AI-LOG.md`. |
| `DECISIONS.md` | The big decisions, in plain words. |
| `CLAUDE.md` | How we work with AI on this repo. |
| `.env` | Your local secrets: the OpenRouter key and the test database address. Git ignores it. |

**To change something:**
- The rate limit: `RATE_LIMIT_PER_MIN` in `docker-compose.yml`.
- How retries wait: `run()` in `calls.py`.
- Add a tool: `seed.json`, or `POST /tools` with the admin token.
- Which filters a tool runs: its `filters` entry, for example `{"input": [{"name": "injection_check", "block": true}], "output": [{"name": "pii_mask"}]}`. Leave it out to get the defaults.
- Add a filter: write one `async def my_filter(value, config) -> Verdict` in `filters.py`, add it to `FILTERS`, and name it in a tool's `filters`.

## Endpoints

| Endpoint | What it does |
|---|---|
| `GET /health` | Is the gateway up, and can it reach the database? |
| `GET /tools` | The tools an agent may call, with their input schemas. Send `X-Agent-Id`; an admin token lists every tool. |
| `POST /tools` | Register or update a tool, optionally with its `filters`. Needs `X-Admin-Token`. |
| `PUT /agents/{id}/tools` | Set which tools an agent may call. Needs `X-Admin-Token`. |
| `POST /tools/{name}/calls` | Call a tool. Needs `X-Agent-Id` and `Idempotency-Key` headers. Body: `{"input": {...}}`. A destructive tool answers 202 and waits for approval. |
| `GET /calls/{id}` | A call's result, for the agent that made it. |
| `POST /calls/{id}/approve`, `/reject` | A person decides on a destructive call. Needs `X-Admin-Token` and `X-Approver-Id`. |
| `PUT /tools/{name}/credential` | Set a tool's secret. It is never returned. Needs `X-Admin-Token`. |
| `GET /audit` | Page through the audit log (`agent`, `tool`, `since`, `until`, `after`, `limit`). Needs `X-Admin-Token`. |
| `GET /audit/verify` | `ok`, or the first edited or missing record. `?mode=fast` checks only records since the last full check. |

## Decisions and trade-offs: the seven questions

| Question | Answer |
|---|---|
| Why this architecture? | One FastAPI service, split by job: registry, calls and audit. Postgres holds all state, so the gateway is still correct after a restart and when several copies run at once. |
| Why this data structure? | Each call is one row, which serves as the rate-limit log, the idempotency record and the retry queue at the same time. Each audit record signs the one before it, and records are numbered with no gaps, so an edit or a deletion shows. |
| Why these libraries? | FastAPI (the suggested stack), asyncpg (plain, fast SQL with no ORM to explain), httpx (async HTTP) and jsonschema (the standard validator). No Redis, ORM or queue: Postgres does those jobs. |
| What happens when something fails? | A failing tool gets up to 3 tries with doubling waits; a 4xx is not retried. After a gateway crash, calls that were never sent run as normal. Calls that may have reached the tool are marked `interrupted` and never sent again. |
| How did you test it? | 136 tests against a real Postgres, with a fresh database each run. They kill real gateway processes, run two gateways against one database, use stub tools that count attempts and effects, try 31 ways of disguising an internal address, and check that hostile strings scan in milliseconds. |
| What are the limitations? | There's no real authentication: the agent is whatever its header says. Verify reads the whole log. If someone restores an entire old copy of the database, nothing inside the database can tell. Pattern filters can be dodged (DNS rebinding, encodings, paraphrased injections); `filters.py` notes what each one misses. |
| How would you scale it? | It already runs as 4 processes sharing Postgres. The next limits are the single lock on the audit chain (about 1.2 ms per call, so roughly 850 calls/s) and then Postgres itself; writing audit records in batches is the next step. |

**Where it shines:** correctness under concurrency and crashes, and resistance to hostile input and output, are proven with real processes and a real database.

**Where it falls short:** there's no concurrency cap or circuit breaker (feature 7), no background calls or webhooks (feature 9), and the performance target isn't proven over 5 minutes yet.

## What I cut, and why
- **Feature 9 (background calls and webhooks):** it has the most moving parts, and the most risk for its 8 points.
- **Feature 7 (concurrency cap and circuit breaker):** it's worth 10 points but is the largest change of the remaining features; four faster features came first. Its design is in [docs/DESIGN.md](docs/DESIGN.md) §5.

## Performance numbers
Run with `python loadtest.py --rate 200 --duration 300 --workers 4 --clients 4` from `submission/`. Measured on one Windows laptop (20 cores, local Postgres), in 20–30 second runs; the 5-minute run is still to do.

- **One gateway process:** tops out at about 160 calls/s, CPU-bound, and the added time then climbs past a second.
- **Four processes:** a steady 200 calls/s with zero errors.
  - After a warm-up of about 4 seconds, the time the gateway adds is p50 8–23 ms, and never over 66 ms, in each second.
  - The warm-up came from opening database connections under load. They now open at startup.
  - Memory: about 320 MB for 4 processes, flat over the run.
- **The load generator itself** saturates one Python process at about 200 calls/s, so it now sends from 4 processes. Otherwise its own queue looks like gateway latency.
- **First bottleneck:** CPU per call in a single process. After that, the audit chain's lock: about 1.2 ms per commit, roughly 850 calls/s.

## What I'd do before production
- Real identities for agents and admins instead of headers (signed tokens or mTLS).
- Copy the audit log's signed head to storage outside the database, so restoring an old database copy is caught.
- Pin dependency hashes and run the tests in CI.
