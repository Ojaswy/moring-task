# Agent Tool Gateway

A small service that sits between AI agents and the tools they call. Every tool call passes through it. The gateway:

- checks that the agent may use the tool;
- holds each agent to 10 calls a minute per tool;
- never runs a repeated call twice;
- retries a failing tool;
- survives a crash without running a call twice;
- filters what goes in and out: internal URLs, injection patterns, oversized bodies, personal data, and instructions planted in tool output;
- writes every call to an audit log that reveals any later edit or deletion.

Built for a timed interview brief (in `brief/`). **Status:** features 1–6 and 8 are built and tested (62 points). Features 7 and 9–13 are designed in [docs/DESIGN.md](docs/DESIGN.md).

## How to run

```
docker compose up --build
```

This starts Postgres, the stub tools (port 9000) and the gateway (port 8000), with a demo agent and five tools already loaded. Try a call:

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
$env:AUDIT_KEY = "dev-only-audit-key"; $env:ADMIN_TOKEN = "dev-only-admin-token"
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
| `submission/gateway/schema.sql` | The five database tables. |
| `submission/gateway/config.py`, `db.py` | Settings read from environment variables, and the database connection. |
| `submission/stubs/app.py` | Fake tools (echo, slow, flaky, personal data, hostile) that count every request and every finished effect. |
| `submission/seed.json` | The tools (each schema's `description` says what the tool does) and the demo agent's permissions, loaded at first start. |
| `submission/demo_agent.py` | The demo: a free OpenRouter model that calls tools only through the gateway. |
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
| `POST /tools/{name}/calls` | Call a tool. Needs `X-Agent-Id` and `Idempotency-Key` headers. Body: `{"input": {...}}`. |
| `GET /audit/verify` | `ok`, or the first edited or missing record. |

## Decisions and trade-offs: the seven questions

| Question | Answer |
|---|---|
| Why this architecture? | One FastAPI service, split by job: registry, calls and audit. Postgres holds all state, so the gateway is still correct after a restart and when several copies run at once. |
| Why this data structure? | Each call is one row, which serves as the rate-limit log, the idempotency record and the retry queue at the same time. Each audit record signs the one before it, and records are numbered with no gaps, so an edit or a deletion shows. |
| Why these libraries? | FastAPI (the suggested stack), asyncpg (plain, fast SQL with no ORM to explain), httpx (async HTTP) and jsonschema (the standard validator). No Redis, ORM or queue: Postgres does those jobs. |
| What happens when something fails? | A failing tool gets up to 3 tries with doubling waits; a 4xx is not retried. After a gateway crash, calls that were never sent run as normal. Calls that may have reached the tool are marked `interrupted` and never sent again. |
| How did you test it? | 94 tests against a real Postgres, with a fresh database each run. They kill real gateway processes, run two gateways against one database, use stub tools that count attempts and effects, try 31 ways of disguising an internal address, and check that hostile strings scan in milliseconds. |
| What are the limitations? | There's no real authentication: the agent is whatever its header says. Verify reads the whole log. If someone restores an entire old copy of the database, nothing inside the database can tell. Pattern filters can be dodged (DNS rebinding, encodings, paraphrased injections); `filters.py` notes what each one misses. |
| How would you scale it? | Run more gateway processes. The first bottleneck will be the single lock on the audit chain; writing audit records in batches is the next step. |

**Where it shines:** correctness under concurrency and crashes, and resistance to hostile input and output, are proven with real processes and a real database.

**Where it falls short:** features 7 and 9–13 aren't built yet, and it hasn't been load-tested.

## What I cut, and why
Nothing yet. Feature 7 comes next, then the rest in the order set out in [docs/DESIGN.md](docs/DESIGN.md) §9.

## Performance numbers
Not measured yet (feature 13).

## What I'd do before production
- Real identities for agents and admins instead of headers (signed tokens or mTLS).
- Copy the audit log's signed head to storage outside the database, so restoring an old database copy is caught.
- Pin dependency hashes and run the tests in CI.
