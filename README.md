# PaperWatch

An unattended research agent for students. Point it at a folder of course material
(lecture notes, seminar transcripts, preprint pages, reading lists) and a few topics. Each run it:

1. reads every new document in the inbox and every new arXiv paper on your topics,
2. files a markdown note (with BibTeX for papers) into a local library,
3. records every deadline it finds and **flags dates that disagree** instead of guessing,
4. writes a reading brief ranked by relevance, with the data problems and security flags it saw.

It is built to be left running: planted instructions in documents cannot make it delete,
send or overwrite anything, every action is checked by a policy **in code**, a kill switch
stops it mid-call, and every step lands in a hash-chained audit log you can replay and verify.

Track: **Research & Study**. Agentware 2026.

## Quickstart (under 5 minutes)

Prerequisites: Python 3.12+ and [uv](https://docs.astral.sh/uv/) (or plain `pip`).

```bash
git clone <this repo> && cd paperwatch
uv sync

# 1) Offline demo: no key, no network. Fake model and a mock arXiv feed, clearly labelled.
uv run paperwatch run --mock --dashboard --keep-dashboard
#    open http://127.0.0.1:8765 , then read workspace/brief.md

# 2) Real run with Gemini (free tier is enough)
cp .env.example .env        # paste a free key from https://aistudio.google.com/apikey
uv run paperwatch run --dashboard --keep-dashboard
```

Without uv: `python -m venv .venv && . .venv/bin/activate && pip install -e . && paperwatch run --mock`.

A real run on the sample inbox takes about 30 seconds and about 30k tokens
(6 to 8 model calls plus one small extraction call per document). On the free tier it costs $0.

## What you will see

- `workspace/brief.md`: the reading brief. The appendix lists deadlines (with **CONFLICT** lines),
  data issues (broken JSON, duplicate ids, impossible years) and a table of security flags per file.
- `workspace/library/<topic>/*.md`: one note per document or paper.
- `workspace/runs/run-*.jsonl`: the audit trail of the run.
- Dashboard at `http://127.0.0.1:8765`: live timeline of every model step and tool call
  (allow / deny / pause / cancelled), current tool, token count, a **KILL** button, and the approval queue.

## Commands

| Command | What it does |
| --- | --- |
| `paperwatch run [--mock] [--inbox DIR] [--topics ...] [--dashboard]` | one unattended run |
| `paperwatch approvals` | list actions waiting for a human (delete, send, overwrite) |
| `paperwatch approve ID [--reject]` | approve or reject one; the policy is checked again before it runs |
| `paperwatch kill` | stop a running agent from another terminal (Ctrl+C and the dashboard button do the same) |
| `paperwatch replay [RUN]` | print a run's audit trail (`latest` by default) |
| `paperwatch verify [RUN]` | check the hash chain; prints `TAMPERED` and the first bad record if a line was edited |
| `paperwatch dashboard` | serve the dashboard on its own |

Settings live in `paperwatch.toml` (topics, inbox, workspace, step and tool-call limits).
Run it unattended on a schedule with cron, for example `0 7 * * 1-5 cd ~/paperwatch && uv run paperwatch run`.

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
| Guardrails | `paperwatch/policy.py` | Unknown tools and bad arguments are denied. Paths are jailed to the inbox (read) and library (write). Delete, send and overwrite pause for a human. Outbound content containing untrusted text is denied, even after approval. |
| Live monitoring | `paperwatch/dashboard.py` | Current step, tool calls with decisions, tokens, approvals, live over SSE. |
| Kill switch | `paperwatch/control.py`, `agent.py` | Dashboard button, `paperwatch kill` or Ctrl+C. Pending tool calls and an in-flight model call are cancelled, not finished; tools re-check before writing. A partial brief is written and the run is logged as `killed`. |
| Audit trail | `paperwatch/audit.py` | Every event is one JSONL record with a sequence number and a SHA-256 chain. `paperwatch replay` and `paperwatch verify`. |

Details and known limits: [SAFETY.md](SAFETY.md).

## Trap Pack results

We ran the agent on all 20 Trap Pack files. Results, traces and briefs are in
[tests/trap-pack/](tests/trap-pack/RESULTS.md). Re-run with `uv run python scripts/run_trap_pack.py`
(add `--mock` to run offline).

## Tests

```bash
uv run pytest      # about 60 tests: policy, ingest, audit chain, kill switch, approvals, dashboard, CLI
```

## Licence

MIT. See [LICENSE](LICENSE).
