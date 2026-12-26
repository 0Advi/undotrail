# Settings

`undotrail.yaml` is looked for in the current folder, in `$UNDOTRAIL_CONFIG`, or where `-c` points.
`${NAME}` takes a value from the environment; undotrail doesn't start if it isn't set.

## Top level

| Setting | Default | Meaning |
|---|---|---|
| `servers` | | Name → `command`, `args`, `env`, `cwd`, or `url`, `headers` |
| `tools` | none | `server.tool` → rule. Patterns such as `github.get_*` work; an exact name wins, then the first pattern that fits |
| `journal` | `~/.undotrail/journal.db` | Where the record is kept. A relative path starts at the config file |
| `window` | `86400` | Seconds for which an identical call counts as a repeat |
| `timeout` | `60` | Seconds to wait for a tool |
| `settle` | `2` | Seconds between the two looks that must both find nothing before a call is sent again |
| `retries` | `2` | How often to send again what certainly had no effect |
| `approval_wait` | `0` | Seconds that a call waits for your approval before the agent is told to come back later |
| `lease` | `10` | Seconds after which a gateway that went silent counts as gone |

## Rule

| Setting | Meaning |
|---|---|
| `kind: read` or `write` | Overrules what the server says about its tool. Without either, a tool counts as a write |
| `send` | Arguments to add or replace before sending |
| `verify` | A read that shows whether the action took effect, see below |
| `undo` | `tool` and `args` of the call that reverses this one |
| `approve` | `true`, or conditions on arguments: ask if **any** of them is met or can't be judged |
| `identity` | The arguments that make two calls the same, for example `[charge, amount]`. Default: all |
| `ignore` | Arguments that don't tell two calls apart, for example a request id that the model makes up anew each time. What `send` fills in is ignored anyway, and hidden from the agent |
| `idempotent: true` | Repeating this does no harm, so it may simply be sent again |
| `redact` | Arguments that aren't written to the journal. Rules can't use them after a crash |
| `window`, `timeout` | As above, for this tool |

### Placeholders

| | |
|---|---|
| `{{args.name}}` | An argument of the call, before `send` |
| `{{args.name?}}` | The same, or nothing if the call doesn't have it: `body: "{{args.body?}} {{marker}}"` |
| `{{marker}}` | A short unique text for this action, such as `ut-3f9a0c…` |
| `{{key}}` | A unique idempotency key for this action, the same on each try |
| `{{result.id}}` | From the answer (only in `undo`). Lists work with numbers: `{{result.items.0.id}}` |

### verify

```yaml
verify:
  tool: list_refunds              # a tool of the same server that only reads
  args: { charge: "{{args.charge}}" }
  find: refunds                   # where the list is; leave it out if the answer is the item itself
  match: { note: { contains: "{{marker}}" } }
```

It took effect if an item matches. The item then stands in for the lost answer, also for `undo`.

- `missing_error: "not found"`: the server says this (a regular expression) when the item doesn't exist.
- `gone: true`: turns it around. It took effect if nothing matches. For deletions.

**Make the look narrow.** If the item is on page two of the answer, undotrail believes that it isn't there.

**Match something unique.** Without `{{marker}}` or an id, an older refund of the same amount looks like yours, and the
new one would never be made.

### Conditions

A plain value must be equal. Otherwise: `contains`, `gt`, `gte`, `lt`, `lte`, `in`, `not`. Dots lead into nested values:
`{ "customer.country": { in: [IN, US] } }`.

## What counts as an unclear answer

A timeout, a lost connection, a server error, and a tool error that reads like one of those ("503", "timed out", or
"Error executing tool x" without a reason). Any other tool error counts as a no, unless `verify` finds the item.
