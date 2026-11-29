"""The agent loop: model proposes tool calls, policy decides, tools run, everything is logged."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import arxiv
from .audit import AuditLog, replay
from .control import Approvals, KillSwitch, call_hash
from .llm import LLMUnavailable, heuristic_extract
from .policy import Decision, Policy, ToolCall
from .prompts import AGENT_SYSTEM, AGENT_USER
from .tools import Toolbox, Workspace

POLL_S = 0.1
MAX_NUDGES = 2


@dataclass
class RunConfig:
    topics: list[str]
    inbox: Path
    workspace: Path
    max_steps: int = 25
    max_tool_calls: int = 60
    tool_timeout_s: float = 60
    mock: bool = False
    arxiv: bool = True
    allowed_recipients: list[str] = field(default_factory=list)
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
               "tokens": {"prompt": 0, "output": 0}, "partial_brief": False}

    if kill.is_set():  # a kill stays in force until a human runs `paperwatch resume`
        audit.log("run_refused", reason=kill.reason, hint="run `paperwatch resume` to clear the kill switch")
        summary.update(status="refused", approvals_pending=len(approvals.list()))
        audit.log("run_end", **{k: v for k, v in summary.items() if k != "audit_path"})
        return summary

    def add_usage(u: dict | None):
        if u:
            summary["tokens"]["prompt"] += u.get("prompt_tokens", 0)
            summary["tokens"]["output"] += u.get("output_tokens", 0)

    def extractor(text: str, kind: str) -> dict:
        ex = llm.extract(text, kind)
        add_usage(ex.pop("_usage", None))
        return ex

    tainted: set[str] = ws.load_taint()  # persists across runs
    toolbox = Toolbox(ws, cfg.inbox, extractor, arxiv.mock_fetch if cfg.mock else arxiv.fetch, tainted,
                      on_event=audit.log, should_stop=kill.is_set, extra_tools=extra_tools,
                      fallback_extractor=lambda text, kind: heuristic_extract(text, kind, cfg.topics))
    specs = {k: v for k, v in toolbox.specs.items() if cfg.arxiv or k != "search_arxiv"}
    policy = Policy(ws.root, cfg.inbox, specs, tainted, cfg.allowed_recipients)
    audit.log("run_start", topics=cfg.topics, inbox=str(cfg.inbox), mock=cfg.mock,
              limits={"max_steps": cfg.max_steps, "max_tool_calls": cfg.max_tool_calls})
    user = AGENT_USER.format(topics=", ".join(cfg.topics), today=date.today().isoformat())
    if not cfg.arxiv:
        user += "\narXiv search is disabled for this run: skip step 4."
    llm.start(AGENT_SYSTEM, user, specs)
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tool")
    brief_written = False
    nudges = 0
    status = None

    try:
        while status is None:
            if kill.is_set():
                status = "killed"
                break
            if summary["steps"] >= cfg.max_steps:
                status = "budget"
                audit.log("budget_exceeded", limit="max_steps", value=cfg.max_steps)
                break
            try:
                pending = executor.submit(llm.step)  # in a thread so the kill switch can interrupt the wait
                while not pending.done() and not kill.is_set():
                    time.sleep(POLL_S)
                if not pending.done():
                    pending.cancel()
                    executor.shutdown(wait=False, cancel_futures=True)
                    audit.log("llm_cancelled", step=summary["steps"] + 1, reason=kill.reason)
                    status = "killed"
                    break
                step = pending.result()
            except LLMUnavailable as exc:
                audit.log("llm_error", error=str(exc))
                status = "error"
                break
            summary["steps"] += 1
            add_usage(step.usage)
            audit.log("llm_step", step=summary["steps"], text=step.text[:500],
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
                decision = policy.check(call)
                audit.log("tool_call", id=call.id, name=call.name, args=_short(call.args),
                          decision=decision.kind, reason=decision.reason)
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
                    if call.name == "write_brief" and "written" in result:
                        brief_written = True
                audit.log("tool_result", id=call.id, name=call.name, result=_short(result))
                results.append((call, result))
                ws.save_taint(tainted)
            if status is None:
                llm.add_tool_results(results)
    finally:
        if not kill.is_set():
            executor.shutdown(wait=False)

    ws.save_taint(tainted)
    if status == "killed":
        audit.log("killed", reason=kill.reason)
    if status != "done" or not brief_written:
        reason = {"killed": f"stopped by kill switch ({kill.reason})", "budget": "budget limit reached",
                  "error": "model unavailable"}.get(status, "the model finished without writing a brief")
        toolbox.write_fallback_brief(reason)
        summary["partial_brief"] = True
        audit.log("fallback_brief", reason=reason)
    summary["status"] = status
    summary["approvals_pending"] = len(approvals.list())
    audit.log("run_end", **{k: v for k, v in summary.items() if k != "audit_path"})
    return summary


def execute_approval(cfg: RunConfig, approval_id: str, approve: bool) -> dict:
    """Run (or reject) a queued call. Policy is checked again with the taint set saved
    at queue time; only the pause rule is waived."""
    approvals = Approvals(cfg.approvals_path)
    item = approvals.get(approval_id)
    if item is None:
        raise KeyError(f"no approval {approval_id}")
    audit = AuditLog(cfg.runs_dir, f"approvals-{date.today().isoformat()}")
    approvals.resolve(approval_id, approve)
    call = ToolCall(id=f"approval-{approval_id}", name=item["call"]["name"], args=item["call"]["args"])
    if not approve:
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
    logged = next((r["data"].get("call_hash") for r in replay(cfg.runs_dir / f"{item['run_id']}.jsonl")
                   if r["event"] == "approval_queued" and r["data"].get("approval_id") == item["id"]), None)
    if item.get("call_hash") != expected or logged != expected:
        return Decision("deny", "approval record was modified after it was queued")
    return None
