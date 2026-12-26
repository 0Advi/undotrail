# Security

Please report a vulnerability [privately](https://github.com/0Advi/undotrail/security/advisories/new), not in an issue.
Only the latest version gets fixes.

What to know when you use it:

- **The journal holds the arguments and answers of your agent's actions** in plain text, readable only by your user.
  Use `redact` for secrets in arguments.
- **The dashboard** listens on this computer only. Its address holds a new secret each time.
- **It isn't a sandbox.** An agent that can run commands as you can also run `undotrail approve`. Don't give an agent
  a shell if you rely on approvals.
- **It believes the servers.** A server that calls a dangerous tool read-only isn't questioned. `undotrail check` shows
  what it sees, and `kind: write` overrules it.
