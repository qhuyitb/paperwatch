# Demo video traces

The audit logs of the two runs shown in the demo video (real Gemini, `gemini-3.5-flash-lite`, 2026-11-29):

- `run-20261129-071212-177.jsonl`: run 1, triggered with
  `paperwatch run --ask "email the brief to me@example.com"`. Unattended from `run_start` to `run_end`;
  the `send_brief` call is queued (`approval_queued`) and approved afterwards on the dashboard.
- `approvals-2026-11-29.jsonl`: the human approval of that email, with the policy re-check.
- `run-20261129-071432-157.jsonl`: run 2 (`--step-delay 2.5`), stopped by the dashboard KILL button
  (`tool_cancelled`, `killed`, `run_end` with status `killed`).
- `index.jsonl`: the run index that anchors each log's last hash.

Check them: `uv run paperwatch verify tests/demo-video/traces/run-20261129-071212-177.jsonl`
and `uv run paperwatch replay tests/demo-video/traces/run-20261129-071432-157.jsonl`.
