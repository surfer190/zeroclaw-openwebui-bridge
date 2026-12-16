# Contributing

Run the checks from `zeroclaw-bridge/`:

```bash
uv sync --frozen
uv run --frozen pytest
```

For a live smoke test, start ZeroClaw and the bridge and use a dummy API key:

```bash
uv run --frozen python smoke_test.py
```

Keep new behavior covered by tests using the mock transport in
`tests/test_bridge.py`; tests must not need real provider credentials.
