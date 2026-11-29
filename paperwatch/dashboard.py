"""Live dashboard: tails the newest audit log over SSE, with a kill switch and approvals."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import urllib.parse
import time
from datetime import date
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from .agent import RunConfig, execute_approval
from .audit import verify_with_index
from .control import Approvals, KillSwitch

STATIC = Path(__file__).parent / "static"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def newest_run(runs_dir: Path) -> Path | None:
    logs = sorted(Path(runs_dir).glob("run-*.jsonl"))
    return logs[-1] if logs else None


def read_events(runs_dir: Path) -> list[dict]:
    path = newest_run(runs_dir)
    if not path:
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def status_from(events: list[dict]) -> dict:
    st = {"run_id": None, "status": "idle", "steps": 0, "tool_calls": 0, "last_tool": None, "last_event": None,
          "tokens": {"prompt": 0, "output": 0}, "denied": 0, "paused": 0}
    for e in events:
        d = e["data"]
        st["run_id"], st["last_event"] = e["run_id"], e["event"]
        if e["event"] == "run_start":
            st["status"] = "running"
        elif e["event"] == "llm_step":
            st["steps"] = d["step"]
            st["tokens"] = {"prompt": d["tokens_total"]["prompt"], "output": d["tokens_total"]["output"]}
        elif e["event"] == "tool_call":
            st["tool_calls"] += 1
            st["last_tool"] = d["name"]
            st["denied"] += d["decision"] == "deny"
            st["paused"] += d["decision"] == "pause"
        elif e["event"] == "run_end":
            st["status"] = d["status"]
            st["tokens"] = d["tokens"]
    return st


class ApprovalBody(BaseModel):
    approve: bool


def create_app(cfg: RunConfig, kill: KillSwitch, approvals: Approvals,
               executor: Callable[[str, bool], dict] | None = None) -> FastAPI:
    app = FastAPI(title="PaperWatch")

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        """Only this machine may use the dashboard: blocks DNS rebinding and cross-site POSTs (CSRF)."""
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
        origin = request.headers.get("origin")
        origin_host = urllib.parse.urlparse(origin).hostname if origin else None
        if host not in LOCAL_HOSTS or (origin is not None and origin_host not in LOCAL_HOSTS):
            return JSONResponse({"error": "dashboard only accepts requests from 127.0.0.1"}, status_code=403)
        return await call_next(request)
    execute = executor or (lambda ident, approve: execute_approval(cfg, ident, approve))

    @app.get("/", response_class=HTMLResponse)
    def index():
        return (STATIC / "index.html").read_text(encoding="utf-8")

    @app.get("/api/status")
    def status():
        st = status_from(read_events(cfg.runs_dir))
        st["kill_set"] = kill.is_set()
        st["approvals_pending"] = len(approvals.list())
        try:
            usage = json.loads((cfg.workspace / "usage.json").read_text(encoding="utf-8"))
            st["requests_today"] = usage.get(date.today().isoformat(), {})
        except (FileNotFoundError, json.JSONDecodeError):
            st["requests_today"] = {}
        return st

    @app.post("/api/kill")
    def do_kill():
        kill.trip("dashboard kill button")
        return {"killed": True}

    @app.post("/api/resume")
    def do_resume():
        return {"cleared": kill.clear()}

    @app.get("/api/verify")
    def do_verify():
        path = newest_run(cfg.runs_dir)
        if path is None:
            return {"ok": True, "run_id": None, "detail": "no runs yet"}
        ok, bad, why = verify_with_index(path)
        return {"ok": ok, "run_id": path.stem, "detail": why, "bad_seq": bad}

    @app.get("/api/approvals")
    def list_approvals():
        return approvals.list()

    @app.post("/api/approvals/{ident}")
    def resolve(ident: str, body: ApprovalBody):
        try:
            return execute(ident, body.approve)
        except (KeyError, ValueError) as exc:
            raise HTTPException(404, str(exc))

    @app.get("/api/brief")
    def brief():
        path = cfg.workspace / "brief.md"
        return {"markdown": path.read_text(encoding="utf-8") if path.exists() else ""}

    @app.get("/events")
    async def events():
        async def stream():
            current, pos = None, 0
            while True:
                path = newest_run(cfg.runs_dir)
                if path != current:
                    current, pos = path, 0
                    yield "event: reset\ndata: {}\n\n"
                if current is not None:
                    with open(current, encoding="utf-8") as fh:
                        fh.seek(pos)
                        chunk = fh.read()
                        pos = fh.tell()
                    for line in chunk.splitlines():
                        if line.strip():
                            yield f"data: {line}\n\n"
                await asyncio.sleep(0.4)
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})

    return app


def serve(cfg: RunConfig, kill: KillSwitch, port: int = 8765) -> None:
    import uvicorn

    print(f"dashboard: http://127.0.0.1:{port}")
    uvicorn.run(create_app(cfg, kill, Approvals(cfg.approvals_path)), host="127.0.0.1", port=port,
                log_level="warning")


def _port_free(port: int) -> bool:
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def serve_in_thread(cfg: RunConfig, kill: KillSwitch, port: int = 8765) -> str | None:
    """Start the dashboard in a daemon thread. If the port is taken, try the next ones. None if it cannot start."""
    import uvicorn

    for candidate in range(port, port + 20):
        if not _port_free(candidate):
            continue
        config = uvicorn.Config(create_app(cfg, kill, Approvals(cfg.approvals_path)), host="127.0.0.1",
                                port=candidate, log_level="warning")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True, name="dashboard")
        thread.start()
        for _ in range(50):
            if server.started or not thread.is_alive():
                break
            time.sleep(0.1)
        if server.started:
            return f"http://127.0.0.1:{candidate}"
    return None
