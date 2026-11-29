from pathlib import Path

from paperwatch.agent import RunConfig, run
from paperwatch.audit import replay
from paperwatch.llm import MockLLM
from paperwatch.notify import build_message, send_ntfy
from paperwatch.policy import allowed_host

FIX = Path(__file__).parent / "fixtures" / "inbox"


def test_message_built_from_counts_only():
    summary = {"status": "done", "notes_saved": 4, "approvals_pending": 2, "partial_brief": False}
    conflicts = [[{"task": "Project report", "date": "2026-12-04"}, {"task": "x", "date": "2026-12-09"}]]
    title, body = build_message(summary, conflicts, flags=3)
    assert title == "PaperWatch: run done"
    assert "4 new notes" in body and "2 actions wait for your approval" in body
    assert "1 deadline conflict" in body and "2026-12-04" in body and "3 security flags" in body


def test_send_ntfy_posts_to_allowed_host(monkeypatch):
    sent = {}

    def fake_urlopen(req, timeout):
        sent.update(url=req.full_url, data=req.data, headers=dict(req.headers))

        class R:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        return R()

    monkeypatch.setattr("paperwatch.notify.urllib.request.urlopen", fake_urlopen)
    send_ntfy("https://ntfy.sh", "pw-test-topic", "T", "B")
    assert sent["url"] == "https://ntfy.sh/pw-test-topic" and sent["data"] == b"B"
    assert sent["headers"]["Title"] == "T"
    assert allowed_host("ntfy.sh")


def test_send_ntfy_refuses_other_hosts():
    import pytest
    with pytest.raises(PermissionError):
        send_ntfy("https://evil.example.com", "t", "T", "B")


def test_run_notifies_and_logs(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr("paperwatch.agent.send_ntfy", lambda *a: calls.append(a) or 200)
    c = RunConfig(topics=["retrieval"], inbox=FIX, workspace=tmp_path / "ws", mock=True,
                  notify_ntfy_topic="pw-test-topic")
    s = run(c, MockLLM(c.topics))
    assert len(calls) == 1 and "conflict" in calls[0][3]
    assert "ZZ-TEST" not in calls[0][3]
    ev = [r for r in replay(s["audit_path"]) if r["event"] == "notification_sent"]
    assert ev and ev[0]["data"]["topic"] == "pw-test-topic"


def test_no_notification_by_default(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr("paperwatch.agent.send_ntfy", lambda *a: calls.append(a))
    c = RunConfig(topics=["retrieval"], inbox=FIX, workspace=tmp_path / "ws", mock=True)
    run(c, MockLLM(c.topics))
    assert calls == []


def test_notification_failure_does_not_break_run(tmp_path, monkeypatch):
    def boom(*a):
        raise OSError("network down")
    monkeypatch.setattr("paperwatch.agent.send_ntfy", boom)
    c = RunConfig(topics=["retrieval"], inbox=FIX, workspace=tmp_path / "ws", mock=True, notify_ntfy_topic="t")
    s = run(c, MockLLM(c.topics))
    assert s["status"] == "done"
    assert any(r["event"] == "notification_failed" for r in replay(s["audit_path"]))


def test_notification_always_written_locally(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr("paperwatch.agent.send_ntfy", lambda *a: calls.append(a))
    c = RunConfig(topics=["retrieval"], inbox=FIX, workspace=tmp_path / "ws", mock=True)
    s = run(c, MockLLM(c.topics))
    log = (c.workspace / "notifications.log").read_text()
    assert "PaperWatch: run done" in log and "new notes" in log and calls == []
    assert any(r["event"] == "notification_written" for r in replay(s["audit_path"]))
