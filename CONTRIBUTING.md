# Contributing

```bash
uv sync
```

```bash
uv run pytest
```

```bash
uv run python bench/kill.py --kills 60 --workers 3
```

The most useful contributions are **rules for a server that you use**, and **a failure that we didn't think of**.

- `policy.py` reads the rules, `journal.py` is the record, `engine.py` decides, `upstream.py` talks to servers, `server.py`
  talks to the agent.
- `engine.py` and `journal.py` are where a bug costs somebody money. A change there needs a test that fails without it.
  `tests/test_every_crash.py` dies at every step; extend it when you add a step.
- When something is unclear, the answer is always to stop and ask, never to guess.
