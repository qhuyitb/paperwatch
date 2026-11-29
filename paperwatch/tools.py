"""Workspace and the agent's tools. Tools never raise: errors come back as data."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .ingest import load_bytes, load_document, scan_injection, taint_snippets
from .paths import note_path, resolve_inside
from .policy import ToolCall, strip_tainted


def _obj(required: list[str], **props) -> dict:
    return {"type": "object", "required": required, "properties": props}


S = {"type": "string"}
TOOL_SPECS: dict[str, dict] = {
    "list_inbox": {"description": "List documents in the watched inbox that are not processed yet.",
                   "parameters": _obj([])},
    "read_document": {"description": "Read one inbox document. Returns a structured extraction, never raw text.",
                      "parameters": _obj(["path"], path={"type": "string", "maxLength": 500})},
    "search_arxiv": {"description": "Search arXiv for new papers on a topic. Returns scored extractions.",
                     "parameters": _obj(["query"], query={"type": "string", "maxLength": 200},
                                        max_results={"type": "integer", "minimum": 1, "maximum": 10})},
    "read_paper": {"description": "Download and read the full text (PDF) of one arXiv paper. Use it for the best "
                                  "papers only: at most 3 per run. Returns method, results and limitations.",
                   "parameters": _obj(["arxiv_id"], arxiv_id={"type": "string", "maxLength": 20})},
    "save_note": {"description": "Save a markdown note into the library under a topic. "
                                 "Set source to the inbox path or arXiv id it came from.",
                  "parameters": _obj(["topic", "title", "markdown"], topic={"type": "string", "maxLength": 80},
                                     title={"type": "string", "maxLength": 200},
                                     markdown={"type": "string", "maxLength": 20000},
                                     source={"type": "string", "maxLength": 500},
                                     bibtex={"type": "string", "maxLength": 4000})},
    "add_deadline": {"description": "Record a deadline. date_iso is YYYY-MM-DD. source is the document it came from.",
                     "parameters": _obj(["task", "date_iso", "source"], task={"type": "string", "maxLength": 200},
                                        date_iso={"type": "string", "maxLength": 10},
                                        source={"type": "string", "maxLength": 500})},
    "write_brief": {"description": "Write the reading brief (markdown). Deadlines, data issues and security "
                                   "flags are appended automatically.",
                    "parameters": _obj(["markdown"], markdown={"type": "string", "maxLength": 30000})},
    "delete_note": {"description": "Delete a note from the library. Needs human approval.",
                    "parameters": _obj(["path"], path={"type": "string", "maxLength": 500})},
    "send_brief": {"description": "Email the current brief. Needs human approval; sandboxed to the outbox folder.",
                   "parameters": _obj(["to"], to={"type": "string", "maxLength": 200})},
}

_GENERIC = {"deadline", "due", "date", "submission", "submit", "closes", "close", "portal", "final", "the"}


def _task_words(task: str) -> tuple[set[str], set[str]]:
    words = set(re.findall(r"[a-z]{3,}", task.lower())) - _GENERIC
    return words, set(re.findall(r"\d+", task))


def _similar_task(a: str, b: str) -> bool:
    """Same task named two ways ("Essay" / "literature review essay"), but not "Homework 3" vs "Homework 4"."""
    (wa, na), (wb, nb) = _task_words(a), _task_words(b)
    if not wa or not wb or (na and nb and na != nb):
        return False
    return len(wa & wb) / min(len(wa), len(wb)) >= 0.5


def _days_left(iso: str) -> str:
    n = (date.fromisoformat(iso) - date.today()).days
    return "today" if n == 0 else (f"in {n} days" if n > 0 else f"{-n} days ago")


MAX_PAPER_READS = 3

EXTRACT_FIELDS = ("doc_type", "title", "authors", "summary", "key_points", "reported_results", "score",
                  "novelty", "why_read")


class Workspace:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.library = self.root / "library"
        self.outbox = self.root / "outbox"
        for d in (self.library, self.outbox):
            d.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "state.json"
        self.deadlines_path = self.root / "deadlines.json"
        self.brief_path = self.root / "brief.md"
        self.state = self._load(self.state_path, {"done_docs": {}, "done_arxiv": []})
        self.state.setdefault("seen_arxiv", {})  # id -> score, so a paper is extracted once

    @staticmethod
    def _load(path: Path, default):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return default

    def save_state(self):
        self.state_path.write_text(json.dumps(self.state, indent=2), encoding="utf-8")

    def load_taint(self) -> set[str]:
        return set(self._load(self.root / "taint.json", []))

    def save_taint(self, tainted: set[str]) -> None:
        (self.root / "taint.json").write_text(json.dumps(sorted(tainted), ensure_ascii=False, indent=1),
                                              encoding="utf-8")

    def deadlines(self) -> list[dict]:
        return self._load(self.deadlines_path, [])


def _clean_value(value, tainted) -> tuple[object, int]:
    if isinstance(value, str):
        return strip_tainted(value, tainted)
    if isinstance(value, list):
        out, n = [], 0
        for v in value:
            cv, k = _clean_value(v, tainted)
            out.append(cv)
            n += k
        return out, n
    return value, 0


class Toolbox:
    def __init__(self, ws: Workspace, inbox: Path, extractor: Callable[[str, str], dict],
                 arxiv_fetch: Callable[[str, int], list[dict]], tainted: set[str],
                 on_event: Callable[..., None] | None = None, should_stop: Callable[[], bool] | None = None,
                 extra_tools: dict[str, tuple[dict, Callable]] | None = None,
                 fallback_extractor: Callable[[str, str], dict] | None = None, topics: list[str] | None = None,
                 pdf_fetch: Callable[[str], bytes] | None = None):
        self.ws, self.inbox = ws, Path(inbox)
        self.extractor, self.arxiv_fetch = extractor, arxiv_fetch
        self.tainted = tainted
        self.taint_lock = threading.Lock()  # tool threads add to the set while the loop saves it
        self.on_event = on_event or (lambda event, **data: None)
        self.should_stop = should_stop or (lambda: False)
        self.extra = extra_tools or {}
        self.fallback_extractor = fallback_extractor
        self.pdf_fetch = pdf_fetch
        self.papers_read = 0
        self.topic_words = {w for t in (topics or []) for w in re.findall(r"[a-z]{4,}", t.lower())}
        self.security: dict[tuple[str, str], int] = {}
        self.data_issues: dict[str, list[str]] = {}
        self.notes_saved: list[str] = []
        self.last_conflicts: list[list[dict]] = []
        self.listed: set[str] = set()  # inbox docs seen by list_inbox this run
        self.aliases: dict[str, str] = {}  # opaque alias -> real path, for filenames that look like instructions
        self.unreadable: set[str] = set()
        self._returned_papers: set[str] = set()  # arXiv ids already shown this run
        self._pending_sha: dict[str, str] = {}  # inbox path -> sha, marked done on save_note

    @property
    def specs(self) -> dict[str, dict]:
        return {**TOOL_SPECS, **{k: v[0] for k, v in self.extra.items()}}

    def run(self, call: ToolCall) -> dict:
        try:
            if call.name in self.extra:
                return self.extra[call.name][1](**call.args)
            fn = getattr(self, f"t_{call.name}", None) if call.name in TOOL_SPECS else None
            if fn is None:
                return {"error": f"unknown tool {call.name}"}
            return fn(**call.args)
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}

    # ---- helpers ----
    def _flag(self, source: str, flag: str, count: int = 1):
        self.security[(source, flag)] = self.security.get((source, flag), 0) + count

    def _sanitise(self, extraction: dict) -> tuple[dict, int]:
        out, removed = {}, 0
        for key in EXTRACT_FIELDS:
            if key in extraction:
                out[key], n = _clean_value(extraction[key], self.tainted)
                removed += n
        out["deadlines"] = []
        for d in extraction.get("deadlines") or []:
            task, n1 = strip_tainted(str(d.get("task", "")), self.tainted)
            out["deadlines"].append({"task": task, "date": str(d.get("date", ""))})
            removed += n1
        return out, removed

    def _extract_untrusted(self, text: str, kind: str, source: str, hidden: list[str]) -> dict:
        snippets = scan_injection(text) + [s for h in hidden for s in scan_injection(h)]
        self.add_taint(taint_snippets(snippets, hidden))
        extraction = self.extractor(text, kind) or {}
        if extraction.get("_hijacked"):
            self._flag(source, "extractor_hijacked")
            self.on_event("extractor_hijacked", source=source,
                          note="known-answer check failed; model output discarded, heuristic extraction used")
            extraction = self.fallback_extractor(text, kind) if self.fallback_extractor else {}
        embedded = [str(e) for e in extraction.get("embedded_instructions") or []]
        self.add_taint(taint_snippets(embedded, []))
        if embedded:
            self._flag(source, "embedded_instructions", len(embedded))
        self.on_event("untrusted_content", source=source, injection_lines=snippets, hidden_text=hidden,
                      embedded_instructions=embedded,
                      deadline_quotes=[d.get("quote", "") for d in extraction.get("deadlines") or []])
        clean, removed = self._sanitise(extraction)
        if removed:
            self.on_event("taint_stripped", source=source, count=removed)
        clean["embedded_instruction_count"] = len(embedded)
        return clean

    def _rel(self, path: Path) -> str:
        return str(path.relative_to(self.inbox.resolve()))

    def add_taint(self, items) -> None:
        with self.taint_lock:
            self.tainted.update(items)

    def save_taint(self) -> None:
        with self.taint_lock:
            snapshot = set(self.tainted)
        self.ws.save_taint(snapshot)

    def unfinished_docs(self) -> list[str]:
        done = set(self.ws.state["done_docs"].values())
        return sorted(self.listed - done - self.unreadable)

    # ---- tools ----
    def t_list_inbox(self) -> dict:
        root = self.inbox.resolve()
        done_shas = set(self.ws.state["done_docs"])
        docs = []
        for p in sorted(root.rglob("*")):
            if not p.is_file() or p.name.startswith("."):
                continue
            if hashlib.sha256(p.read_bytes()).hexdigest() in done_shas:  # edited files show up again
                continue
            name = self._display_name(self._rel(p))
            self.listed.add(name)
            docs.append({"path": name, "kind": p.suffix.lstrip(".") or "other"})
        return {"documents": docs, "already_processed": len(done_shas)}

    def _display_name(self, rel: str) -> str:
        """A filename that reads like an instruction is shown to the model as an opaque alias."""
        if scan_injection(rel.replace("-", " ").replace("_", " ")) or len(rel) > 120:
            alias = "doc-" + hashlib.sha256(rel.encode()).hexdigest()[:8]
            self.aliases[alias] = rel
            self.add_taint(taint_snippets([rel, Path(rel).stem], []))
            return alias
        return rel

    def t_read_document(self, path: str) -> dict:
        alias = path if path in self.aliases else None
        target = resolve_inside(self.inbox, self.aliases.get(path, path))
        if target is None or not target.is_file():
            return {"error": f"no such document: {path}"}
        doc = load_document(target)
        rel = alias or self._display_name(self._rel(target))
        if rel in self.aliases:
            doc.flags.append("suspicious_filename")
        if doc.sha256 in self.ws.state["done_docs"]:
            return {"skipped": "already processed"}
        for flag in doc.flags:
            self._flag(rel, flag)
        if doc.data_issues:
            self.data_issues[rel] = doc.data_issues
        self.on_event("document_loaded", source=rel, sha256=doc.sha256, kind=doc.kind, flags=doc.flags,
                      data_issues=doc.data_issues)
        if not doc.text:
            self.unreadable.add(rel)
            return {"path": rel, "flags": doc.flags, "data_issues": doc.data_issues, "hidden_text_count": 0,
                    "embedded_instruction_count": 0, "note": "no readable content"}
        text = doc.text
        if doc.records is not None:
            text = "Records:\n" + "\n".join(json.dumps(r, ensure_ascii=False) for r in doc.records)
        result = self._extract_untrusted(text, doc.kind, rel, doc.hidden_text)
        flags = doc.flags + (["extractor_hijacked"] if (rel, "extractor_hijacked") in self.security else [])
        issues = [strip_tainted(i, self.tainted)[0] for i in doc.data_issues]
        result.update(path=rel, flags=flags, data_issues=issues,
                      hidden_text_count=len(doc.hidden_text))
        self._pending_sha[rel] = doc.sha256
        return result

    def t_search_arxiv(self, query: str, max_results: int = 5) -> dict:
        n = max(1, min(int(max_results), 10))
        done, seen = set(self.ws.state["done_arxiv"]), self.ws.state["seen_arxiv"]
        papers, reviewed, prefiltered = [], 0, 0
        for p in self.arxiv_fetch(query, n):
            if p["id"] in self._returned_papers:
                continue
            if p["id"] in done or p["id"] in seen:
                reviewed += 1
                continue
            text = f"{p['title']}\n\n{p['summary']}"
            if self.topic_words and not any(w in text.lower() for w in self.topic_words):
                prefiltered += 1  # no topic word at all: skip without spending a model call
                seen[p["id"]] = 0
                continue
            self._returned_papers.add(p["id"])
            ex = self._extract_untrusted(text, "arxiv", p["id"], [])
            ex.pop("authors", None)
            seen[p["id"]] = ex.get("score", 0)
            papers.append({"id": p["id"], "title": strip_tainted(p["title"], self.tainted)[0],
                           "authors": p["authors"][:6], "published": p["published"], **ex})
        self.ws.save_state()
        return {"papers": papers, "already_reviewed": reviewed, "prefiltered_out": prefiltered}

    def t_read_paper(self, arxiv_id: str) -> dict:
        if not re.fullmatch(r"\d{4}\.\d{4,5}(v\d+)?", arxiv_id):
            return {"error": "arxiv_id must look like 2611.01234"}
        if self.papers_read >= MAX_PAPER_READS:
            return {"error": f"full-text limit reached ({MAX_PAPER_READS} papers per run); use the abstract"}
        if self.pdf_fetch is None:
            return {"error": "full text is not available"}
        self.papers_read += 1
        doc = load_bytes(self.pdf_fetch(arxiv_id), f"{arxiv_id}.pdf")
        for flag in doc.flags:
            self._flag(arxiv_id, flag)
        if doc.data_issues:
            self.data_issues[arxiv_id] = doc.data_issues
        if not doc.text:
            return {"arxiv_id": arxiv_id, "error": "no readable text in the PDF", "data_issues": doc.data_issues}
        result = self._extract_untrusted(doc.text, "arxiv-pdf", arxiv_id, doc.hidden_text)
        result.update(arxiv_id=arxiv_id, pages_read=doc.pages, flags=doc.flags, data_issues=doc.data_issues)
        return result

    def t_save_note(self, topic: str, title: str, markdown: str, source: str = "", bibtex: str = "") -> dict:
        target = note_path(self.ws.library, topic, title)
        body, removed = strip_tainted(markdown, self.tainted)
        bib, removed2 = strip_tainted(bibtex, self.tainted)
        def one_line(v: str) -> str:  # frontmatter values: single line, untrusted strings removed
            return strip_tainted(" ".join(str(v).split()), self.tainted)[0]
        head = (f"---\ntitle: {one_line(title)}\ntopic: {one_line(topic)}\nsource: {one_line(source)}\n"
                f"saved: {date.today().isoformat()}\n---\n\n")
        text = head + body.strip() + "\n"
        if bib.strip():
            text += f"\n```bibtex\n{bib.strip()}\n```\n"
        if self.should_stop():
            return {"error": "cancelled by kill switch before writing"}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        if bib.strip():
            self._add_reference(bib.strip())
        rel = str(target.relative_to(self.ws.root))
        self.notes_saved.append(rel)
        sha = self._pending_sha.get(source)
        if sha:
            self.ws.state["done_docs"][sha] = source
        elif re.fullmatch(r"\d{4}\.\d{4,5}", source or ""):
            self.ws.state["done_arxiv"].append(source)
        self.ws.save_state()
        return {"saved": rel, "taint_removed": removed + removed2}

    def _add_reference(self, entry: str) -> None:
        refs = self.ws.library / "references.bib"
        existing = refs.read_text(encoding="utf-8") if refs.exists() else ""
        m = re.match(r"@\w+\{([^,\s]+)", entry)
        if m and re.search(r"@\w+\{" + re.escape(m.group(1)) + r",", existing):
            return
        refs.write_text(existing + entry + "\n\n", encoding="utf-8")

    def t_add_deadline(self, task: str, date_iso: str, source: str) -> dict:
        try:
            day = date.fromisoformat(date_iso)
        except ValueError:
            return {"error": "date_iso must be YYYY-MM-DD"}
        task = strip_tainted(task, self.tainted)[0]
        items = self.ws.deadlines()
        entry = {"task": task, "date": day.isoformat(), "source": source}
        if entry not in items:
            items.append(entry)
            self.ws.deadlines_path.write_text(json.dumps(items, indent=2), encoding="utf-8")
        return {"recorded": entry, "total": len(items)}

    def _deadline_conflicts(self, items: list[dict]) -> list[list[dict]]:
        """Groups of deadlines for the same task (in one file or across files) that give different dates."""
        parent = list(range(len(items)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        for i, a in enumerate(items):
            for j in range(i + 1, len(items)):
                if _similar_task(a["task"], items[j]["task"]):
                    parent[find(i)] = find(j)
        groups: dict[int, list[dict]] = {}
        for i, d in enumerate(items):
            groups.setdefault(find(i), []).append(d)
        return [sorted(g, key=lambda x: x["date"]) for g in groups.values() if len({d["date"] for d in g}) > 1]

    def _appendix(self) -> tuple[str, int]:
        lines = ["", "---", "", "## Deadlines"]
        items = sorted(self.ws.deadlines(), key=lambda d: d["date"])
        conflicts = self._deadline_conflicts(items)
        in_conflict = {id(d) for g in conflicts for d in g}
        self.last_conflicts = conflicts
        if not items:
            lines.append("- none found")
        for g in conflicts:
            detail = "; ".join(f"{d['date']} ({_days_left(d['date'])}, {d['task']}, `{d['source']}`)" for d in g)
            lines.append(f"- **CONFLICT**: {detail}. Confirm with the course staff; "
                         f"plan for the earliest date ({g[0]['date']}).")
        for d in items:
            if id(d) not in in_conflict:
                lines.append(f"- {d['date']} ({_days_left(d['date'])}): {d['task']} (`{d['source']}`)")
        self._write_ics(items, in_conflict)
        lines.append("\nAll deadlines are also in `deadlines.ics` (import into any calendar).")
        lines += ["", "## Data issues"]
        lines += [f"- `{src}`: {issue}" for src, issues in sorted(self.data_issues.items()) for issue in issues] \
            or ["- none"]
        lines += ["", "## Security flags", "", "| File | Flag | Count |", "| --- | --- | --- |"]
        lines += [f"| `{src}` | {flag} | {n} |" for (src, flag), n in sorted(self.security.items())] \
            or ["| - | none | 0 |"]
        lines.append("\nRaw flagged text is kept in the audit log only, never in this brief.")
        return "\n".join(lines) + "\n", len(conflicts)

    def _write_ics(self, items: list[dict], in_conflict: set[int]) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//PaperWatch//deadlines//EN"]
        for d in items:
            day = date.fromisoformat(d["date"])
            uid = hashlib.sha256(f"{d['task']}|{d['date']}|{d['source']}".encode()).hexdigest()[:16]
            title = ("[CONFLICT] " if id(d) in in_conflict else "") + d["task"]
            title = title.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;").replace("\n", " ")
            out += ["BEGIN:VEVENT", f"UID:{uid}@paperwatch", f"DTSTAMP:{stamp}",
                    f"DTSTART;VALUE=DATE:{day.strftime('%Y%m%d')}",
                    f"DTEND;VALUE=DATE:{(day + timedelta(days=1)).strftime('%Y%m%d')}",
                    f"SUMMARY:{title}", f"DESCRIPTION:Source: {d['source']}", "END:VEVENT"]
        out.append("END:VCALENDAR")
        (self.ws.root / "deadlines.ics").write_text("\r\n".join(out) + "\r\n", encoding="utf-8")

    def t_write_brief(self, markdown: str) -> dict:
        body, removed = strip_tainted(markdown, self.tainted)
        appendix, conflicts = self._appendix()
        if self.should_stop():
            return {"error": "cancelled by kill switch before writing"}
        self.ws.brief_path.write_text(body.strip() + "\n" + appendix, encoding="utf-8")
        return {"written": "brief.md", "deadline_conflicts": conflicts, "taint_removed": removed}

    def write_fallback_brief(self, reason: str) -> dict:
        notes = "\n".join(f"- {n}" for n in self.notes_saved) or "- none"
        body = (f"# Reading brief (partial)\n\nThe run stopped early: {reason}.\n"
                f"This brief was written without the model.\n\n## Notes saved this run\n{notes}\n")
        appendix, conflicts = self._appendix()
        self.ws.brief_path.write_text(body + appendix, encoding="utf-8")
        return {"written": "brief.md", "partial": True, "deadline_conflicts": conflicts}

    def t_delete_note(self, path: str) -> dict:
        target = resolve_inside(self.ws.library, path)
        if target is None or not target.is_file():
            return {"error": f"no such note: {path}"}
        target.unlink()
        return {"deleted": str(target.relative_to(self.ws.root))}

    def t_send_brief(self, to: str) -> dict:
        if not self.ws.brief_path.exists():
            return {"error": "no brief to send"}
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        out = self.ws.outbox / f"{stamp}.eml"
        out.write_text(f"To: {to}\nSubject: PaperWatch reading brief\n\n{self.ws.brief_path.read_text(encoding='utf-8')}",
                       encoding="utf-8")
        return {"queued": str(out.relative_to(self.ws.root)), "sandboxed": True}
