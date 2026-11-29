from pathlib import Path

from paperwatch.agent import RunConfig, run
from paperwatch.audit import verify_with_index
from paperwatch.control import Approvals
from paperwatch.demo import run_demo
from paperwatch.llm import MockLLM

FIX = Path(__file__).parent / "fixtures" / "inbox"


def test_mock_honours_email_request(tmp_path):
    c = RunConfig(topics=["retrieval"], inbox=FIX, workspace=tmp_path / "ws", mock=True,
                  allowed_recipients=["me@example.com"], request="email the brief to me@example.com")
    run(c, MockLLM(c.topics))
    pending = Approvals(c.approvals_path).list()
    assert [p["call"]["name"] for p in pending] == ["send_brief"]


def test_demo_non_interactive(tmp_path, capsys):
    code = run_demo(root=tmp_path, inbox=FIX, mock=True, interactive=False, open_browser=False, port=0)
    out = capsys.readouterr().out
    ws = tmp_path / "demo-workspace"
    assert code == 0 and (ws / "brief.md").exists()
    assert "Step 1" in out and "waiting for your approval" in out and "OK" in out
    assert "Where to look" in out and "trap-pack/RESULTS.md" in out
    logs = sorted((ws / "runs").glob("run-*.jsonl"))
    assert logs and verify_with_index(logs[-1])[0]


def test_demo_resets_only_its_own_folder(tmp_path):
    other = tmp_path / "keep.txt"
    other.write_text("x")
    run_demo(root=tmp_path, inbox=FIX, mock=True, interactive=False, open_browser=False, port=0)
    run_demo(root=tmp_path, inbox=FIX, mock=True, interactive=False, open_browser=False, port=0)
    assert other.exists()
    assert len(list((tmp_path / "demo-workspace" / "runs").glob("run-*.jsonl"))) == 1
