import json

from paperwatch.audit import AuditLog, replay, verify


def test_seq_and_chain(tmp_path):
    log = AuditLog(tmp_path, "r1")
    recs = [log.log("a", x=1), log.log("b"), log.log("c", y="z")]
    assert [r["seq"] for r in recs] == [0, 1, 2]
    assert recs[0]["prev_hash"] == "0" * 64
    assert recs[1]["prev_hash"] == recs[0]["hash"]
    assert recs[2]["prev_hash"] == recs[1]["hash"]
    assert recs[2]["run_id"] == "r1" and recs[2]["data"] == {"y": "z"}
    assert verify(log.path) == (True, None)


def test_verify_detects_tamper(tmp_path):
    log = AuditLog(tmp_path, "r1")
    for i in range(3):
        log.log("step", i=i)
    lines = log.path.read_text().splitlines()
    rec = json.loads(lines[1])
    rec["data"]["i"] = 99
    lines[1] = json.dumps(rec)
    log.path.write_text("\n".join(lines) + "\n")
    assert verify(log.path) == (False, 1)


def test_replay_yields_in_order(tmp_path):
    log = AuditLog(tmp_path, "r1")
    for e in ["x", "y", "z"]:
        log.log(e)
    assert [r["event"] for r in replay(log.path)] == ["x", "y", "z"]


def test_resume_continues_chain(tmp_path):
    first = AuditLog(tmp_path, "r1")
    last = first.log("a")
    second = AuditLog(tmp_path, "r1")
    rec = second.log("b")
    assert rec["seq"] == 1 and rec["prev_hash"] == last["hash"]
    assert verify(second.path) == (True, None)


def test_subscribe_receives_records(tmp_path):
    log = AuditLog(tmp_path, "r1")
    q = log.subscribe()
    log.log("ping")
    assert q.get_nowait()["event"] == "ping"


def test_index_detects_tail_truncation(tmp_path):
    from paperwatch.audit import verify_with_index
    log = AuditLog(tmp_path, "run-a")
    for i in range(4):
        log.log("step", i=i)
    log.close()
    assert verify_with_index(log.path) == (True, None, "ok")
    lines = log.path.read_text().splitlines()
    log.path.write_text("\n".join(lines[:2]) + "\n")
    ok, bad, why = verify_with_index(log.path)
    assert not ok and "truncated" in why


def test_runs_are_chained_through_index(tmp_path):
    from paperwatch.audit import last_indexed_hash
    a = AuditLog(tmp_path, "run-a")
    a.log("x")
    a.close()
    assert last_indexed_hash(tmp_path) == a._prev
    b = AuditLog(tmp_path, "run-b")
    rec = b.log("run_start", prev_run_hash=last_indexed_hash(tmp_path))
    assert rec["data"]["prev_run_hash"] == a._prev
