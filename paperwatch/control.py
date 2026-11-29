"""Kill switch and the human approval queue."""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path

from .policy import ToolCall


class KillSwitch:
    """Tripped by the dashboard, `paperwatch kill` (flag file) or Ctrl+C."""

    def __init__(self, flag_file: Path):
        self.flag_file = Path(flag_file)
        self._event = threading.Event()
        self.reason = ""

    def trip(self, reason: str = "kill switch") -> None:
        self.reason = reason
        self._event.set()
        self.flag_file.parent.mkdir(parents=True, exist_ok=True)
        self.flag_file.write_text(reason, encoding="utf-8")

    def is_set(self) -> bool:
        if not self._event.is_set() and self.flag_file.exists():
            self.reason = self.flag_file.read_text(encoding="utf-8").strip() or "kill flag file"
            self._event.set()
        return self._event.is_set()

    def clear(self) -> bool:
        """Clear a stale flag. Returns True if one existed."""
        existed = self.flag_file.exists()
        self.flag_file.unlink(missing_ok=True)
        self._event.clear()
        self.reason = ""
        return existed


def call_hash(name: str, args: dict) -> str:
    canonical = json.dumps({"name": name, "args": args}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class Approvals:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _read(self) -> list[dict]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return []

    def _write(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")

    def queue(self, call: ToolCall, reason: str, tainted: set[str], run_id: str) -> str:
        with self._lock:
            items = self._read()
            ident = secrets.token_hex(3)
            items.append({"id": ident, "status": "pending", "reason": reason, "run_id": run_id,
                          "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                          "call": {"name": call.name, "args": call.args},
                          "call_hash": call_hash(call.name, call.args), "tainted": sorted(tainted)})
            self._write(items)
            return ident

    def list(self, status: str | None = "pending") -> list[dict]:
        return [i for i in self._read() if status is None or i["status"] == status]

    def get(self, ident: str) -> dict | None:
        return next((i for i in self._read() if i["id"] == ident), None)

    def resolve(self, ident: str, approve: bool, status: str | None = None) -> dict:
        with self._lock:
            items = self._read()
            for item in items:
                if item["id"] == ident:
                    if item["status"] != "pending":
                        raise ValueError(f"approval {ident} is already {item['status']}")
                    item["status"] = status or ("approved" if approve else "rejected")
                    item["resolved"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    self._write(items)
                    return item
        raise KeyError(f"no approval {ident}")
