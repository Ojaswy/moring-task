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
