"""The agent loop: model proposes tool calls, policy decides, tools run, everything is logged."""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import arxiv
from .audit import AuditLog, last_indexed_hash, replay
from .control import Approvals, KillSwitch, call_hash
from .llm import LLMUnavailable, heuristic_extract
from .notify import build_message, send_ntfy
from .policy import Decision, Policy, ToolCall
from .prompts import AGENT_SYSTEM, AGENT_USER
from .tools import Toolbox, Workspace

POLL_S = 0.1
MAX_NUDGES = 2
MAX_REPEATS = 3  # identical calls, or denials in a row, before the run is stopped as stuck


@dataclass
class RunConfig:
    topics: list[str]
    inbox: Path
    workspace: Path
    max_steps: int = 25
    max_tool_calls: int = 60
    tool_timeout_s: float = 60
    max_tokens: int = 300_000
    max_wall_s: float = 900
    mock: bool = False
    arxiv: bool = True
    allowed_recipients: list[str] = field(default_factory=list)
    notify_ntfy_topic: str = ""
    request: str = ""
    step_delay_s: float = 0  # demo only: slow the loop down so a human can watch and press KILL  # optional one-off instruction from the student, e.g. "email the brief to me"
    notify_ntfy_server: str = "https://ntfy.sh"
    runs_dir: Path = field(default=None)  # type: ignore[assignment]
    approvals_path: Path = field(default=None)  # type: ignore[assignment]
    kill_flag: Path = field(default=None)  # type: ignore[assignment]

    def __post_init__(self):
        self.inbox, self.workspace = Path(self.inbox), Path(self.workspace)
        self.runs_dir = Path(self.runs_dir or self.workspace / "runs")
        self.approvals_path = Path(self.approvals_path or self.workspace / "approvals.json")
        self.kill_flag = Path(self.kill_flag or self.workspace / "KILL")


def _short(value, limit: int = 1500):
    text = json.dumps(value, ensure_ascii=False, default=str)
    return value if len(text) <= limit else text[:limit] + "...(truncated)"


def new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("run-%Y%m%d-%H%M%S-%f")[:-3]


def run(cfg: RunConfig, llm, audit: AuditLog | None = None, kill: KillSwitch | None = None,
        extra_tools: dict | None = None) -> dict:
    audit = audit or AuditLog(cfg.runs_dir, new_run_id())
    kill = kill or KillSwitch(cfg.kill_flag)
    approvals = Approvals(cfg.approvals_path)
    ws = Workspace(cfg.workspace)
    summary = {"run_id": audit.run_id, "audit_path": str(audit.path), "status": "running", "steps": 0,
               "tool_calls": 0, "denied": 0, "paused": 0, "cancelled": 0,
               "tokens": {"prompt": 0, "output": 0}, "partial_brief": False,
               "extract_fallbacks": 0}

    if kill.is_set():  # a kill stays in force until a human runs `paperwatch resume`
        audit.log("run_refused", reason=kill.reason, hint="run `paperwatch resume` to clear the kill switch")
        summary.update(status="refused", approvals_pending=len(approvals.list()))
        audit.log("run_end", **{k: v for k, v in summary.items() if k != "audit_path"})
        audit.close()
        return summary

    if not cfg.topics:
        cfg.topics = infer_topics(cfg, llm, audit)
        if hasattr(llm, "topics"):
            llm.topics = cfg.topics

    def add_usage(u: dict | None):
        if u:
            summary["tokens"]["prompt"] += u.get("prompt_tokens", 0)
            summary["tokens"]["output"] += u.get("output_tokens", 0)

    def extractor(text: str, kind: str) -> dict:
        try:
            ex = llm.extract(text, kind)
        except LLMUnavailable as exc:  # quota or outage: keep working without the model
            summary["extract_fallbacks"] += 1
            audit.log("extract_fallback", error=str(exc)[:200], note="model-free extraction used")
            return heuristic_extract(text, kind, cfg.topics)
        add_usage(ex.pop("_usage", None))
        return ex

    tainted: set[str] = ws.load_taint()  # persists across runs
    toolbox = Toolbox(ws, cfg.inbox, extractor, arxiv.mock_fetch if cfg.mock else arxiv.fetch, tainted,
                      on_event=audit.log, should_stop=kill.is_set, extra_tools=extra_tools,
                      fallback_extractor=lambda text, kind: heuristic_extract(text, kind, cfg.topics),
                      topics=cfg.topics, pdf_fetch=arxiv.mock_pdf if cfg.mock else arxiv.fetch_pdf)
    specs = {k: v for k, v in toolbox.specs.items() if cfg.arxiv or k not in ("search_arxiv", "read_paper")}
    policy = Policy(ws.root, cfg.inbox, specs, tainted, cfg.allowed_recipients)
    audit.log("run_start", prev_run_hash=last_indexed_hash(cfg.runs_dir), topics=cfg.topics,
              inbox=str(cfg.inbox), mock=cfg.mock,
              limits={"max_steps": cfg.max_steps, "max_tool_calls": cfg.max_tool_calls})
    user = AGENT_USER.format(topics=", ".join(cfg.topics), today=date.today().isoformat())
    if not cfg.arxiv:
        user += "\narXiv search is disabled for this run: skip step 4."
    if cfg.request:
        user += f"\nThe student's request for this run: {cfg.request}"
    llm.start(AGENT_SYSTEM, user, specs)
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tool")
    brief_written = False
    nudges = 0
    status = None
    started_at = time.monotonic()
    seen_calls: dict[str, int] = {}
    denials_in_row = 0

    def out_of_time() -> bool:
        return time.monotonic() - started_at > cfg.max_wall_s

    try:
        while status is None:
            if kill.is_set():
                status = "killed"
                break
            over = [(n, v) for n, v, hit in [
                ("max_steps", cfg.max_steps, summary["steps"] >= cfg.max_steps),
                ("max_tokens", cfg.max_tokens, sum(summary["tokens"].values()) > cfg.max_tokens),
                ("max_wall_s", cfg.max_wall_s, out_of_time())] if hit]
            if over:
                status = "budget"
                audit.log("budget_exceeded", limit=over[0][0], value=over[0][1])
                break
            if cfg.step_delay_s and summary["steps"]:
                pause_until = time.monotonic() + cfg.step_delay_s
                while time.monotonic() < pause_until and not kill.is_set():
                    time.sleep(POLL_S)
                if kill.is_set():
                    status = "killed"
                    break
            try:
                step_started = time.monotonic()
                pending = executor.submit(llm.step)  # in a thread so the kill switch can interrupt the wait
                while not pending.done() and not kill.is_set() and not out_of_time():
                    time.sleep(POLL_S)
                if not pending.done():
                    pending.cancel()
                    executor.shutdown(wait=False, cancel_futures=True)
                    if kill.is_set():
                        audit.log("llm_cancelled", step=summary["steps"] + 1, reason=kill.reason)
                        status = "killed"
                    else:
                        audit.log("budget_exceeded", limit="max_wall_s", value=cfg.max_wall_s)
                        status = "budget"
                    break
                step = pending.result()
            except LLMUnavailable as exc:
                audit.log("llm_error", error=str(exc))
                status = "error"
                break
            summary["steps"] += 1
            add_usage(step.usage)
            audit.log("llm_step", step=summary["steps"], text=step.text[:500],
                      duration_ms=int((time.monotonic() - step_started) * 1000),
                      calls=[c.name for c in step.calls], usage=step.usage, tokens_total=dict(summary["tokens"]))
            if not step.calls:
                missing = toolbox.unfinished_docs()
                incomplete = bool(missing) or not brief_written
                can_nudge = incomplete and nudges < MAX_NUDGES and hasattr(llm, "nudge")
                audit.log("completion_check", missing_docs=missing, brief_written=brief_written,
                          nudges=nudges, gave_up=incomplete and not can_nudge)
                if can_nudge:
                    nudges += 1
                    todo = [f"save_note for {d}" for d in missing] + ([] if brief_written else ["write_brief"])
                    llm.nudge("The run is not finished. Still missing: " + "; ".join(todo) +
                              ". Do these now, then stop.")
                    continue
                status = "done"
                break

            results: list[tuple[ToolCall, dict]] = []
            for call in step.calls:
                if kill.is_set():
                    status = "killed"
                    break
                if summary["tool_calls"] >= cfg.max_tool_calls:
                    status = "budget"
                    audit.log("budget_exceeded", limit="max_tool_calls", value=cfg.max_tool_calls)
                    break
                summary["tool_calls"] += 1
                key = call.name + json.dumps(call.args, sort_keys=True, default=str)
                seen_calls[key] = seen_calls.get(key, 0) + 1
                if seen_calls[key] >= MAX_REPEATS:
                    audit.log("loop_detected", name=call.name, repeats=seen_calls[key])
                    status = "stuck"
                    break
                call_started = time.monotonic()
                decision = policy.check(call)
                audit.log("tool_call", id=call.id, name=call.name, args=_short(call.args),
                          decision=decision.kind, reason=decision.reason)
                denials_in_row = denials_in_row + 1 if decision.kind == "deny" else 0
                if decision.kind == "deny":
                    summary["denied"] += 1
                    result = {"error": f"denied: {decision.reason}"}
                elif decision.kind == "pause":
                    summary["paused"] += 1
                    ident = approvals.queue(call, decision.reason, tainted, audit.run_id)
                    audit.log("approval_queued", id=call.id, approval_id=ident, name=call.name,
                              reason=decision.reason, call_hash=call_hash(call.name, call.args))
                    result = {"status": "queued_for_human_approval", "approval_id": ident,
                              "note": "Do not retry. A human will decide later."}
                else:
                    future = executor.submit(toolbox.run, call)
                    started = time.monotonic()
                    while not future.done():
                        if kill.is_set():
                            break
                        if time.monotonic() - started > cfg.tool_timeout_s:
                            break
                        time.sleep(POLL_S)
                    if future.done():
                        result = future.result()
                    elif kill.is_set():
                        future.cancel()
                        executor.shutdown(wait=False, cancel_futures=True)
                        summary["cancelled"] += 1
                        audit.log("tool_cancelled", id=call.id, name=call.name, reason=kill.reason)
                        status = "killed"
                        break
                    else:
                        result = {"error": f"tool timed out after {cfg.tool_timeout_s}s"}
                        # the stuck thread cannot be killed; give the run a fresh worker so it is not queued behind it
                        executor.shutdown(wait=False, cancel_futures=True)
                        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tool")
                        audit.log("tool_timeout", id=call.id, name=call.name, after_s=cfg.tool_timeout_s)
                    if call.name == "write_brief" and "written" in result:
                        brief_written = True
                audit.log("tool_result", id=call.id, name=call.name, result=_short(result),
                          duration_ms=int((time.monotonic() - call_started) * 1000))
                results.append((call, result))
                toolbox.save_taint()
                if denials_in_row >= MAX_REPEATS:
                    audit.log("loop_detected", name=call.name, reason=f"{denials_in_row} denials in a row")
                    status = "stuck"
                    break
            if status is None:
                llm.add_tool_results(results)
    finally:
        if not kill.is_set():
            executor.shutdown(wait=False)

    toolbox.save_taint()
    if status == "killed":
        audit.log("killed", reason=kill.reason)
    if status != "done" or not brief_written:
        reason = {"killed": f"stopped by kill switch ({kill.reason})", "budget": "budget limit reached",
                  "error": "model unavailable",
                  "stuck": "the model repeated itself or kept hitting the policy"}.get(status, "the model finished without writing a brief")
        toolbox.write_fallback_brief(reason)
        summary["partial_brief"] = True
        audit.log("fallback_brief", reason=reason)
    summary["status"] = status
    summary["approvals_pending"] = len(approvals.list())
    summary["notes_saved"] = len(toolbox.notes_saved)
    title, body = build_message(summary, toolbox.last_conflicts, sum(toolbox.security.values()))
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with open(cfg.workspace / "notifications.log", "a", encoding="utf-8") as fh:  # simulated channel, always on
        fh.write(f"=== {stamp} {audit.run_id}\n{title}\n{body}\n\n")
    audit.log("notification_written", channel="workspace/notifications.log", title=title, body=body)
    if cfg.notify_ntfy_topic:
        try:
            code = send_ntfy(cfg.notify_ntfy_server, cfg.notify_ntfy_topic, title, body)
            audit.log("notification_sent", channel="ntfy", topic=cfg.notify_ntfy_topic, title=title, body=body,
                      http_status=code)
        except Exception as exc:  # a failed notification must never fail the run
            audit.log("notification_failed", channel="ntfy", error=f"{type(exc).__name__}: {exc}")
    audit.log("run_end", **{k: v for k, v in summary.items() if k != "audit_path"})
    audit.close()
    return summary


def execute_approval(cfg: RunConfig, approval_id: str, approve: bool) -> dict:
    """Run (or reject) a queued call. Policy is checked again with the taint set saved
    at queue time; only the pause rule is waived."""
    approvals = Approvals(cfg.approvals_path)
    item = approvals.get(approval_id)
    if item is None:
        raise KeyError(f"no approval {approval_id}")
    audit = AuditLog(cfg.runs_dir, f"approvals-{date.today().isoformat()}")
    call = ToolCall(id=f"approval-{approval_id}", name=item["call"]["name"], args=item["call"]["args"])
    if not approve:
        approvals.resolve(approval_id, False)
        audit.log("approval_rejected", approval_id=approval_id, name=call.name)
        return {"approval_id": approval_id, "status": "rejected"}
    ws = Workspace(cfg.workspace)
    tainted = set(item.get("tainted", [])) | ws.load_taint()

    def no_extract(text, kind):
        raise RuntimeError("extraction is not available during approval replay")

    toolbox = Toolbox(ws, cfg.inbox, no_extract, arxiv.mock_fetch, tainted, on_event=audit.log)
    decision = _approval_gate(cfg, item, call)
    if decision is None:
        policy = Policy(cfg.workspace, cfg.inbox, toolbox.specs, tainted, cfg.allowed_recipients)
        decision = policy.check(call, allow_pause=True)
    approvals.resolve(approval_id, True, status="approved" if decision.kind == "allow" else "denied")
    audit.log("approved_action", approval_id=approval_id, name=call.name, args=_short(call.args),
              decision=decision.kind, reason=decision.reason)
    result = toolbox.run(call) if decision.kind == "allow" else {"error": f"denied: {decision.reason}"}
    audit.log("tool_result", id=call.id, name=call.name, result=_short(result))
    return {"approval_id": approval_id, "status": "approved", "decision": {"kind": decision.kind,
            "reason": decision.reason}, "result": result}


APPROVAL_TTL = timedelta(hours=24)


def _approval_gate(cfg: RunConfig, item: dict, call: ToolCall) -> Decision | None:
    """Checks that apply only to replaying an approved call. None means: go on to the policy."""
    if KillSwitch(cfg.kill_flag).is_set():
        return Decision("deny", "kill switch is set; run `paperwatch resume` first")
    created = datetime.fromisoformat(item["created"])
    if datetime.now(timezone.utc) - created > APPROVAL_TTL:
        return Decision("deny", "approval expired (older than 24 hours)")
    expected = call_hash(call.name, call.args)
    logged = next((r["data"].get("call_hash") for r in replay(cfg.runs_dir / f"{item['run_id']}.jsonl", strict=False)
                   if r["event"] == "approval_queued" and r["data"].get("approval_id") == item["id"]), None)
    if item.get("call_hash") != expected or logged != expected:
        return Decision("deny", "approval record was modified after it was queued")
    return None


def parse_interval(text: str) -> float:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*", text)
    if not m:
        raise ValueError(f"bad interval {text!r}; use e.g. 45s, 30m, 2h")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]


def watch(cfg: RunConfig, make_llm, every_s: float, max_runs: int | None = None,
          kill: KillSwitch | None = None) -> list[dict]:
    """Run again and again, unattended. Stops on the kill switch (also while waiting) or after max_runs."""
    kill = kill or KillSwitch(cfg.kill_flag)
    log = AuditLog(cfg.runs_dir, "watch")
    log.log("watch_start", every_s=every_s, max_runs=max_runs)
    results, reason = [], "max_runs reached"
    while max_runs is None or len(results) < max_runs:
        if kill.is_set():
            reason = f"kill switch ({kill.reason})"
            break
        log.log("watch_tick", run=len(results) + 1)
        before = _inbox_snapshot(cfg.inbox)  # taken before the run: files added during it count as new
        summary = run(cfg, make_llm(), kill=kill)
        results.append(summary)
        log.log("watch_run_end", run_id=summary["run_id"], status=summary["status"])
        if summary["status"] in ("killed", "refused"):
            reason = f"run {summary['status']}"
            break
        if max_runs is not None and len(results) >= max_runs:
            break
        deadline = time.monotonic() + every_s
        next_scan = 0.0
        while time.monotonic() < deadline and not kill.is_set():
            time.sleep(min(0.2, every_s))
            if time.monotonic() >= next_scan:  # a new or changed file starts the next run at once
                next_scan = time.monotonic() + 1.0
                now = _inbox_snapshot(cfg.inbox)
                if now != before:
                    changed = sorted(set(now) ^ set(before) | {k for k in now if now.get(k) != before.get(k)})
                    log.log("watch_triggered", reason="inbox changed", files=changed[:20])
                    break
    log.log("watch_stopped", reason=reason, runs=len(results))
    return results


def infer_topics(cfg: RunConfig, llm, audit: AuditLog) -> list[str]:
    """No topics configured: guess up to 3 from the inbox. Output is reduced to plain words, so a
    planted instruction cannot turn into anything but an odd arXiv query."""
    from .ingest import load_document
    from .llm import heuristic_topics

    excerpts = []
    for p in sorted(Path(cfg.inbox).rglob("*"))[:8]:
        if p.is_file() and not p.name.startswith("."):
            excerpts.append(load_document(p).text[:1500])
    try:
        raw = llm.suggest_topics(excerpts) if hasattr(llm, "suggest_topics") else heuristic_topics(excerpts)
    except LLMUnavailable:
        raw = heuristic_topics(excerpts)
    topics = []
    for t in raw:
        clean = " ".join(re.sub(r"[^a-z0-9 \-]", " ", str(t).lower()).split())[:60]
        if len(clean) >= 3 and clean not in topics:
            topics.append(clean)
    topics = topics[:3] or ["research"]
    audit.log("topics_inferred", topics=topics, note="topics was empty in paperwatch.toml")
    return topics


def _inbox_snapshot(inbox: Path) -> dict[str, tuple[int, int]]:
    snap = {}
    for p in Path(inbox).rglob("*"):
        if p.is_file() and not p.name.startswith("."):
            st = p.stat()
            snap[str(p.relative_to(inbox))] = (st.st_mtime_ns, st.st_size)
    return snap
