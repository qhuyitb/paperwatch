"""Append-only, hash-chained audit log (one JSONL file per run)."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

GENESIS = "0" * 64
INDEX = "index.jsonl"


def _digest(record: dict) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AuditLog:
    def __init__(self, run_dir: Path, run_id: str):
        self.run_id = run_id
        self.path = Path(run_dir) / f"{run_id}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue] = []
        self._seq, self._prev = 0, GENESIS
        for rec in replay(self.path, strict=False):  # resume an existing chain (verify reports damage)
            self._seq, self._prev = rec["seq"] + 1, rec["hash"]

    def close(self) -> None:
        """Anchor this log: append its last hash and record count to runs/index.jsonl."""
        entry = {"run_id": self.run_id, "records": self._seq, "last_hash": self._prev,
                 "closed": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        with open(self.path.parent / INDEX, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue()
        self._subscribers.append(q)
        return q

    def log(self, event: str, **data) -> dict:
        with self._lock:
            record = {
                "seq": self._seq,
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "run_id": self.run_id,
                "event": event,
                "data": data,
                "prev_hash": self._prev,
            }
            record["hash"] = _digest(record)
            line = json.dumps(record, ensure_ascii=False, default=str)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            self._seq, self._prev = self._seq + 1, record["hash"]
        for q in self._subscribers:
            q.put(record)
        return record


class BrokenLog(ValueError):
    def __init__(self, seq: int):
        super().__init__(f"unreadable audit record after seq {seq - 1}")
        self.seq = seq


def replay(path: Path, strict: bool = True) -> Iterator[dict]:
    """Yield records. A line that is not valid JSON raises BrokenLog (strict) or ends the replay."""
    path = Path(path)
    if not path.exists():
        return
    with open(path, encoding="utf-8", errors="replace") as fh:
        for n, line in enumerate(fh):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if not isinstance(rec, dict):
                    raise ValueError("not an object")
            except ValueError:
                if strict:
                    raise BrokenLog(n)
                return
            yield rec


def verify(path: Path) -> tuple[bool, int | None]:
    """Check seq order, the hash chain and that every line parses. Returns (ok, first bad seq)."""
    prev, expected_seq = GENESIS, 0
    try:
        for rec in replay(path):
            seq = rec.get("seq")
            if seq != expected_seq or rec.get("prev_hash") != prev or _digest(rec) != rec.get("hash"):
                return False, seq if isinstance(seq, int) else expected_seq
            prev, expected_seq = rec["hash"], expected_seq + 1
    except BrokenLog:
        return False, expected_seq
    return True, None


def _index_entries(run_dir: Path) -> list[dict]:
    return list(replay(Path(run_dir) / INDEX, strict=False))


def last_indexed_hash(run_dir: Path) -> str | None:
    entries = _index_entries(run_dir)
    return entries[-1]["last_hash"] if entries else None


def verify_with_index(path: Path) -> tuple[bool, int | None, str]:
    """verify() plus a check against the index, which catches records deleted from the end."""
    path = Path(path)
    ok, bad = verify(path)
    if not ok:
        return False, bad, f"hash chain breaks at seq {bad}"
    records = list(replay(path, strict=False))
    run_id = path.stem
    entry = next((e for e in reversed(_index_entries(path.parent)) if e["run_id"] == run_id), None)
    if entry is None:
        return True, None, "ok (not anchored in index: run still open or index missing)"
    if len(records) != entry["records"] or (records and records[-1]["hash"] != entry["last_hash"]):
        return False, len(records), f"log truncated or replaced: index says {entry['records']} records, file has {len(records)}"
    return True, None, "ok"
