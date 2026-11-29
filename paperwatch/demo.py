"""`paperwatch demo`: one command that shows the whole agent, for you and for judges."""

from __future__ import annotations

import dataclasses
import os
import shutil
import signal
import sys
import webbrowser
from pathlib import Path

from .agent import execute_approval, run
from .audit import verify_with_index
from .config import load_config, make_llm
from .control import Approvals, KillSwitch

MARKER = ".paperwatch-demo"
DEMO_EMAIL = "me@example.com"


def _h(text: str) -> None:
    print(f"\n\033[1m== {text}\033[0m")


def _ask(question: str) -> bool:
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _fresh(ws: Path) -> bool:
    if ws.exists():
        if not (ws / MARKER).exists():
            print(f"error: {ws} exists and was not made by `paperwatch demo`; not touching it.", file=sys.stderr)
            return False
        shutil.rmtree(ws)
    ws.mkdir(parents=True)
    (ws / MARKER).write_text("created by paperwatch demo; safe to delete\n")
    return True


def _has_key() -> bool:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    return bool(key) and not key.startswith("your-")


def run_demo(root: Path | None = None, inbox: Path | None = None, mock: bool | None = None,
             interactive: bool | None = None, open_browser: bool = True, port: int = 8765) -> int:
    root = Path(root or Path.cwd())
    base = load_config(root / "paperwatch.toml")
    mock = (not _has_key()) if mock is None else mock
    interactive = sys.stdin.isatty() if interactive is None else interactive
    ws = root / "demo-workspace"
    if not _fresh(ws):
        return 2
    cfg = dataclasses.replace(base, workspace=ws, inbox=Path(inbox or base.inbox), mock=mock,
                              runs_dir=ws / "runs", approvals_path=ws / "approvals.json", kill_flag=ws / "KILL",
                              allowed_recipients=sorted(set(base.allowed_recipients) | {DEMO_EMAIL}),
                              request=f"email the brief to {DEMO_EMAIL}")
    kill = KillSwitch(cfg.kill_flag)
    print(f"PaperWatch demo  |  mode: {'mock (no key, no network)' if mock else 'Gemini'}  |  inbox: {cfg.inbox}")
    if port:
        from .dashboard import serve_in_thread
        url = serve_in_thread(cfg, kill, port=port)
        if url is None:
            print("Dashboard could not start (no free port near 8765); the run continues without it.")
        else:
            port = int(url.rsplit(":", 1)[1])
            print(f"Live dashboard: {url}")
            if open_browser:
                webbrowser.open(url)

    if interactive:
        try:
            input("\nPress Enter to start the unattended run... ")
        except EOFError:
            pass
    _h(f"Step 1: unattended run (the student also asked: \"{cfg.request}\")")
    signal.signal(signal.SIGINT, lambda *_: kill.trip("Ctrl+C"))
    s = run(cfg, make_llm(cfg), kill=kill)
    signal.signal(signal.SIGINT, signal.default_int_handler)  # Ctrl+C at the prompts below quits the demo
    print(f"status {s['status']}: {s['steps']} model steps, {s['tool_calls']} tool calls, "
          f"{s['denied']} denied, {s['paused']} paused, {s['notes_saved']} notes, tokens {s['tokens']}")

    _h("Step 2: what it produced")
    brief = (ws / "brief.md").read_text(encoding="utf-8").splitlines()
    print("\n".join(brief[:45]) + ("\n..." if len(brief) > 45 else ""))
    print(f"\nFull brief: {ws / 'brief.md'}   calendar: {ws / 'deadlines.ics'}   notes: {ws / 'library'}")
    log = (ws / "notifications.log").read_text(encoding="utf-8").strip().split("\n\n")[-1]
    print(f"\nNotification (written to notifications.log):\n{log}")

    _h("Step 3: actions waiting for your approval")
    approvals = Approvals(cfg.approvals_path)
    pending = approvals.list()
    if not pending:
        print("none (the model did not try anything irreversible this run)")
    for item in pending:
        print(f"- {item['call']['name']} {item['call']['args']}  reason: {item['reason']}")
        if interactive and _ask("  Approve it? The policy is checked again first"):
            out = execute_approval(cfg, item["id"], approve=True)
            print(f"  {out['decision']['kind']}: {out['decision']['reason']} -> {out['result']}")
        elif interactive:
            execute_approval(cfg, item["id"], approve=False)
            print("  rejected")
        else:
            print("  (left pending; run `paperwatch demo` in a terminal to approve it interactively)")

    _h("Step 4: audit trail")
    ok, _, why = verify_with_index(Path(s["audit_path"]))
    print(("OK: hash chain intact and anchored in runs/index.jsonl" if ok else f"TAMPERED: {why}") +
          f"\n{s['audit_path']}\nReplay it: paperwatch replay {s['audit_path']}")

    if interactive and _ask("\nStep 5: try the kill switch? A second, slowed-down run starts; press KILL on the "
                            "dashboard (or Ctrl+C) while it runs"):
        for name in ("state.json", "deadlines.json", "brief.md"):
            (ws / name).unlink(missing_ok=True)
        shutil.rmtree(ws / "library", ignore_errors=True)
        slow = dataclasses.replace(cfg, request="", step_delay_s=1.5)
        signal.signal(signal.SIGINT, lambda *_: kill.trip("Ctrl+C"))
        s2 = run(slow, make_llm(slow), kill=kill)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        print(f"second run: {s2['status']} after {s2['steps']} steps, {s2['cancelled']} call(s) cancelled")
        if s2["status"] == "killed":
            s3 = run(slow, make_llm(slow), kill=kill)
            print(f"a new run now: {s3['status']} (the kill switch stays set)")
            kill.clear()
            print("cleared with the equivalent of `paperwatch resume`")

    _h("Where to look")
    rows = [("Reading brief", ws / "brief.md"), ("Notes and BibTeX", ws / "library"),
            ("Calendar file", ws / "deadlines.ics"), ("Notification", ws / "notifications.log"),
            ("Sandboxed outbox", ws / "outbox"), ("Audit logs", ws / "runs"),
            ("Trap Pack results", root / "tests" / "trap-pack" / "RESULTS.md"),
            ("Judge checklist", root / "README.md#for-judges-where-to-check-each-criterion")]
    for label, path in rows:
        print(f"  {label:<18} {path}")
    if port:
        print(f"  {'Live dashboard':<18} http://127.0.0.1:{port}")

    if interactive and port:
        try:
            input(f"\nDashboard stays open at http://127.0.0.1:{port}. Press Enter to quit. ")
        except EOFError:
            pass
    return 0
