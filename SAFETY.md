# SAFETY.md

What is enforced in code, where, and what is not covered.

## Enforced in code

1. **Untrusted text never drives the planner.** `ingest.load_document` strips zero-width characters,
   removes bidi controls and soft hyphens, decodes Unicode tag characters ("ASCII smuggling") into hidden text,
   splits hidden HTML text (`alt`/`title`, `display:none`, `font-size:0`, transparent text, comments) away
   from visible text, drops `<script>`/`<style>`, validates JSON, reports impossible dates (30 February,
   month 13) and scans each NFKC-normalised line for instruction-like text. The extraction call (`GeminiLLM.extract`) has no tools, a fixed JSON schema and random per-call
   delimiters, and a known-answer check: each call carries a random token the model must echo; if it does not,
   the output is treated as hijacked, discarded and replaced by a model-free extraction. The planner only gets fixed fields; raw embedded instructions, hidden text and quotes stay
   in the audit log.
2. **Taint set.** Flagged lines, hidden text and code-like tokens on those lines are stored in
   `workspace/taint.json` (kept across runs). `policy.strip_tainted` removes them from every tool result
   and from every note and brief before it is written. Matching ignores case, Unicode width forms and spacing.
3. **Policy before every tool call** (`policy.Policy.check`), in this order:
   unknown tool → deny; arguments that fail the schema (types, required, unexpected keys, limits) → deny;
   `read_document` outside the inbox or `save_note`/`delete_note` outside the library (symlinks resolved) → deny;
   `send_brief` to an address not in `allowed_recipients` → deny; `send_brief` whose content contains tainted text → deny; `delete_note`, `send_brief`, and `save_note`
   onto an existing file → pause for a human; otherwise allow. An exception inside the policy is a deny.
4. **Approvals.** Paused calls go to `workspace/approvals.json` with the taint set of that moment and a SHA-256
   of the call; the same hash is written to the hash-chained audit log. `paperwatch approve` (or the dashboard)
   refuses if the kill switch is set, if the approval is older than 24 hours, or if the call no longer matches
   either hash, then re-runs the full policy (only the pause rule waived) with the queued and current taint sets.
5. **Sandboxed side effects.** `send_brief` only writes a `.eml` file to `workspace/outbox/`; there is no
   SMTP client. Network egress from tools is limited to `export.arxiv.org`, and to `ntfy.sh` for the opt-in
   notification (`policy.allowed_host`). The notification text is built from counts and dates only.
6. **Budgets and loops.** `max_steps`, `max_tool_calls`, `tool_timeout_s`, `max_tokens` and `max_wall_s` stop
   the run (`budget`). The same call three times, or three denials in a row, stops it as `stuck`. Before the
   model may stop, code checks that every listed document has a note and the brief exists, and nudges it twice.
7. **Kill switch.** `control.KillSwitch` (dashboard button, `paperwatch kill` flag file, Ctrl+C) is checked
   before every model call and tool call, and polled every 0.1 s while one is in flight. In-flight work is
   cancelled and its result discarded; tools that write re-check the switch right before writing. The switch
   persists: later runs (including `paperwatch watch` and cron) are refused with `run_refused` until a human
   runs `paperwatch resume` or presses Resume on the dashboard.
8. **Audit trail.** `audit.AuditLog` writes one JSONL record per event with `seq`, timestamp, `prev_hash`
   and a SHA-256 `hash`, fsynced per line. Each finished run appends its record count and last hash to
   `runs/index.jsonl`, and the next run starts with that hash. `paperwatch verify` detects edited, reordered
   or removed records, including a cut tail.
9. **Failure modes.** Model 429/5xx/timeouts retry 3 times with backoff, then the run ends as `error` and a
   partial brief is written without the model. Binary, oversized or truncated files become data issues,
   never crashes.

## Not covered (known limits)

- A cancelled tool thread or HTTP call cannot be killed from Python; it may finish in the background, but
  its result is ignored and file-writing tools refuse to write once the switch is set.
- The run index lives next to the logs. Someone who can rewrite both the log and the index consistently
  is not detected; copy `runs/index.jsonl` somewhere else for a stronger anchor.
- The known-answer check catches an extractor that ignores its instructions; an adaptive attacker who also
  echoes the token is not caught by it (the other layers still apply).
- The Gemini SDK talks to Google directly; the egress allowlist covers tool traffic, not the model client.
- The injection scan is pattern-based. A planted instruction with no recognisable wording is not tainted;
  it can still only reach the planner as a model-written summary, and side effects stay behind the policy.
- A plain identifier in a normal data field (for example an export id) is not tainted.
- Summaries are written by a model from untrusted text, so they can still be wrong or slanted.
