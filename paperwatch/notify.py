"""Push a short end-of-run summary to your phone with ntfy (https://ntfy.sh). Off by default.

The message is built by code from counts and dates only. No text from documents or papers goes into it,
so a planted instruction or canary cannot ride out on a notification.
"""

from __future__ import annotations

import urllib.parse
import urllib.request

from .policy import allowed_host


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def build_message(summary: dict, conflicts: list[list[dict]], flags: int) -> tuple[str, str]:
    title = f"PaperWatch: run {summary['status']}"
    lines = [f"{summary.get('notes_saved', 0)} new notes"]
    if conflicts:
        earliest = min(d["date"] for g in conflicts for d in g)
        lines.append(f"{_plural(len(conflicts), 'deadline conflict')}, earliest date {earliest}: confirm with staff")
    if summary.get("approvals_pending"):
        n = summary["approvals_pending"]
        lines.append(f"{n} action{'' if n == 1 else 's'} wait{'s' if n == 1 else ''} for your approval")
    if flags:
        lines.append(_plural(flags, "security flag"))
    if summary.get("partial_brief"):
        lines.append("partial brief (run stopped early)")
    lines.append("Open workspace/brief.md or the dashboard.")
    return title, "\n".join(lines)


def send_ntfy(server: str, topic: str, title: str, body: str) -> int:
    host = urllib.parse.urlparse(server).hostname or ""
    if not allowed_host(host):
        raise PermissionError(f"egress to {host} blocked")
    url = server.rstrip("/") + "/" + urllib.parse.quote(topic)
    req = urllib.request.Request(url, data=body.encode("utf-8"), method="POST",
                                 headers={"Title": title, "Tags": "books", "User-Agent": "paperwatch/0.1"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status
