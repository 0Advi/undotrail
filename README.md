# undotrail

**Your AI agent issues a refund. The connection drops. It tries again. The customer gets paid twice.**

undotrail stands between your agent and its [MCP](https://modelcontextprotocol.io) tools. It keeps an accidental
retry from happening twice, writes down everything that was changed, and can undo it.

[![CI](https://github.com/0Advi/undotrail/actions/workflows/ci.yml/badge.svg)](https://github.com/0Advi/undotrail/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

> [!WARNING]
> **Early version. Don't put it in front of real money or anything else that matters yet.** A review of 0.1 found
> everyday situations in which it can still act twice: a server that is slower than the time limit, many network
> errors that it takes for a clear "no", a laptop that sleeps in the middle of a call, and two projects with a server
> of the same name. It can also skip a call that you meant to repeat. All of this is being fixed for 0.2.

See it in ten seconds, with nothing to set up but [uv](https://docs.astral.sh/uv/):

```bash
uvx --from git+https://github.com/0Advi/undotrail undotrail demo
```

```
Without undotrail
  agent: refund 500, try 1 ... connection lost. Did it work? No idea, so I try again.
  agent: refund 500, try 2 ... ok
  bank:  2 refunds, 1000 paid   <- paid twice

With undotrail
  agent: refund 500 ... ok
  trail: no clear answer (Connection closed), but it is there
  bank:  1 refund, 500 paid
```

## What you get

- **Fewer accidental doubles.** An identical call gets the first call's answer. It doesn't run again.
- **Lost answers get checked.** After a timeout or a crash, undotrail looks whether the action went through. If it
  can't tell, it stops and asks you. (In 0.1 it still takes too many errors for a clear "no".)
- **Undo.** One action, or everything that a session did, newest first.
- **Your OK for risky things.** Ask before every deletion, or only for refunds above 1000.
- **A record.** Every change, with its arguments, its answer and its history, in a file on your computer.

It works with any agent that speaks MCP, such as Claude Code, Cursor or VS Code. Your agent's code stays as it is.

## Set it up

**1. Install**

```bash
uv tool install git+https://github.com/0Advi/undotrail
```

**2. Say which servers to protect.** Take them over from an existing `.mcp.json`, or leave `--from` out to start with
a sample:

```bash
undotrail init --from .mcp.json
```

**3. See what is protected**

```bash
undotrail check
```

```
bank
  cancel_refund                    changes things: never twice, a lost answer needs you
  list_refunds                     reads
  refund                           changes things: never twice, checks lost answers, can be undone
```

**4. Connect your agent to undotrail instead of the servers.** For Claude Code:

```bash
claude mcp add undotrail -- undotrail -c "$PWD/undotrail.yaml" run
```

For others, add this to their MCP settings, and remove the servers that undotrail now stands in front of:

```json
{ "mcpServers": { "undotrail": { "command": "undotrail", "args": ["-c", "/full/path/undotrail.yaml", "run"] } } }
```

## Rules

Without any rule, a tool that changes something is written down and doesn't run twice by accident. If an answer gets
lost, you are asked. A rule in `undotrail.yaml` adds the rest, and each part is optional:

```yaml
servers:
  bank: { command: my-bank-server, env: { API_KEY: "${BANK_KEY}" } }

tools:
  bank.refund:
    send: { note: "{{marker}}" }              # put a unique mark into a text field ...
    verify:                                    # ... and look for it if the answer gets lost
      tool: list_refunds
      args: { charge: "{{args.charge}}" }
      find: refunds                            # where the list is in the answer
      match: { note: { contains: "{{marker}}" } }
    undo: { tool: cancel_refund, args: { id: "{{result.id}}" } }
    approve: { amount: { gt: 1000 } }          # or: approve: true

  bank.cancel_refund:
    verify: { tool: get_refund, args: { id: "{{args.id}}" }, missing_error: no refund, gone: true }

  bank.search_*: { kind: read }
```

If the API takes an idempotency key, one line is enough: `send: { idempotency_key: "{{key}}" }`.

[All settings](docs/RULES.md)

## Day to day

| | |
|---|---|
| `undotrail ui` | The dashboard: approve, look into, undo |
| `undotrail log` | The latest actions |
| `undotrail show ID` | One action and its history |
| `undotrail approve ID`, `deny ID` | Decide about an action that waits for you |
| `undotrail resolve ID happened` (or `nothing`) | Settle an unclear action after you have checked |
| `undotrail undo ID`, `undo --run RUN` | Reverse one action, or a whole session |

Your agent gets two tools as well: `undotrail_history` and `undotrail_undo`. It has no tool to approve its own actions,
but an agent that can run commands as you could.

## Does it work?

An agent pays refunds while we kill the gateway or the payment service (`SIGKILL`) at random moments, and it tries
again until it gets an answer. Then we count the money. Measured on 27 December 2026 on a laptop:

| | Kills | Refunds | Paid twice | Lost |
|---|---|---|---|---|
| Without undotrail (only the payment service is killed) | 60 | 49 | **20** | 0 |
| With undotrail | 104 | 92 | **0** | **0** |

Run it yourself with `uv run python bench/kill.py --kills 100`, and add `--without` to compare. A shorter run guards
every change, together with a test that [dies at every single step](tests/test_every_crash.py), combined with every way
in which the server can fail. The payment service is a pretend one that we wrote; real servers are
[next](docs/PLAN.md).

## What it can't do

- **Promise "exactly once" against any server.** If the server takes an idempotency key, a retry is always safe. If
  undotrail can only look, a request that is still on its way can land just after it looked. It looks twice, a few
  seconds apart. With a server that is slower than the time limit, that isn't enough: 0.1 then sends twice.
- **Undo what can't be undone.** An email that was read stays read.
- **Protect what goes around it.** An agent with a shell and your keys doesn't need these tools.
- **Pass on resources and prompts** of the servers. For now it passes on tools only.

[How it works, and why](docs/DESIGN.md) · [Plan](docs/PLAN.md) · [Contributing](CONTRIBUTING.md) ·
[Security](SECURITY.md)
