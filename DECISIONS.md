# Decisions

The big choices, in plain words. The gateway's full design, with the reasoning behind each mechanism, is in [docs/DESIGN.md](docs/DESIGN.md). The brief requires that file, so the details live there, not here.

## D1: Python 3.13
**Decision:** Python 3.13, run with `python` (on this machine, `py` starts 3.14).
**Why:** It's installed, and the brief asks for 3.11 or later.
**Alternatives:** 3.14.
**Revisit if:** a library we need doesn't support 3.13.

## D2: Postgres is the only place state lives
**Decision:** Rate limits, concurrency slots, circuit breakers, idempotency and the audit log all live in Postgres. No Redis and no in-memory counters.
**Why:** The state survives a restart, stays correct with more than one gateway process, and one transaction can make several checks all-or-nothing.
**Alternatives:** Redis (two stores can disagree after a crash), or memory (wrong after a restart).
**Revisit if:** the performance test shows Postgres is the bottleneck.

## D3: A call reaches the tool at most once
**Decision:** If the gateway crashes after a call may have reached the tool, the call is marked `failed: interrupted` and never sent again. A call that was never sent resumes normally.
**Why:** The interviewers confirmed check 5 counts HTTP attempts as well as effects. A tool that ran once with an unknown outcome is safer than one that ran twice.
**Alternatives:** Re-send with an idempotency key so the tool can de-duplicate. That keeps one effect, but the tool sees two attempts.
**Revisit if:** tools guarantee de-duplication and attempts stop being counted.

## D4: Every call is a database row with a state
**Decision:** One function runs every call, whether it's an ordinary request, a background call, an approved call or a recovery after a crash.
**Why:** One code path to test and explain, and crash recovery comes from the same rows.
**Alternatives:** Separate paths for normal calls and background jobs, or a message queue.
**Revisit if:** queue throughput needs to be separate from request latency.

## D5: Tests start and kill their own gateways
**Decision:** The test suite starts its own gateway and stub-tool processes, and hard-kills gateways to simulate a crash. All it needs is a Postgres address.
**Why:** Crash safety is proven with a real kill, not a mock. The same tests run with or without Docker.
**Alternatives:** Test only against the Compose gateway (a test can't kill it), or mock the database (that wouldn't prove the locking).
**Revisit if:** the suite gets too slow to run often.

## D6: Dev-only secrets in Compose, real ones in `.env`
**Decision:** `docker-compose.yml` has clearly marked dev-only secrets, so one command works on any machine. A git-ignored `.env` overrides them and holds the OpenRouter key and the local test database address. The tests read that address from `.env` when it isn't set in the environment.
**Why:** The brief requires one command to start everything, and a key committed to git stays in its history for good.
**Revisit if:** this runs anywhere real.

## D7: The demo agent uses free OpenRouter models, with a fallback
**Decision:** The primary model is `nvidia/nemotron-3-ultra-550b-a55b:free`, with `meta/muse-ember-1.1:free` listed as a fallback in the same request. Both can be changed with `OPENROUTER_MODELS`. Each tool's description lives in its JSON Schema's own `description` keyword, so the registry needed no new column.
**Why:** In a one-task test of four free models, two were rate-limited by their providers and these two made the exact right tool call. The free tier counts requests (about 50 a day), so the agent saves requests rather than tokens. Prompt caching wouldn't help.
**Alternatives:** Paid Claude models (more reliable, but cost money), or a fixed curl script (deterministic, but it isn't an agent).
**Revisit if:** the free models change or keep returning 429 during rehearsal.

## D8: Safety filters are data, with secure defaults; the size limit is always on
**Decision:** Each filter is one function in `filters.py`. Each tool lists its filters in a `filters` config, and tools without one get the defaults (URL guard and injection check in; output check and masking out). The size limit isn't configurable per tool, and always runs first.
**Why:** Changing a tool's filters is a data change, and adding a filter is one function. A new tool is protected until someone deliberately turns protection off. The size limit protects the gateway itself, so no tool should be able to switch it off.
**Alternatives:** Filters as middleware (harder to configure per tool), or every filter opt-in (an unconfigured tool would be unprotected).
**Revisit if:** a tool legitimately needs bodies larger than `MAX_BODY_BYTES`.

## D9: Four gateway processes, and features 7 and 9 cut
**Decision:** The gateway runs as 4 uvicorn processes. Features 10, 11, 12 and 13 were built in parallel, each in its own git worktree, then merged and reviewed independently. Features 7 and 9 were cut.
**Why:** One Python process tops out near 160 calls/s. Because all state is in Postgres, more processes stay correct, and the tests already run two gateways on one database. Under time pressure, four smaller features were worth more than feature 7 (the largest) and feature 9 (the riskiest).
**Alternatives:** Optimize one process further, or build feature 7 instead of 10 and 12.
**Revisit if:** there's time for feature 7. Its design is in DESIGN.md §5.
