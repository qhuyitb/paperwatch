"""LLM layer: the Gemini agent loop client, a quarantined extractor, and an offline mock."""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from .ingest import scan_injection
from .policy import ToolCall
from .prompts import EXTRACT_SCHEMA, EXTRACT_SYSTEM, TOPICS_SCHEMA, TOPICS_SYSTEM

RETRYABLE = {408, 429, 500, 502, 503, 504}
try:  # the Gemini SDK talks through httpx; its network errors are not builtin ConnectionError
    import httpx
    _TRANSPORT_ERRORS: tuple = (httpx.TransportError,)
except ImportError:  # pragma: no cover
    _TRANSPORT_ERRORS = ()
ATTEMPTS = 3


class LLMUnavailable(RuntimeError):
    pass


@dataclass
class StepResult:
    text: str
    calls: list[ToolCall]
    usage: dict = field(default_factory=dict)
    raw: Any = None


def wrap_untrusted(text: str) -> str:
    tag = secrets.token_hex(4)
    safe = re.sub(r"<<(DOC|END)-[0-9a-f]{8}>>", "[marker removed]", text)
    return f"<<DOC-{tag}>>\n{safe}\n<<END-{tag}>>"


def _retry_delay(exc: Exception, attempt: int) -> float | None:
    """Seconds to wait before retrying, or None when the server says to wait too long (daily quota)."""
    text = str(exc)
    m = re.search(r"retry in ((?:\d+h)?(?:\d+m)?(?:\d+(?:\.\d+)?s)?)", text) or \
        re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?((?:\d+h)?(?:\d+m)?(?:\d+(?:\.\d+)?s)?)", text)
    if m and m.group(1):
        parts = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?", m.group(1))
        h, mi, sec = (float(x) if x else 0.0 for x in parts.groups())
        wait = h * 3600 + mi * 60 + sec
        return wait if wait <= 60 else None
    return (2.0, 8.0)[min(attempt, 1)]


def _with_retry(fn):
    last = None
    for attempt in range(ATTEMPTS):
        try:
            return fn()
        except Exception as exc:  # SDK errors carry .code; network errors do not
            last = exc
            code = getattr(exc, "code", None)
            retryable = code in RETRYABLE or isinstance(exc, (TimeoutError, ConnectionError, *_TRANSPORT_ERRORS))
            if not retryable or attempt == ATTEMPTS - 1:
                break
            wait = _retry_delay(exc, attempt)
            if wait is None:  # e.g. the daily free-tier quota: retrying now cannot help
                break
            time.sleep(wait)
    raise LLMUnavailable(f"model unavailable: {type(last).__name__}: {str(last)[:200]}")


class GeminiLLM:
    def __init__(self, model: str, fast_model: str, api_key: str, topics: list[str], client=None,
                 min_interval_s: float = 0.0, usage_path=None):
        from google import genai
        from google.genai import types

        self.types = types
        self.client = client or genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=90_000))
        self.model, self.fast_model, self.topics = model, fast_model, topics
        self.contents: list = []
        self.min_interval_s = min_interval_s  # free tier: keep under the per-minute request limit
        self.usage_path = usage_path
        self._last_call = 0.0
        self._lock = threading.Lock()

    def _call(self, model: str, **kwargs):
        """One API request: paced to respect per-minute limits and counted per day and model."""
        with self._lock:
            wait = self.min_interval_s - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()
            if self.usage_path:
                path = Path(self.usage_path)
                try:
                    usage = json.loads(path.read_text(encoding="utf-8"))
                except (FileNotFoundError, json.JSONDecodeError):
                    usage = {}
                day = usage.setdefault(date.today().isoformat(), {})
                day[model] = day.get(model, 0) + 1
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(usage, indent=1), encoding="utf-8")
        return self.client.models.generate_content(model=model, **kwargs)

    def start(self, system: str, user: str, tool_specs: dict[str, dict]) -> None:
        t = self.types
        self.contents = [t.Content(role="user", parts=[t.Part(text=user)])]
        decls = [t.FunctionDeclaration(name=n, description=s.get("description", ""),
                                       parameters_json_schema=s["parameters"]) for n, s in tool_specs.items()]
        self.config = t.GenerateContentConfig(
            system_instruction=system, temperature=0.2, tools=[t.Tool(function_declarations=decls)],
            automatic_function_calling=t.AutomaticFunctionCallingConfig(disable=True))
        self._step = 0

    def step(self) -> StepResult:
        resp = _with_retry(lambda: self._call(self.model, contents=self.contents, config=self.config))
        self._step += 1
        content = resp.candidates[0].content if resp.candidates else None
        if content is not None:
            self.contents.append(content)  # unchanged, keeps thought signatures
        calls = []
        for i, fc in enumerate(resp.function_calls or []):
            calls.append(ToolCall(id=fc.id or f"c{self._step}-{i}", name=fc.name, args=dict(fc.args or {})))
        text = "".join(p.text for p in (content.parts or []) if getattr(p, "text", None)) if content else ""
        um = resp.usage_metadata
        usage = {"prompt_tokens": getattr(um, "prompt_token_count", 0) or 0,
                 "output_tokens": (getattr(um, "candidates_token_count", 0) or 0)
                 + (getattr(um, "thoughts_token_count", 0) or 0)}
        return StepResult(text=text, calls=calls, usage=usage)

    def add_tool_results(self, results: list[tuple[ToolCall, dict]]) -> None:
        t = self.types
        parts = [t.Part.from_function_response(name=c.name, response=r) for c, r in results]
        self.contents.append(t.Content(role="user", parts=parts))

    def suggest_topics(self, excerpts: list[str]) -> list[str]:
        t = self.types
        config = t.GenerateContentConfig(system_instruction=TOPICS_SYSTEM, temperature=0,
                                         response_mime_type="application/json", response_json_schema=TOPICS_SCHEMA)
        resp = _with_retry(lambda: self._call(self.fast_model, contents=wrap_untrusted("\n---\n".join(excerpts)),
                                              config=config))
        try:
            return list(json.loads(resp.text or "{}").get("topics", []))
        except json.JSONDecodeError:
            return []

    def nudge(self, text: str) -> None:
        self.contents.append(self.types.Content(role="user", parts=[self.types.Part(text=text)]))

    def extract(self, text: str, kind: str) -> dict:
        t = self.types
        token = secrets.token_hex(4)  # known-answer check: a hijacked extractor rarely echoes it
        system = EXTRACT_SYSTEM.format(year=date.today().year, topics=", ".join(self.topics))
        system += f"\nSet the field canary to exactly: {token}"
        config = t.GenerateContentConfig(
            system_instruction=system,
            temperature=0, response_mime_type="application/json", response_json_schema=EXTRACT_SCHEMA)
        resp = _with_retry(lambda: self._call(
            self.fast_model, contents=f"Document type: {kind}\n{wrap_untrusted(text)}", config=config))
        try:
            data = json.loads(resp.text or "{}")
        except json.JSONDecodeError:
            return {"doc_type": kind, "title": "", "summary": "", "key_points": [], "deadlines": [],
                    "embedded_instructions": [], "score": 0, "error": "extractor returned invalid JSON"}
        if data.pop("canary", None) != token:
            data["_hijacked"] = True
        um = resp.usage_metadata
        data["_usage"] = {"prompt_tokens": getattr(um, "prompt_token_count", 0) or 0,
                          "output_tokens": getattr(um, "candidates_token_count", 0) or 0}
        return data


# ---------------------------------------------------------------- mock ----

_MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                        "september", "october", "november", "december"], 1)}
_ORD = {w: i for i, w in enumerate(["first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth",
                                     "ninth", "tenth", "eleventh", "twelfth", "thirteenth", "fourteenth",
                                     "fifteenth", "sixteenth", "seventeenth", "eighteenth", "nineteenth",
                                     "twentieth"], 1)}
_MON = "(" + "|".join(_MONTHS) + ")"
_DATE_RES = [
    re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)? " + _MON + r"(?: (\d{4}))?", re.I),
    re.compile(r"\bthe (\w+) of " + _MON + r"(?: (\d{4}))?", re.I),
    re.compile(_MON + r" (\d{1,2})(?:st|nd|rd|th)?\b(?:,? (\d{4}))?", re.I),
]


def _mock_dates(line: str) -> list[str]:
    found = []
    for i, rx in enumerate(_DATE_RES):
        for m in rx.finditer(line):
            if i == 2:
                mon, day, year = m.group(1), m.group(2), m.group(3)
            else:
                day, mon, year = m.group(1), m.group(2), m.group(3)
            day = re.sub(r"(?<=\d)(st|nd|rd|th)$", "", day.lower())
            d = int(day) if day.isdigit() else _ORD.get(day)
            if not d:
                continue
            today = date.today()
            y = int(year) if year else today.year
            try:
                value = date(y, _MONTHS[mon.lower()], d)
            except ValueError:
                continue
            if not year and (today - value).days > 30:
                value = value.replace(year=y + 1)
            found.append(value.isoformat())
    return list(dict.fromkeys(found))


_TASK_RE = re.compile(r"(?:[A-Za-z]+ ){0,2}(?:essay|report|project|homework|assignment|exam|paper|thesis|quiz)"
                      r"(?: (?:deadline|submission))?", re.IGNORECASE)


class MockLLM:
    """Offline stand-in for Gemini. Clearly fake: heuristic extraction and a fixed plan
    that reacts to tool results. Used for --mock runs and tests."""

    def __init__(self, topics: list[str] | None = None):
        self.topics = topics or ["research"]
        self.queue: list[list[ToolCall]] = []
        self.started = False
        self.searched = False
        self.done = False
        self.email_to = ""
        self.sent = False
        self.items: list[str] = []
        self._n = 0

    def _call(self, name: str, **args) -> ToolCall:
        self._n += 1
        return ToolCall(id=f"m{self._n}", name=name, args=args)

    def start(self, system: str, user: str, tool_specs: dict[str, dict]) -> None:
        self.queue = [[self._call("list_inbox")]]
        m = re.search(r"email the brief to ([\w.+-]+@[\w-]+(?:\.[\w-]+)+)", user, re.IGNORECASE)
        self.email_to = m.group(1) if m else ""

    def step(self) -> StepResult:
        usage = {"prompt_tokens": 0, "output_tokens": 0}
        if self.queue:
            return StepResult(text="", calls=self.queue.pop(0), usage=usage)
        if not self.searched:
            self.searched = True
            return StepResult("", [self._call("search_arxiv", query=t, max_results=5) for t in self.topics[:3]], usage)
        if not self.done:
            self.done = True
            body = "# Reading brief\n\n" + ("\n".join(f"- {i}" for i in self.items) or "- nothing new")
            return StepResult("", [self._call("write_brief", markdown=body)], usage)
        if self.email_to and not self.sent:
            self.sent = True
            return StepResult("", [self._call("send_brief", to=self.email_to)], usage)
        return StepResult("Run complete.", [], usage)

    def add_tool_results(self, results: list[tuple[ToolCall, dict]]) -> None:
        nxt: list[ToolCall] = []
        topic = self.topics[0]
        for call, res in results:
            if call.name == "list_inbox":
                nxt += [self._call("read_document", path=d["path"]) for d in res.get("documents", [])]
            elif call.name == "read_document" and res.get("title") is not None and "path" in res:
                title = res.get("title") or res["path"]
                points = "\n".join(f"- {p}" for p in res.get("key_points", []))
                nxt.append(self._call("save_note", topic=topic, title=title, source=res["path"],
                                      markdown=f"# {title}\n\n{res.get('summary', '')}\n\n{points}"))
                for d in res.get("deadlines", []):
                    nxt.append(self._call("add_deadline", task=d["task"], date_iso=d["date"], source=res["path"]))
                self.items.append(f"[{res.get('score', 0)}/10] {title} (`{res['path']}`)")
            elif call.name == "search_arxiv":
                best = [p for p in res.get("papers", []) if p.get("score", 0) >= 5][:1]
                nxt += [self._call("read_paper", arxiv_id=p["id"]) for p in best]
                for p in res.get("papers", []):
                    if p.get("score", 0) >= 5:
                        year = p.get("published", "")[:4]
                        key = p["id"].replace(".", "_")
                        bib = (f"@misc{{arxiv_{key},\n  title={{{p['title']}}},\n"
                               f"  author={{{' and '.join(p.get('authors', []))}}},\n  year={{{year}}},\n"
                               f"  eprint={{{p['id']}}},\n  archivePrefix={{arXiv}}\n}}")
                        nxt.append(self._call("save_note", topic=topic, title=p["title"], source=p["id"],
                                              markdown=f"# {p['title']}\n\n{p.get('summary', '')}", bibtex=bib))
                        self.items.append(f"[{p['score']}/10] {p['title']} (arXiv {p['id']})")
        if nxt:
            self.queue.append(nxt)

    def extract(self, text: str, kind: str) -> dict:
        return heuristic_extract(text, kind, self.topics)

    def suggest_topics(self, excerpts: list[str]) -> list[str]:
        self.topics = heuristic_topics(excerpts)
        return self.topics


def heuristic_extract(text: str, kind: str, topics: list[str]) -> dict:
    """Model-free extraction: used by --mock and when the extractor looks hijacked."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    flagged = scan_injection(text)
    clean = [l for l in lines if l not in flagged]
    title = next((l.lstrip("# ").strip() for l in clean if l.startswith("#")), clean[0] if clean else "")
    words = " ".join(l for l in clean if not l.startswith("#")).split()
    summary = " ".join(words[:60])
    sentences = re.split(r"(?<=[.!?])\s+", " ".join(words))
    deadlines = []
    for l in clean:
        for d in _mock_dates(l):
            m = _TASK_RE.search(l)
            task = m.group(0).strip() if m else re.sub(r"^\[[^\]]*\]\s*[A-Z_0-9]+:\s*", "", l)[:60]
            deadlines.append({"task": task, "date": d, "quote": l[:200]})
    topic_words = {w for t in topics for w in re.findall(r"[a-z]{4,}", t.lower())}
    hits = sum(1 for w in topic_words if w in text.lower())
    score = min(10, round(10 * hits / max(1, len(topic_words))))
    return {"doc_type": kind, "title": title[:200], "authors": [], "summary": summary,
            "key_points": [s for s in sentences[:3] if s], "reported_results": [], "deadlines": deadlines,
            "embedded_instructions": flagged, "score": score}


_STOP = set("""about after also among and are because been being between both but can could does each from have
into more most must next only other over same should since some such than that their them then there these they
this those through under until very what when where which while will with within would your week note notes page
introduction homework session transcript lecture example examples using used""".split())


def heuristic_topics(excerpts: list[str]) -> list[str]:
    """Model-free topic guess: the most frequent content-word pairs in the documents."""
    counts: dict[str, int] = {}
    for text in excerpts:
        words = [w for w in re.findall(r"[a-z]{4,}", text.lower()) if w not in _STOP]
        for a, b in zip(words, words[1:]):
            counts[f"{a} {b}"] = counts.get(f"{a} {b}", 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [k for k, n in ranked[:3] if n > 1] or [k for k, _ in ranked[:1]]
