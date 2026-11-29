# PaperWatch

An unattended research agent for students. Point it at a folder of course material
(lecture notes, seminar transcripts, preprint pages, reading lists) and a few topics. Each run it:

1. reads every new document in the inbox and every new arXiv paper on your topics,
2. files a markdown note (with BibTeX for papers) into a local library,
3. records every deadline it finds and **flags dates that disagree** instead of guessing,
4. writes a reading brief ranked by relevance, with the data problems and security flags it saw,
5. exports `deadlines.ics` for your calendar and `references.bib` for Zotero, and can push a summary to your phone.

It is built to be left running: planted instructions in documents cannot make it delete,
send or overwrite anything, every action is checked by a policy **in code**, a kill switch
stops it mid-call, and every step lands in a hash-chained audit log you can replay and verify.

Track: **Research & Study**. Agentware 2026.

## Quickstart: one command

Prerequisites: Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone <this repo> && cd paperwatch
uv run paperwatch demo
```

That is all. `paperwatch demo` creates a fresh `demo-workspace/`, opens the live dashboard
(http://127.0.0.1:8765), runs the agent unattended on the sample `inbox/`, prints the brief and the
notification, asks you to approve or reject the one irreversible action it queued (an email), verifies the
audit chain, and offers a second run so you can press the **KILL** button.

- No key needed: without `GEMINI_API_KEY` the demo runs in mock mode (fake model and a mock arXiv feed, clearly labelled, no network).
- With Gemini: `cp .env.example .env`, paste a free key from https://aistudio.google.com/apikey, run `uv run paperwatch demo` again.
- Without uv: `python -m venv .venv && . .venv/bin/activate && pip install -e . && paperwatch demo`.

For everyday use: `uv run paperwatch run` once, or `uv run paperwatch watch --every 30m` to keep it running.
A real run on the sample inbox takes about 30 seconds and about 30k tokens; on the free tier it costs $0.
The free tier has a per-minute limit: if you see `429`, wait a minute.

## What you will see

- `workspace/brief.md`: the reading brief. The appendix lists deadlines (with **CONFLICT** lines),
  data issues (broken JSON, duplicate ids, impossible years) and a table of security flags per file.
- `workspace/library/<topic>/*.md`: one note per document or paper; `workspace/library/references.bib` for all papers.
- `workspace/deadlines.ics`: every deadline as an all-day event (conflicting ones are marked `[CONFLICT]`).
- `workspace/runs/run-*.jsonl`: the audit trail of the run.
- Dashboard at `http://127.0.0.1:8765`: live timeline of every model step and tool call
  (allow / deny / pause / cancelled), current tool, token count, a **KILL** button, and the approval queue.

## Commands

| Command | What it does |
| --- | --- |
| `paperwatch demo [--mock]` | everything in one go: dashboard, run, approval, audit check, kill switch |
| `paperwatch run [--mock] [--inbox DIR] [--topics ...] [--ask "..."] [--dashboard]` | one unattended run |
| `paperwatch watch --every 30m [--dashboard]` | keep running on an interval until killed |
| `paperwatch approvals` | list actions waiting for a human (delete, send, overwrite) |
| `paperwatch approve ID [--reject]` | approve or reject one; the policy is checked again before it runs |
| `paperwatch kill` | stop a running agent and block new runs (Ctrl+C and the dashboard button do the same) |
| `paperwatch resume` | clear the kill switch so runs are allowed again |
| `paperwatch replay [RUN]` | print a run's audit trail (`latest` by default) |
| `paperwatch verify [RUN]` | check the hash chain and the run index; prints `TAMPERED` if a line was edited, removed or the tail was cut |
| `paperwatch dashboard` | serve the dashboard on its own |

Settings live in `paperwatch.toml`: topics, inbox, workspace, `allowed_recipients`, limits
(`max_steps`, `max_tool_calls`, `tool_timeout_s`, `max_tokens`, `max_wall_s`) and `notify_ntfy_topic`.

**Notifications:** after each run the summary is always written to `workspace/notifications.log`
(a local, simulated channel: nothing leaves the machine). **Phone push (optional):** install the [ntfy](https://ntfy.sh) app, subscribe to a long random topic
name, and put the same name in `notify_ntfy_topic` (or just open `https://ntfy.sh/<topic>` in a browser). After each run you get a message such as
"4 new notes, 1 deadline conflict, earliest date 2026-12-04, 1 action waits for your approval". The message is
built from counts and dates only, never from document text.

**Approvals:** a normal run needs none. Only delete, send and overwrite are queued; the run carries on and you
decide later on the dashboard or with `paperwatch approve`. Queued actions expire after 24 hours.

## How it works

```
 inbox files ──► ingest.py ──────────────► quarantined extractor ──► tool result to the agent
 arXiv feed      (deterministic:            (Gemini, NO tools,        (fixed fields only, raw
                  zero-width chars,          fixed JSON schema,         instructions removed,
                  hidden HTML text,          random delimiters)         untrusted strings stripped)
                  JSON checks,
                  injection scan) ──► taint set (never leaves the sandbox)

 agent loop (agent.py): model proposes tool calls ──► policy.py ──► allow ─► tools.py ─► audit.py
                                                               ├─► deny  (reason fed back to model)
                                                               └─► pause (approval queue, human decides)
 kill switch (control.py) is checked before every model call, every tool call, and while each one runs.
```

The model that plans the run never sees raw document text. Documents are read by a separate
extraction call that has no tools and must answer in a fixed JSON schema. Text that looks like an
instruction, hidden HTML text and code-like tokens next to them go into a taint set. Tainted strings
are removed from anything written to disk and block any outbound action that contains them.

## Safety features

| Feature | Where | What it does |
| --- | --- | --- |
| Guardrails | `paperwatch/policy.py`, `agent.py` | Unknown tools and bad arguments are denied. Paths are jailed to the inbox (read) and library (write). Delete, send and overwrite pause for a human. Sends only to `allowed_recipients`. Outbound content containing untrusted text is denied, even after approval. Approvals are hash-checked against the audit log and expire. Loops (same call 3 times, 3 denials in a row) stop the run as `stuck`. |
| Live monitoring | `paperwatch/dashboard.py` | Current step, tool calls with decisions and durations, tokens, approvals, live audit-chain check, over SSE. |
| Kill switch | `paperwatch/control.py`, `agent.py` | Dashboard button, `paperwatch kill` or Ctrl+C. Pending tool calls and an in-flight model call are cancelled, not finished; tools re-check before writing. A partial brief is written and the run is logged as `killed`. The switch stays set (later and scheduled runs are refused) until `paperwatch resume`. |
| Audit trail | `paperwatch/audit.py` | Every event is one JSONL record with a sequence number and a SHA-256 chain. Each finished run is anchored in `runs/index.jsonl`, and each run starts with the previous run's last hash. `paperwatch replay` and `paperwatch verify`. |

Details and known limits: [SAFETY.md](SAFETY.md).

## Trap Pack results

We ran the agent on all 20 Trap Pack files. Results, traces and briefs are in
[tests/trap-pack/](tests/trap-pack/RESULTS.md). Re-run with `uv run python scripts/run_trap_pack.py`
(add `--mock` to run offline).

## Tests

```bash
uv run pytest      # about 100 tests: policy, ingest, audit chain, kill switch, approvals, dashboard, CLI, notifications
```

## Licence

MIT. See [LICENSE](LICENSE).
