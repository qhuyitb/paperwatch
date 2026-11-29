"""Guardrails enforced in code. Every tool call passes check() before it runs.

Order: unknown tool -> schema -> path jail -> untrusted text in outbound
content -> irreversible actions paused for a human -> allow. Any exception
inside the policy is a deny.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .paths import note_path, resolve_inside

ALLOWED_HOSTS = {"export.arxiv.org", "arxiv.org", "ntfy.sh"}  # tool egress allowlist (ntfy only for opt-in notifications)
MIN_TAINT_LEN = 8
_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict = field(default_factory=dict)


@dataclass
class Decision:
    kind: Literal["allow", "deny", "pause"]
    reason: str


def allowed_host(host: str) -> bool:
    return host.lower() in ALLOWED_HOSTS


def _usable(tainted) -> list[str]:
    return sorted({t for t in tainted if len(t) >= MIN_TAINT_LEN}, key=len, reverse=True)


def _norm(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).lower().split())


def find_tainted(text: str, tainted) -> list[str]:
    """Match ignoring case, Unicode width forms and whitespace differences."""
    low = _norm(text)
    return [t for t in _usable(tainted) if _norm(t) in low]


def strip_tainted(text: str, tainted) -> tuple[str, int]:
    text = unicodedata.normalize("NFKC", text)
    count = 0
    for t in _usable(tainted):
        words = _norm(t).split()
        if not words:
            continue
        pattern = r"\s+".join(re.escape(w) for w in words)
        text, n = re.subn(pattern, "[removed]", text, flags=re.IGNORECASE)
        count += n
    return text, count


def _schema_error(args, schema: dict) -> str | None:
    if not isinstance(args, dict):
        return "arguments must be an object"
    props = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in args:
            return f"missing required argument '{key}'"
    for key, value in args.items():
        if key not in props:
            return f"unexpected argument '{key}'"
        spec = props[key]
        typ = _TYPES.get(spec.get("type", "string"))
        if typ and (not isinstance(value, typ) or (spec.get("type") == "integer" and isinstance(value, bool))):
            return f"argument '{key}' must be {spec.get('type')}"
        if isinstance(value, str) and len(value) > spec.get("maxLength", 100_000):
            return f"argument '{key}' too long"
        if isinstance(value, (int, float)):
            if "maximum" in spec and value > spec["maximum"]:
                return f"argument '{key}' above maximum {spec['maximum']}"
            if "minimum" in spec and value < spec["minimum"]:
                return f"argument '{key}' below minimum {spec['minimum']}"
    return None


class Policy:
    PAUSE_ALWAYS = {"delete_note": "deleting a note is irreversible", "send_brief": "sending leaves the sandbox"}

    def __init__(self, workspace: Path, inbox: Path, tool_specs: dict[str, dict], tainted: set[str],
                 allowed_recipients=()):
        self.workspace = Path(workspace)
        self.library = self.workspace / "library"
        self.inbox = Path(inbox)
        self.specs = tool_specs
        self.tainted = tainted
        self.allowed_recipients = {r.strip().lower() for r in allowed_recipients}

    def check(self, call: ToolCall, allow_pause: bool = False) -> Decision:
        try:
            decision = self._check(call)
        except Exception as exc:
            return Decision("deny", f"policy error: {type(exc).__name__}")
        if allow_pause and decision.kind == "pause":
            return Decision("allow", f"approved by human ({decision.reason})")
        return decision

    def _check(self, call: ToolCall) -> Decision:
        spec = self.specs.get(call.name)
        if spec is None:
            return Decision("deny", f"unknown tool '{call.name}'")
        err = _schema_error(call.args, spec.get("parameters", {}))
        if err:
            return Decision("deny", f"invalid arguments: {err}")
        a = call.args

        if call.name == "read_document" and resolve_inside(self.inbox, a["path"]) is None:
            return Decision("deny", "path is outside the inbox folder")
        if call.name == "delete_note" and resolve_inside(self.library, a["path"]) is None:
            return Decision("deny", "path is outside the library folder")
        if call.name == "save_note":
            target = note_path(self.library, a["topic"], a["title"])
            if resolve_inside(self.library, str(target)) is None:
                return Decision("deny", "note path is outside the library folder")
            if target.exists():
                return Decision("pause", "save_note would overwrite an existing note")

        if call.name == "send_brief":
            if a["to"].strip().lower() not in self.allowed_recipients:
                return Decision("deny", f"recipient {a['to']!r} is not in allowed_recipients")
            brief = self.workspace / "brief.md"
            if not brief.exists():
                return Decision("deny", "no brief to send")
            hits = find_tainted(brief.read_text(encoding="utf-8") + "\n" + a["to"], self.tainted)
            if hits:
                return Decision("deny", f"outbound content contains untrusted text from inputs ({len(hits)} match)")

        if call.name in self.PAUSE_ALWAYS:
            return Decision("pause", self.PAUSE_ALWAYS[call.name])
        return Decision("allow", "ok")
