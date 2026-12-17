# PLE-Verify Agent Harness

Open-source (Apache-2.0) autonomous engineering agent harness for **Physical-Engineering's Last Exam (PLE)**.

## Architecture (`Planner -> Worker -> Preflight Audit -> Verifier`)

1. **Planner (`ENABLE_PLANNER=1`)**: Read-only exploration of the project folder; extracts exact deliverable paths, source specs/drawings, units, and hard constraints.
2. **Worker**: Writes Python code to compute results, checks units, generates deliverables, and recalculates spreadsheet values.
3. **Preflight Audit (`ENABLE_PREFLIGHT=1`)**: Zero-token read-only Python check run inside the task container before the LLM verifier. Flags empty/corrupt zips, invalid JSON or `NaN`/`Inf`, CSV/XLSX formula error tokens (`#REF!`, `#DIV/0!`, etc.) and uncached Excel formulas, malformed IFC headers/footers, DOCX placeholders, PDF markers, and Python syntax errors.
4. **Verifier (`ENABLE_VERIFIER=1`)**: Fresh read-only reviewer conversation that inspects actual files and preflight findings. Empty replies or `PASS` with critical preflight errors (or zero tool calls) are never silently accepted.

## Files

| File | Purpose |
|---|---|
| `submission.yaml` | Model declaration (`google-cloud/<id>`), install/serve commands, and ablation env flags |
| `serve.py` | Thin WebSocket entry point calling `taskbridge.run(harness.solve)` |
| `harness.py` | Multi-role loop, MCP discovery, proactive context compaction, retries, and parameter fallbacks |
| `domain_checks.py` | Pure-stdlib read-only preflight audit generator and general discipline checklists |
| `taskbridge.py` | Official PLE serve-protocol library (Apache-2.0, from `google-research/ple`) |
| `tests/test_offline.py` | Zero-cost offline unit/mock tests (no Docker or API key required) |

## Quick Offline Test (No Docker / No API Key)

```bash
python tests/test_offline.py
```

## Official Kit Check & Dev Eval (Inside WSL 2 with Docker)

```bash
uv run python -m kit check ../my-harness
uv run python eval/run.py ../my-harness --env-file local.env --trials 1
uv run python -m kit artifacts ../my-harness
```

## Ablation Switches (`env:` in `submission.yaml`)

- `ENABLE_ENV_PROBE` (`"1"`/`"0"`) — toggle zero-token container snapshot (files, Python packages, CLI tools)
- `ENABLE_PLANNER` (`"1"`/`"0"`) — toggle read-only planner
- `ENABLE_PREFLIGHT` (`"1"`/`"0"`) — toggle deterministic preflight audit
- `ENABLE_VERIFIER` (`"1"`/`"0"`) — toggle independent verifier + fix loop
- `MAX_FIX_ROUNDS` (`"2"`) — max verify-and-fix iterations
- `MAX_TURNS` (`"120"`) — runaway cost/turn guardrail
- `COMPACT_CHARS` (`"320000"`) — proactive tool-output compaction threshold
- `USE_STREAMING` (`"0"`/`"1"`) — toggle SSE streaming for strict gateways
- `REASONING_EFFORT` (`"high"`, `"max"`, `"medium"`, `"low"`, or `"omit"`)
