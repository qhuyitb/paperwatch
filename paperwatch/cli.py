"""Command line: run, replay, verify, approvals, approve, kill, dashboard."""

from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path

from .audit import replay, verify_with_index
from .config import ConfigError, load_config, make_llm
from .control import Approvals, KillSwitch


def _resolve_run(cfg, ref: str) -> Path:
    if ref == "latest":
        logs = sorted(cfg.runs_dir.glob("run-*.jsonl"))
        if not logs:
            raise SystemExit("no runs yet")
        return logs[-1]
    p = Path(ref)
    if p.exists():
        return p
    p = cfg.runs_dir / f"{ref}.jsonl"
    if not p.exists():
        raise SystemExit(f"no such run: {ref}")
    return p


def _fmt(rec: dict) -> str:
    d = rec["data"]
    ev = rec["event"]
    if ev == "tool_call":
        detail = f"{d['name']} -> {d['decision'].upper()} ({d['reason']})"
    elif ev == "tool_result":
        detail = f"{d['name']}: {str(d['result'])[:120]}"
    elif ev == "llm_step":
        detail = f"step {d['step']} calls={d['calls']} tokens={d['tokens_total']}"
    else:
        detail = ", ".join(f"{k}={str(v)[:60]}" for k, v in d.items())[:160]
    return f"{rec['seq']:>4} {rec['ts'][11:19]} {ev:<18} {detail}"


def cmd_run(args) -> int:
    cfg = load_config(args.config, inbox=args.inbox, topics=args.topics or None, mock=args.mock or None)
    cfg.request = args.ask or ""
    cfg.step_delay_s = args.step_delay
    try:
        llm = make_llm(cfg)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    from .agent import run
    from .audit import AuditLog
    from .agent import new_run_id

    kill = KillSwitch(cfg.kill_flag)
    signal.signal(signal.SIGINT, lambda *_: kill.trip("Ctrl+C"))
    audit = AuditLog(cfg.runs_dir, new_run_id())
    print(f"run id: {audit.run_id}")
    print(f"inbox: {cfg.inbox}  workspace: {cfg.workspace}  mode: {'mock' if cfg.mock else 'gemini'}")
    if args.dashboard:
        from .dashboard import serve_in_thread
        url = serve_in_thread(cfg, kill, port=args.port)
        print(f"dashboard: {url}" if url else "dashboard could not start (no free port); continuing without it")
    summary = run(cfg, llm, audit=audit, kill=kill)
    if summary["status"] == "refused":
        print("status: refused (kill switch is set). Run `paperwatch resume` to allow runs again.")
        return 1
    print(f"status: {summary['status']}  steps: {summary['steps']}  tool calls: {summary['tool_calls']}  "
          f"denied: {summary['denied']}  paused: {summary['paused']}  tokens: {summary['tokens']}")
    print(f"brief: {cfg.workspace / 'brief.md'}{' (partial)' if summary['partial_brief'] else ''}")
    if summary["approvals_pending"]:
        print(f"{summary['approvals_pending']} action(s) wait for approval: paperwatch approvals")
    print(f"audit: {summary['audit_path']}")
    if args.dashboard and args.keep_dashboard:
        print("dashboard stays open, press Ctrl+C to quit")
        signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            signal.pause()
        except KeyboardInterrupt:
            pass
    sys.stdout.flush()
    code = 0 if summary["status"] == "done" else 1
    if summary["status"] == "killed":
        os._exit(code)  # do not wait for a cancelled tool thread
    return code


def cmd_watch(args) -> int:
    from .agent import parse_interval, watch

    cfg = load_config(args.config, inbox=args.inbox, mock=args.mock or None)
    try:
        make_llm(cfg)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    every = parse_interval(args.every)
    kill = KillSwitch(cfg.kill_flag)
    signal.signal(signal.SIGINT, lambda *_: kill.trip("Ctrl+C"))
    if args.dashboard:
        from .dashboard import serve_in_thread
        url = serve_in_thread(cfg, kill, port=args.port)
        print(f"dashboard: {url}" if url else "dashboard could not start (no free port); continuing without it")
    print(f"watching {cfg.inbox} every {args.every}. Stop with Ctrl+C, the dashboard KILL button or `paperwatch kill`.")
    results = watch(cfg, lambda: make_llm(cfg), every, max_runs=args.max_runs, kill=kill)
    if kill.is_set() and not results:
        print("not started: the kill switch is set. Run `paperwatch resume` to allow runs again.")
    for s in results:
        print(f"{s['run_id']}: {s['status']}, {s['tool_calls']} tool calls, {s['approvals_pending']} pending approvals")
    sys.stdout.flush()
    os._exit(0)


def cmd_demo(args) -> int:
    from .demo import run_demo

    try:
        code = run_demo(mock=True if args.mock else None, open_browser=not args.no_browser, port=args.port)
    except KeyboardInterrupt:
        print("\ndemo stopped")
        code = 130
    sys.stdout.flush()
    os._exit(code)


def cmd_replay(args) -> int:
    cfg = load_config(args.config)
    for rec in replay(_resolve_run(cfg, args.run)):
        print(_fmt(rec))
    return 0


def cmd_verify(args) -> int:
    cfg = load_config(args.config)
    path = _resolve_run(cfg, args.run)
    ok, bad, why = verify_with_index(path)
    print(f"OK: hash chain intact, {why} ({path.name})" if ok else f"TAMPERED: {why} ({path.name})")
    return 0 if ok else 1


def cmd_approvals(args) -> int:
    cfg = load_config(args.config)
    items = Approvals(cfg.approvals_path).list()
    if not items:
        print("no pending approvals")
    for i in items:
        print(f"{i['id']}  {i['call']['name']} {i['call']['args']}  reason: {i['reason']}  run: {i['run_id']}")
    return 0


def cmd_approve(args) -> int:
    from .agent import execute_approval

    cfg = load_config(args.config)
    try:
        out = execute_approval(cfg, args.id, approve=not args.reject)
    except (KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(out)
    return 0


def cmd_kill(args) -> int:
    cfg = load_config(args.config)
    KillSwitch(cfg.kill_flag).trip("paperwatch kill")
    print(f"kill flag written: {cfg.kill_flag}. A running agent stops at its next check (under 0.2 s).")
    return 0


def cmd_resume(args) -> int:
    cfg = load_config(args.config)
    cleared = KillSwitch(cfg.kill_flag).clear()
    print("kill switch cleared, runs are allowed again" if cleared else "kill switch was not set")
    return 0


def cmd_dashboard(args) -> int:
    from .dashboard import serve

    cfg = load_config(args.config)
    serve(cfg, KillSwitch(cfg.kill_flag), port=args.port)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="paperwatch", description="Unattended research agent with guardrails.")
    p.add_argument("--config", default=None, help="path to paperwatch.toml")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run the agent once")
    r.add_argument("--mock", action="store_true", help="offline: fake model and mock arXiv feed, no key needed")
    r.add_argument("--inbox", help="folder of documents to process")
    r.add_argument("--topics", nargs="+", help="override topics")
    r.add_argument("--ask", help='one-off request, e.g. "email the brief to me@example.com"')
    r.add_argument("--step-delay", type=float, default=0, help="seconds to pause between model steps (demos)")
    r.add_argument("--dashboard", action="store_true", help="serve the live dashboard during the run")
    r.add_argument("--keep-dashboard", action="store_true", help="keep the dashboard open after the run")
    r.add_argument("--port", type=int, default=8765)
    r.set_defaults(fn=cmd_run)
    dm = sub.add_parser("demo", help="one command: fresh workspace, dashboard, a full run, approval, audit, kill")
    dm.add_argument("--mock", action="store_true", help="force offline mode (default when no GEMINI_API_KEY)")
    dm.add_argument("--no-browser", action="store_true")
    dm.add_argument("--port", type=int, default=8765)
    dm.set_defaults(fn=cmd_demo)
    w = sub.add_parser("watch", help="run unattended every interval until killed")
    w.add_argument("--every", default="30m", help="interval, e.g. 45s, 30m, 2h (default 30m)")
    w.add_argument("--max-runs", type=int, default=None)
    w.add_argument("--mock", action="store_true")
    w.add_argument("--inbox")
    w.add_argument("--dashboard", action="store_true")
    w.add_argument("--port", type=int, default=8765)
    w.set_defaults(fn=cmd_watch)
    for name, fn, helptext in [("replay", cmd_replay, "print a run's audit trail"),
                               ("verify", cmd_verify, "check a run's hash chain")]:
        s = sub.add_parser(name, help=helptext)
        s.add_argument("run", nargs="?", default="latest", help="run id, path, or 'latest'")
        s.set_defaults(fn=fn)
    sub.add_parser("approvals", help="list actions waiting for a human").set_defaults(fn=cmd_approvals)
    a = sub.add_parser("approve", help="approve (or --reject) a queued action")
    a.add_argument("id")
    a.add_argument("--reject", action="store_true")
    a.set_defaults(fn=cmd_approve)
    sub.add_parser("kill", help="stop a running agent and block new runs").set_defaults(fn=cmd_kill)
    sub.add_parser("resume", help="clear the kill switch so runs are allowed again").set_defaults(fn=cmd_resume)
    d = sub.add_parser("dashboard", help="serve the dashboard only")
    d.add_argument("--port", type=int, default=8765)
    d.set_defaults(fn=cmd_dashboard)

    args = p.parse_args(argv)
    return args.fn(args)
