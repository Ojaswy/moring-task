# AI log

Fill this in as you go, not at the end. Short entries are fine.

We're not counting how often you used AI. We want to see that you checked its work.

---

## Entry 1

**What I asked for**
audit-verification design

**What it got wrong**
one AI agent proposed that /audit/verify should check only records since the last checkpoint by default. Their check 6 edits an old row, so that design would have missed it and lost points.

**How I caught it**
caught it as a conflict with check 6 while reading docs carefully

**What I changed**
a full check is the default, and the fast incremental check is an opt-in.

---


## Entry 2
The audit log stored raw tool results, including fake personal data, which contradicted the design. The independent Fable review caught it.

## Entry 3
The retries test measured the wrong thing. Python evaluated return await slow, quick, elapsed left to right, so it waited for the slow call before reading the clock. Measuring the gateway directly showed quick calls take 7–26 ms, which exposed it. The fix was one line.

## Decisions I made myself
identical in-flight duplicates wait and return the original response; the throughput test keeps the 10/min limit on, using 2,000 agents at ~6 calls/min each; audit verify covers edits, middle deletions and deleted newest rows, and whole-database rollback is documented as needing a checkpoint outside the DB
