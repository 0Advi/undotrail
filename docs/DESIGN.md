# Design

## The problem

An agent calls a tool that changes something: it issues a refund, opens a ticket, sends a message. The
connection drops before the answer arrives. The agent can't tell "it never happened" from "it happened and I
didn't hear back". Calling again risks doing it twice. Not calling again risks not doing it at all.

undotrail sits between the agent and its MCP servers and answers that question for it.

```
agent ──MCP──▶ undotrail ──MCP──▶ GitHub, payments, database, ...
                  │
                  └── journal (SQLite): what was tried, what happened, how to undo it
```

## What it promises

For a **write** that goes through undotrail:

1. **Nothing is sent before it is on disk.** The intent is committed to the journal first, so a crash at any
   moment leaves a record of what might have happened.
2. **The same action isn't sent twice by accident.** An identical call gets the first call's saved answer.
3. **An unclear outcome is never guessed.** After a timeout, crash or server error, undotrail looks (with a read
   you configure) whether the action took effect. If it can't tell, it stops and asks a person.
4. **An undo is an action too**, with the same journal, checks and crash safety.

## What it does not promise

- **Exactly once against any server.** That needs the server's help. With an idempotency key passed through
  `send`, a retry is safe at any time. With only `verify`, one gap remains: a request that is *still on its way*
  when we look can land after we looked. `settle` seconds between two looks narrow that gap; they don't close it.
- **Undoing what can't be undone.** An email that was read stays read.
- **Protection for calls that go around it.** An agent with a shell and your credentials can skip the gateway.
- **A security boundary against the user's own account.** The journal is a file (mode 0600) that you own.

## Life of an action

```
             ┌────────── denied
             │
 waiting ────┼──▶ approved ──┐
                             ▼
 (new) ───────────────▶ sending ──▶ done ──▶ undone
                          │  ▲
                          │  └── looked: it isn't there (retry, same key)
                          ├──▶ failed      it certainly had no effect; calling again is fine
                          └──▶ unknown     looked and couldn't tell; blocked until a person resolves it
```

Each change is one SQLite transaction of the form "from state X, owned by me, to state Y". If another process
got there first, the change doesn't apply.

### Which failures are unclear?

| What came back | Meaning |
|---|---|
| Not connected, so nothing was sent | `failed` |
| JSON-RPC invalid request, unknown method, invalid params, parse error | `failed`: rejected before running |
| Timeout, connection closed, internal error, any other protocol error | unclear: look |
| Tool error that reads like a transport problem (timeout, 5xx, connection reset) | unclear: look |
| Any other tool error, and there is a `verify` rule | look once; if it isn't there, `failed` |
| Any other tool error, no `verify` rule | `failed` |

### Which calls are "the same"?

Same server, tool and arguments, within `window` (24 hours by default). `identity` limits it to some arguments,
for models that reword a free-text field when they retry. To repeat something on purpose, the agent passes
`_again` with a reason, which undotrail adds to the tool's schema and removes before sending. A `failed` or
`undone` action doesn't block anything.

### The marker

Many APIs have no idempotency key, but nearly all have a free-text field. `send` can write a short unique marker
(`ut-3f9a…`) into it, and `verify` then searches for exactly that marker. This tells *our* refund of 500 from
another, older refund of 500, which comparing arguments can't.

## Several processes, and crashes

Each gateway process has an owner id and renews a lease every few seconds. An action stuck in `sending` whose
owner's lease ran out was cut off. Any other process may then take it over, look at what happened, and record
`done`, `failed` or `unknown`. Recovery never sends anything again: by then the agent may have moved on.

If a slow process wakes up after losing its lease, its write no longer matches the owner in the journal and is
dropped.

## Undo

`undo` in a rule names the tool that reverses this one, with arguments filled in from the original arguments and
result. Undoing a run goes backwards, newest first. It stops at the first step that fails or is unclear, since
earlier steps may depend on later ones. Steps without an undo rule are listed, never hidden.

## Decisions

| Decision | Why | Alternative |
|---|---|---|
| MCP proxy, not a library | Works with any agent, with no code change | A Python decorator only helps Python agents |
| SQLite first | Nothing to install or run | Postgres comes when several machines need one journal |
| Looking is written by the user in a rule | Only the user knows what proves that a refund exists | Guessing by model is wrong some of the time, silently |
| Approval only from the terminal or dashboard | An agent mustn't approve itself | A tool for approving |
| Unclear means stop | A missed refund is found by asking; a double refund is found by the customer | Retry and hope |
