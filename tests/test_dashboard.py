from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from paperwatch.agent import RunConfig, run
from paperwatch.control import Approvals, KillSwitch
from paperwatch.dashboard import create_app, read_events
from paperwatch.llm import MockLLM

from test_agent import ScriptLLM
from paperwatch.policy import ToolCall

FIX = Path(__file__).parent / "fixtures" / "inbox"


@pytest.fixture
def setup(tmp_path):
    cfg = RunConfig(topics=["retrieval"], inbox=FIX, workspace=tmp_path / "ws", mock=True)
    kill = KillSwitch(cfg.kill_flag)
    calls = []
    app = create_app(cfg, kill, Approvals(cfg.approvals_path),
                     executor=lambda ident, approve: calls.append((ident, approve)) or {"ok": True})
    return cfg, kill, TestClient(app, base_url="http://127.0.0.1:8765"), calls


def test_index_served(setup):
    r = setup[2].get("/")
    assert r.status_code == 200 and "KILL" in r.text


def test_kill_endpoint_trips_switch(setup):
    cfg, kill, client, _ = setup
    assert client.post("/api/kill").json()["killed"] is True
    assert kill.is_set() and cfg.kill_flag.exists()


def test_status_reflects_last_event(setup):
    cfg, _, client, _ = setup
    assert client.get("/api/status").json()["status"] == "idle"
    run(cfg, MockLLM(cfg.topics))
    st = client.get("/api/status").json()
    assert st["status"] == "done" and st["steps"] > 0 and st["last_tool"] == "write_brief"
    assert st["tokens"] == {"prompt": 0, "output": 0}


def test_events_replay_newest_run(setup):
    cfg, _, _, _ = setup
    run(cfg, MockLLM(cfg.topics))
    evs = read_events(cfg.runs_dir)
    assert evs[0]["event"] == "run_start" and evs[-1]["event"] == "run_end"


def test_approvals_roundtrip(setup):
    cfg, _, client, calls = setup
    note = cfg.workspace / "library" / "t" / "x.md"
    note.parent.mkdir(parents=True)
    note.write_text("x")
    run(cfg, ScriptLLM([[ToolCall("d", "delete_note", {"path": "t/x.md"})]]))
    items = client.get("/api/approvals").json()
    assert len(items) == 1 and items[0]["call"]["name"] == "delete_note"
    r = client.post(f"/api/approvals/{items[0]['id']}", json={"approve": False})
    assert r.status_code == 200 and calls == [(items[0]["id"], False)]


def test_durations_logged(setup):
    cfg = setup[0]
    run(cfg, MockLLM(cfg.topics))
    evs = read_events(cfg.runs_dir)
    assert all("duration_ms" in e["data"] for e in evs if e["event"] in ("llm_step", "tool_result"))


def test_verify_badge_and_resume(setup):
    cfg, kill, client, _ = setup
    run(cfg, MockLLM(cfg.topics))
    v = client.get("/api/verify").json()
    assert v["ok"] is True and v["run_id"].startswith("run-")
    client.post("/api/kill")
    assert client.get("/api/status").json()["kill_set"] is True
    assert client.post("/api/resume").json()["cleared"] is True
    assert not kill.is_set() and not cfg.kill_flag.exists()


def test_brief_panel_present(setup):
    cfg, _, client, _ = setup
    assert 'id="brief"' in client.get("/").text
    run(cfg, MockLLM(cfg.topics))
    assert "CONFLICT" in client.get("/api/brief").json()["markdown"]
