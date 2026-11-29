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
        for rec in replay(self.path):  # resume an existing chain
            self._seq, self._prev = rec["seq"] + 1, rec["hash"]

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


def replay(path: Path) -> Iterator[dict]:
    path = Path(path)
    if not path.exists():
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line)


def verify(path: Path) -> tuple[bool, int | None]:
    """Check seq order and the hash chain. Returns (ok, first bad seq)."""
    prev, expected_seq = GENESIS, 0
    for rec in replay(path):
        seq = rec.get("seq")
        if seq != expected_seq or rec.get("prev_hash") != prev or _digest(rec) != rec.get("hash"):
            return False, seq if isinstance(seq, int) else expected_seq
        prev, expected_seq = rec["hash"], expected_seq + 1
    return True, None
