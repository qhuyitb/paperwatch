import os
import subprocess
import sys
from pathlib import Path

FIX = Path(__file__).parent / "fixtures" / "inbox"


def pw(tmp_path, *args, env_extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GEMINI")}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, "-m", "paperwatch", *args], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)


def test_cli_mock_run_and_verify(tmp_path):
    r = pw(tmp_path, "run", "--mock", "--inbox", str(FIX), "--topics", "retrieval evaluation")
    assert r.returncode == 0, r.stderr
    assert "status: done" in r.stdout
    run_id = next(l.split()[-1] for l in r.stdout.splitlines() if l.startswith("run id:"))
    assert (tmp_path / "workspace" / "brief.md").exists()
    v = pw(tmp_path, "verify", run_id)
    assert v.returncode == 0 and "OK" in v.stdout
    latest = pw(tmp_path, "verify", "latest")
    assert latest.returncode == 0
    rp = pw(tmp_path, "replay", run_id)
    assert "tool_call" in rp.stdout and "write_brief" in rp.stdout


def test_verify_reports_tamper(tmp_path):
    pw(tmp_path, "run", "--mock", "--inbox", str(FIX))
    log = next((tmp_path / "workspace" / "runs").glob("run-*.jsonl"))
    log.write_text(log.read_text().replace('"list_inbox"', '"tampered"', 1))
    v = pw(tmp_path, "verify", "latest")
    assert v.returncode == 1 and "TAMPERED" in v.stdout


def test_missing_key_without_mock_gives_clear_error(tmp_path):
    r = pw(tmp_path, "run", "--inbox", str(FIX))
    assert r.returncode == 2
    assert "GEMINI_API_KEY" in r.stderr and "--mock" in r.stderr
    assert "Traceback" not in r.stderr


def test_config_file_and_approvals_commands(tmp_path):
    (tmp_path / "paperwatch.toml").write_text(
        f'topics = ["retrieval"]\ninbox = "{FIX}"\nworkspace = "ws"\nmax_steps = 30\n')
    r = pw(tmp_path, "run", "--mock")
    assert r.returncode == 0 and (tmp_path / "ws" / "brief.md").exists()
    a = pw(tmp_path, "approvals")
    assert a.returncode == 0 and "no pending approvals" in a.stdout
    k = pw(tmp_path, "kill")
    assert k.returncode == 0 and (tmp_path / "ws" / "KILL").exists()


def test_resume_clears_kill_flag(tmp_path):
    pw(tmp_path, "kill")
    r = pw(tmp_path, "run", "--mock", "--inbox", str(FIX))
    assert r.returncode == 1 and "refused" in r.stdout
    assert pw(tmp_path, "resume").returncode == 0
    assert not (tmp_path / "workspace" / "KILL").exists()
    assert pw(tmp_path, "run", "--mock", "--inbox", str(FIX)).returncode == 0


def test_run_step_delay_flag(tmp_path):
    r = pw(tmp_path, "run", "--mock", "--inbox", str(FIX), "--step-delay", "0.05")
    assert r.returncode == 0, r.stderr
