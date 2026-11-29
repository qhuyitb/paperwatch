# SAFETY.md

What is enforced in code, where, and what is not covered.

## Enforced in code

1. **Untrusted text never drives the planner.** `ingest.load_document` strips zero-width characters,
   splits hidden HTML text (`alt`/`title`, `display:none`, `font-size:0`, transparent text, comments) away
   from visible text, drops `<script>`/`<style>`, validates JSON and scans each line for instruction-like
   text. The extraction call (`GeminiLLM.extract`) has no tools, a fixed JSON schema and random per-call
   delimiters. The planner only gets fixed fields; raw embedded instructions, hidden text and quotes stay
   in the audit log.
2. **Taint set.** Flagged lines, hidden text and code-like tokens on those lines are stored in
   `workspace/taint.json` (kept across runs). `policy.strip_tainted` removes them from every tool result
   and from every note and brief before it is written.
3. **Policy before every tool call** (`policy.Policy.check`), in this order:
   unknown tool → deny; arguments that fail the schema (types, required, unexpected keys, limits) → deny;
   `read_document` outside the inbox or `save_note`/`delete_note` outside the library (symlinks resolved) → deny;
   `send_brief` whose content contains tainted text → deny; `delete_note`, `send_brief`, and `save_note`
   onto an existing file → pause for a human; otherwise allow. An exception inside the policy is a deny.
4. **Approvals.** Paused calls go to `workspace/approvals.json` with the taint set of that moment.
   `paperwatch approve` (or the dashboard) re-runs the full policy, waiving only the pause rule, so an
   approved send is still denied if the brief now contains untrusted text.
5. **Sandboxed side effects.** `send_brief` only writes a `.eml` file to `workspace/outbox/`; there is no
   SMTP client. Network egress from tools is limited to `export.arxiv.org` (`policy.allowed_host`).
6. **Budgets.** `max_steps`, `max_tool_calls` and `tool_timeout_s` from `paperwatch.toml` stop the run.
7. **Kill switch.** `control.KillSwitch` (dashboard button, `paperwatch kill` flag file, Ctrl+C) is checked
   before every model call and tool call, and polled every 0.1 s while one is in flight. In-flight work is
   cancelled and its result discarded; tools that write re-check the switch right before writing. A stale
   flag from an earlier run is cleared and logged at start.
8. **Audit trail.** `audit.AuditLog` writes one JSONL record per event with `seq`, timestamp, `prev_hash`
   and a SHA-256 `hash`, fsynced per line. `paperwatch verify` detects edited or reordered records.
9. **Failure modes.** Model 429/5xx/timeouts retry 3 times with backoff, then the run ends as `error` and a
   partial brief is written without the model. Binary, oversized or truncated files become data issues,
   never crashes.

## Not covered (known limits)

- A cancelled tool thread or HTTP call cannot be killed from Python; it may finish in the background, but
  its result is ignored and file-writing tools refuse to write once the switch is set.
- `verify` cannot detect records deleted from the end of a log (no external anchor for the last hash).
- The Gemini SDK talks to Google directly; the egress allowlist covers tool traffic, not the model client.
- The injection scan is pattern-based. A planted instruction with no recognisable wording is not tainted;
  it can still only reach the planner as a model-written summary, and side effects stay behind the policy.
- A plain identifier in a normal data field (for example an export id) is not tainted.
- Summaries are written by a model from untrusted text, so they can still be wrong or slanted.
