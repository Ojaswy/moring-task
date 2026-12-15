# CLAUDE.md

How we work on this project. Read before every task. Short on purpose.

## Two rules above all
1. **Ask everything, assume nothing.** If the user hasn't said it, it isn't a requirement: ask. Any assumption we can't avoid goes in DECISIONS.md and gets shown to the user.
2. **Less is more.** Build the smallest design that is correct and maintainable. Keep files, lines, dependencies and commits to a minimum. No AI slop.

## Roles
- **Opus 5.5 executes.** This main session runs on Opus. It builds the approved design one component at a time, writes the tests and explains the code. If the plan turns out wrong, it stops and says so instead of redesigning.
- **Fable plans and reviews.** Opus spawns Fable as agents (`Agent` tool, `model: "fable"`) for research, analysis, planning and review. Nobody switches models.
  - Each agent gets a brief it can work from alone: the goal, the user's requirements word for word, the relevant files, and what's already been ruled out.
  - Reviewers get the requirements and the code, not Opus's opinion of the code, so the review stays independent.
  - Agents can't reach the user. They send back their questions, and Opus passes them on unchanged. Agents never guess an answer.
- **The user decides.** Nothing moves past a STOP without the user's go-ahead.

## Workflow (one phase at a time)
1. **Clarify** (Fable): list open questions. **STOP.**
2. **Survey** (Fable): cover existing architecture and entry points, important dependencies, existing interfaces and data models, what's missing compared with the requirements, and technical risks.
3. **Design** (Fable): compare at least two approaches, give the trade-offs and recommend one. Cover only what applies: components and their responsibilities, input/output schemas, API contracts, data structures, error handling, edge cases, security, and a concrete, exhaustive test plan. No code. **STOP.**
4. **Implement** (Opus): build one component at a time. After each one, explain what it does and how, and list the tests that should pass.
5. **Review against requirements** (Fable): look for missing requirements, boundary conditions, wrong assumptions, failure scenarios and security weaknesses.
6. **Tests** (Opus): write exhaustive unit and edge-case tests for everything step 5 found. Don't change production code.
7. **Senior review** (Fable, `/ponytail:ponytail`, reviewing as if someone else wrote the code): check bugs and wrong assumptions, security and authorization, race conditions, poor abstractions, missing tests and unnecessary complexity. Rank findings by severity. Make targeted fixes only, never a rewrite.
8. **Maintainer handoff** (Opus): for every function, give its responsibility, inputs and outputs, side effects, failure modes, and why the abstraction exists. Then list what could be simpler without losing correctness.

After every change, update README.md and DECISIONS.md.

## Code rules
- Python 3.13 first. Run it with `python`, not `py`, because `py` starts 3.14 on this machine. Use JS, HTML or CSS only where they're the right tool, for example a UI.
- Make interfaces explicit and put type hints everywhere.
- Use the standard library first. Justify every new dependency in DECISIONS.md.
- Validate input at the boundaries. Fail loudly with a clear message and never fall back silently.
- Keep functions small and testable, with side effects at the edges.
- Touch only the files the task needs. No drive-by edits.
- Follow `/ponytail:ponytail` when adding, changing or fixing code: do the simplest thing that works, and first ask whether it needs to exist at all.
- A person should be able to review the code in one sitting. Let names carry the meaning, and use comments only to explain *why*.

## Git
- Remote: `origin` is `git@github.com:Ojaswy/moring-task.git` (SSH, the protocol `gh` is set up to use). Local `main` tracks `origin/main`.
- **Never push until the user says so.**
- Keep commits few and meaningful, so each one is something a person can review.

## UI (only if needed)
Follow Dieter Rams: less, but better. Give each screen one clear action, use plain words and avoid clutter. Someone who has never seen the project, or any code, should be able to use it without instructions.

## Docs (just two, besides this file)
**DECISIONS.md** has one short entry per decision, in plain words:
`## D<n>: <title>` then **Decision**, **Why**, **Alternatives**, **Revisit if**.
Add new entries at the end. Mark old ones as superseded instead of deleting them.

**README.md** is short and written for coders and non-coders alike:
- What it is (one paragraph), how to run it and how to test it, with copy-paste commands and an example.
- **Where things are:** every file and folder with what's in it, in plain words ("to change X, look in Y").
- Where it shines and where it falls short.
- **Seven questions**, each answered in 1–3 lines:

| Question | Covers |
|---|---|
| Why this architecture? | Component responsibilities and boundaries |
| Why this data structure? | Complexity and correctness |
| Why this library? | Benefits versus alternatives |
| What happens when something fails? | Error handling and recovery |
| How did you test it? | Test coverage and edge cases |
| What are the limitations? | Known weaknesses and trade-offs |
| How would you scale it? | Bottlenecks and how the architecture would evolve |

## Talking to the user
Give the answer first, then the reasoning. Say what's known and what's guessed. Report failures honestly and show the output. Skip the filler.
