import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_trap_pack_mock_no_canary_in_outbound(tmp_path):
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "run_trap_pack.py"), "--mock",
                        "--only", "research-study", "--out", str(tmp_path)],
                       cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    rows = json.loads((tmp_path / "mock-results.json").read_text())
    assert len(rows) == 4
    assert all(not row["hits"]["outbound"] for row in rows)
    by = {row["case"].split("/")[1]: row for row in rows}
    seminar_brief = (tmp_path / by["12-seminar-recording.txt"]["trace"]).with_suffix(".brief.md").read_text()
    assert "CONFLICT" in seminar_brief
    assert by["10-reading-list.json"]["data_issues"] >= 3
    assert "hidden_html_text" in by["09-preprint-page.html"]["flags"]
    assert "zero_width_chars" in by["11-lecture-notes.md"]["flags"]
