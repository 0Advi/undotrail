# Plan

**Goal:** a tool that people who run agents against real systems install in five minutes and keep, because it
stops double actions and lets them undo. **Not a goal:** a general agent platform, a security product, or a
workflow engine.

## Who it is for

1. **First:** developers using coding agents (Claude Code, Cursor, VS Code) with MCP servers that write: issues,
   tickets, databases, messages.
2. **Then:** small teams that run support or operations agents that touch money or customer records.

They come for "what did my agent do, and can I undo it?". Protection from double actions is why they can trust it.

## Milestones

### M1: usable release (0.1)
- [x] Journal, state machine, leases, crash recovery
- [x] Rules: `send`, `verify`, `undo`, `approve`, `identity`
- [x] MCP gateway over stdio, in front of stdio and HTTP servers
- [x] Commands: `init`, `check`, `run`, `log`, `show`, `approve`, `deny`, `resolve`, `undo`, `ui`, `demo`
- [x] Dashboard on this computer
- [x] Kill test with a baseline to compare with
- [x] CI, code scanning, dependency updates, releases

**Done when:** a new user gets the demo running from the README alone, and the kill test shows no double and no
lost action.

### M2: real servers (0.2)
- [ ] Rules for the official GitHub server, tested against a throwaway repository
- [ ] Rules for Stripe in test mode, using its idempotency keys
- [ ] Run a public benchmark (IdempotencyBench) through the gateway and publish the result, good or bad
- [ ] Publish to PyPI, so that `uvx undotrail` works
- [ ] Pass resources and prompts through, not only tools

**Done when:** both rule files pass a live test, and the README links to raw benchmark output.

### M3: first ten users (0.3)
- [ ] Two-minute video: an agent double-refunds, then the same with undotrail
- [ ] Write-up of the kill test and what it found
- [ ] Listing in MCP directories; posts where MCP users are
- [ ] Watch five people install it, and fix what stops them
- [ ] Rules contributed by users, each with a test

**Done when:** ten people outside the project have run it on their own servers, and three still do after two weeks.

### M4: teams (0.4)
- [ ] HTTP mode with sign-in, so that several agents share one gateway
- [ ] Postgres journal, held to the same tests as SQLite
- [ ] Approval from Slack
- [ ] OpenTelemetry export

**Only if** users from M3 ask for it.

## How we measure it

| Question | Measure | Target |
|---|---|---|
| Does it prevent double actions? | Kill test: double and lost actions over 1,000 kills | 0 and 0 |
| Is it honest when it can't tell? | Share of kills that end as `unknown`, reported as such | Published |
| Is it fast enough? | Added time per call, median and 95th percentile | Under 15 ms median |
| Do people keep it? | Users who still run it after two weeks (by asking; no tracking) | 3 of 10 |

## Risks

| Risk | What we do |
|---|---|
| Similar small projects exist | Win on proof (kill test, public benchmark), on undo, and on the first five minutes |
| Writing rules is work | Ship tested rules for popular servers; `check` shows what is unprotected |
| MCP changes | Stay on the official SDK; dependency updates run the whole test suite |
| A bug here causes the harm it should prevent | Unclear means stop; kill test in CI on every change |
