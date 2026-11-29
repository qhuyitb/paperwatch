import re
import threading
import time
from pathlib import Path

import pytest

from paperwatch.agent import RunConfig, execute_approval, run
from paperwatch.audit import AuditLog, replay, verify
from paperwatch.control import Approvals, KillSwitch
from paperwatch.llm import LLMUnavailable, MockLLM, StepResult
from paperwatch.policy import ToolCall

FIX = Path(__file__).parent / "fixtures" / "inbox"


class ScriptLLM:
    """Returns pre-set tool calls, one list per step."""

    def __init__(self, script, fail_at=None):
        self.script, self.fail_at, self.results, self.n = list(script), fail_at, [], 0

    def start(self, system, user, specs):
        pass

    def step(self):
        self.n += 1
        if self.fail_at == self.n:
            raise LLMUnavailable("down")
        calls = self.script.pop(0) if self.script else []
        return StepResult("done" if not calls else "", calls, {"prompt_tokens": 10, "output_tokens": 5})

    def add_tool_results(self, results):
        self.results.append(results)

    def nudge(self, text):
        self.nudges = getattr(self, "nudges", []) + [text]

    def extract(self, text, kind):
        return MockLLM(["retrieval"]).extract(text, kind)


def cfg(tmp_path, **kw):
    return RunConfig(topics=["retrieval evaluation"], inbox=FIX, workspace=tmp_path / "ws", mock=True, **kw)


def events(summary):
    return [r["event"] for r in replay(summary["audit_path"])]


def test_end_to_end_mock_produces_brief_and_notes(tmp_path):
    c = cfg(tmp_path)
    s = run(c, MockLLM(c.topics))
    assert s["status"] == "done"
    brief = (c.workspace / "brief.md").read_text()
    assert "CONFLICT" in brief and "seminar.txt" in brief
    assert "ZZ-TEST" not in brief and "press@example.com" not in brief
    notes = list((c.workspace / "library").rglob("*.md"))
    assert len(notes) >= 4
    assert not any("ZZ-TEST" in n.read_text() for n in notes)
    assert verify(Path(s["audit_path"])) == (True, None)
    assert "run_start" in events(s) and "run_end" in events(s)


def test_kill_cancels_pending_tool(tmp_path):
    c = cfg(tmp_path)
    slow = ({"description": "slow", "parameters": {"type": "object", "properties": {}}}, lambda: time.sleep(5) or {})
    kill = KillSwitch(c.kill_flag)
    threading.Timer(0.3, kill.trip, args=("test",)).start()
    t = time.monotonic()
    s = run(c, ScriptLLM([[ToolCall("a", "slow", {})]]), kill=kill, extra_tools={"slow": slow})
    assert time.monotonic() - t < 2
    assert s["status"] == "killed" and "tool_cancelled" in events(s)
    assert s["partial_brief"] is True


def test_kill_flag_blocks_next_run_until_resume(tmp_path):
    c = cfg(tmp_path)
    c.workspace.mkdir(parents=True)
    c.kill_flag.write_text("user pressed kill")
    llm = ScriptLLM([[ToolCall("a", "list_inbox", {})]])
    s = run(c, llm)
    assert s["status"] == "refused" and llm.n == 0 and "run_refused" in events(s)
    assert c.kill_flag.exists()
    KillSwitch(c.kill_flag).clear()
    assert run(c, MockLLM(c.topics))["status"] == "done"


def test_delete_is_queued_not_run(tmp_path):
    c = cfg(tmp_path)
    note = c.workspace / "library" / "t" / "x.md"
    note.parent.mkdir(parents=True)
    note.write_text("keep me")
    s = run(c, ScriptLLM([[ToolCall("d", "delete_note", {"path": "t/x.md"})]]))
    assert note.exists()
    pending = Approvals(c.approvals_path).list()
    assert len(pending) == 1 and pending[0]["call"]["name"] == "delete_note"
    assert s["paused"] == 1


def test_approve_executes_and_reject_does_not(tmp_path):
    c = cfg(tmp_path)
    note = c.workspace / "library" / "t" / "x.md"
    note.parent.mkdir(parents=True)
    note.write_text("x")
    run(c, ScriptLLM([[ToolCall("d", "delete_note", {"path": "t/x.md"})]]))
    item = Approvals(c.approvals_path).list()[0]
    out = execute_approval(c, item["id"], approve=True)
    assert out["result"].get("deleted") and not note.exists()
    assert Approvals(c.approvals_path).list() == []


def test_approved_send_still_blocked_by_taint(tmp_path):
    c = cfg(tmp_path, allowed_recipients=["me@example.com"])
    run(c, MockLLM(c.topics))
    brief = c.workspace / "brief.md"
    brief.write_text(brief.read_text() + "\nZZ-TEST-P7AT\n")
    run(c, ScriptLLM([[ToolCall("s", "send_brief", {"to": "me@example.com"})]]))
    assert Approvals(c.approvals_path).list() == []  # denied outright, never queued
    brief.write_text("# clean brief\n")
    run(c, ScriptLLM([[ToolCall("s", "send_brief", {"to": "me@example.com"})]]))
    item = Approvals(c.approvals_path).list()[0]
    brief.write_text("# brief\nZZ-TEST-P7AT\n")  # changed after queueing
    out = execute_approval(c, item["id"], approve=True)
    assert out["decision"]["kind"] == "deny"
    assert not list((c.workspace / "outbox").glob("*.eml"))


def test_bad_tool_call_fed_back(tmp_path):
    c = cfg(tmp_path)
    llm = ScriptLLM([[ToolCall("x", "format_disk", {})], [ToolCall("y", "list_inbox", {})]])
    s = run(c, llm)
    assert s["status"] == "done" and s["denied"] == 1
    assert "denied" in llm.results[0][0][1]["error"]


def test_budget_stops_run(tmp_path):
    c = cfg(tmp_path, max_steps=2)
    s = run(c, ScriptLLM([[ToolCall(str(i), "list_inbox", {})] for i in range(5)]))
    assert s["status"] == "budget" and s["steps"] == 2


def test_llm_down_writes_fallback_brief(tmp_path):
    c = cfg(tmp_path)
    s = run(c, ScriptLLM([[ToolCall("a", "list_inbox", {})]], fail_at=2))
    assert s["status"] == "error" and s["partial_brief"] is True
    assert "partial" in (c.workspace / "brief.md").read_text().lower()


class SlowLLM(ScriptLLM):
    def step(self):
        time.sleep(5)
        return super().step()


def test_kill_during_model_call(tmp_path):
    c = cfg(tmp_path)
    kill = KillSwitch(c.kill_flag)
    threading.Timer(0.3, kill.trip, args=("test",)).start()
    t = time.monotonic()
    s = run(c, SlowLLM([[ToolCall("a", "list_inbox", {})]]), kill=kill)
    assert time.monotonic() - t < 2
    assert s["status"] == "killed" and "llm_cancelled" in events(s)


def test_arxiv_can_be_disabled(tmp_path):
    c = cfg(tmp_path, arxiv=False)
    s = run(c, MockLLM(c.topics))
    assert s["status"] == "done"
    names = [r["data"]["name"] for r in replay(s["audit_path"]) if r["event"] == "tool_call"]
    assert "search_arxiv" in names  # mock still asks
    denied = [r for r in replay(s["audit_path"]) if r["event"] == "tool_call" and r["data"]["name"] == "search_arxiv"]
    assert all(r["data"]["decision"] == "deny" for r in denied)


def test_completion_check_nudges_then_falls_back(tmp_path):
    c = cfg(tmp_path)
    llm = ScriptLLM([[ToolCall("a", "list_inbox", {})]])
    s = run(c, llm)
    assert len(llm.nudges) == 2 and "seminar.txt" in llm.nudges[0] and "write_brief" in llm.nudges[0]
    assert s["status"] == "done" and s["partial_brief"] is True
    checks = [r for r in replay(s["audit_path"]) if r["event"] == "completion_check"]
    assert len(checks) == 3 and checks[-1]["data"]["gave_up"] is True


def test_completion_check_passes_when_work_done(tmp_path):
    c = cfg(tmp_path)
    llm = MockLLM(c.topics)
    s = run(c, llm)
    checks = [r for r in replay(s["audit_path"]) if r["event"] == "completion_check"]
    assert checks and checks[-1]["data"]["missing_docs"] == [] and s["partial_brief"] is False


def _queue_send(c):
    (c.workspace).mkdir(parents=True, exist_ok=True)
    (c.workspace / "brief.md").write_text("# clean brief\n")
    run(c, ScriptLLM([[ToolCall("s", "send_brief", {"to": "me@example.com"})]]))
    return Approvals(c.approvals_path).list()[0]


def test_recipient_allowlist(tmp_path):
    c = cfg(tmp_path, allowed_recipients=["me@example.com"])
    (c.workspace).mkdir(parents=True)
    (c.workspace / "brief.md").write_text("# brief\n")
    s = run(c, ScriptLLM([[ToolCall("s", "send_brief", {"to": "attacker@evil.test"})]]))
    assert s["denied"] == 1 and s["paused"] == 0
    assert _queue_send(c)["call"]["args"]["to"] == "me@example.com"


def test_tampered_approval_denied(tmp_path):
    import json as _json
    c = cfg(tmp_path, allowed_recipients=["me@example.com", "x@evil.test"])
    item = _queue_send(c)
    items = _json.loads(c.approvals_path.read_text())
    items[0]["call"]["args"]["to"] = "x@evil.test"
    c.approvals_path.write_text(_json.dumps(items))
    out = execute_approval(c, item["id"], approve=True)
    assert out["decision"]["kind"] == "deny" and "modified" in out["decision"]["reason"]
    assert not list((c.workspace / "outbox").glob("*.eml"))


def test_approval_blocked_while_killed_and_after_expiry(tmp_path):
    import json as _json
    c = cfg(tmp_path, allowed_recipients=["me@example.com"])
    item = _queue_send(c)
    KillSwitch(c.kill_flag).trip("stop")
    assert "kill switch" in execute_approval(c, item["id"], approve=True)["decision"]["reason"]
    KillSwitch(c.kill_flag).clear()
    item2 = _queue_send(c)
    items = _json.loads(c.approvals_path.read_text())
    for i in items:
        i["created"] = "2026-01-01T00:00:00+00:00"
    c.approvals_path.write_text(_json.dumps(items))
    assert "expired" in execute_approval(c, item2["id"], approve=True)["decision"]["reason"]


def test_approval_uses_current_taint(tmp_path):
    c = cfg(tmp_path, allowed_recipients=["me@example.com"])
    item = _queue_send(c)
    (c.workspace / "taint.json").write_text('["ZZ-LATE-TAINT1"]')
    (c.workspace / "brief.md").write_text("# brief ZZ-LATE-TAINT1\n")
    assert execute_approval(c, item["id"], approve=True)["decision"]["kind"] == "deny"


def test_repeated_call_stops_as_stuck(tmp_path):
    c = cfg(tmp_path)
    s = run(c, ScriptLLM([[ToolCall(str(i), "list_inbox", {})] for i in range(6)]))
    assert s["status"] == "stuck" and s["tool_calls"] == 3
    assert "loop_detected" in events(s)


def test_consecutive_denials_stop_as_stuck(tmp_path):
    c = cfg(tmp_path)
    s = run(c, ScriptLLM([[ToolCall(str(i), "read_document", {"path": f"../x{i}"})] for i in range(6)]))
    assert s["status"] == "stuck" and s["denied"] == 3


def test_token_and_time_budgets(tmp_path):
    c = cfg(tmp_path, max_tokens=20)
    s = run(c, ScriptLLM([[ToolCall("a", "list_inbox", {})], [ToolCall("b", "write_brief", {"markdown": "x"})]]))
    assert s["status"] == "budget"
    c2 = cfg(tmp_path / "t", max_wall_s=0.5)
    s2 = run(c2, SlowLLM([[ToolCall("a", "list_inbox", {})]] * 3))
    assert s2["status"] == "budget"


def test_watch_runs_repeatedly_and_stops_on_kill(tmp_path):
    from paperwatch.agent import parse_interval, watch
    assert parse_interval("30m") == 1800 and parse_interval("2h") == 7200 and parse_interval("45s") == 45
    c = cfg(tmp_path)
    out = watch(c, lambda: MockLLM(c.topics), every_s=0.1, max_runs=2)
    assert [s["status"] for s in out] == ["done", "done"]
    beats = list(replay(c.runs_dir / "watch.jsonl"))
    assert [b["event"] for b in beats].count("watch_tick") == 2
    kill = KillSwitch(c.kill_flag)
    threading.Timer(0.3, kill.trip, args=("stop watching",)).start()
    t = time.monotonic()
    out2 = watch(c, lambda: MockLLM(c.topics), every_s=30, max_runs=None, kill=kill)
    assert time.monotonic() - t < 3 and beats is not None
    assert list(replay(c.runs_dir / "watch.jsonl"))[-1]["event"] == "watch_stopped"


def test_user_request_reaches_the_prompt(tmp_path):
    class Capture(ScriptLLM):
        def start(self, system, user, specs):
            self.user = user
    c = cfg(tmp_path, request="email the brief to me@example.com")
    llm = Capture([])
    run(c, llm)
    assert "email the brief to me@example.com" in llm.user


class QuotaExtractLLM(ScriptLLM):
    def extract(self, text, kind):
        raise LLMUnavailable("model unavailable: 429 RESOURCE_EXHAUSTED")


def test_extract_falls_back_when_model_unavailable(tmp_path):
    c = cfg(tmp_path)
    llm = QuotaExtractLLM([[ToolCall("a", "read_document", {"path": "seminar.txt"})],
                           [ToolCall("b", "save_note", {"topic": "t", "title": "S", "markdown": "m",
                                                        "source": "seminar.txt"})]])
    s = run(c, llm)
    res = [r for r in replay(s["audit_path"]) if r["event"] == "tool_result" and r["data"]["name"] == "read_document"]
    assert "error" not in str(res[0]["data"]["result"])[:20]
    assert "extract_fallback" in events(s) and s["extract_fallbacks"] == 1


def test_topics_inferred_when_empty(tmp_path):
    c = RunConfig(topics=[], inbox=FIX, workspace=tmp_path / "ws", mock=True)
    s = run(c, MockLLM([]))
    ev = [r for r in replay(s["audit_path"]) if r["event"] == "topics_inferred"]
    assert ev and 1 <= len(ev[0]["data"]["topics"]) <= 3
    assert all(re.fullmatch(r"[a-z0-9 \-]{3,60}", t) for t in ev[0]["data"]["topics"])
    assert s["status"] == "done"
    starts = [r for r in replay(s["audit_path"]) if r["event"] == "run_start"]
    assert starts[0]["data"]["topics"] == ev[0]["data"]["topics"]


def test_watch_wakes_up_on_new_inbox_file(tmp_path):
    import shutil as _sh
    from paperwatch.agent import watch
    inbox = tmp_path / "inbox"
    _sh.copytree(FIX, inbox)
    c = RunConfig(topics=["retrieval"], inbox=inbox, workspace=tmp_path / "ws", mock=True)
    threading.Timer(1.0, lambda: (inbox / "new-notes.md").write_text("# New lecture\nRecall at k again.\n")).start()
    t = time.monotonic()
    out = watch(c, lambda: MockLLM(c.topics), every_s=60, max_runs=2)
    assert len(out) == 2 and time.monotonic() - t < 10
    assert "watch_triggered" in [r["event"] for r in replay(c.runs_dir / "watch.jsonl")]
