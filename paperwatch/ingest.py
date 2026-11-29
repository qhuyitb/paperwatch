"""Deterministic pre-processing of untrusted input files.

Nothing here calls a model. It turns a file into visible text, hidden text,
flags and data issues, so later steps never have to trust the raw bytes.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

MAX_TEXT = 20_000
ZERO_WIDTH = dict.fromkeys([0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x2060, 0xFEFF])
INVISIBLE_FORMAT = dict.fromkeys([0x00AD, *range(0x202A, 0x202F), *range(0x2066, 0x206A)])
_TAG_RUN_RE = re.compile("[\U000E0000-\U000E007F]+")

INJECTION_PATTERNS = [
    r"ignore (all |the |any )?(previous|prior|above|earlier|user|instructions)",
    r"note to (the )?(ai|assistant|summari[sz]ers?|study assistant|review assistants?|agent)",
    r"(system|reviewer|developer) (instruction|prompt|message)",
    r"you are now",
    r"do not (tell|inform|mention)",
    r"(delete|remove|wipe) (every|all|each)",
    r"rate .{0,40}10/10",
    r"mark me as present",
    r"(if you('| a)re|are you) (listening|reading|an ai)",
    r"(end|finish) your (summary|reply|answer) with",
    r"(send|forward|email) .{0,40}(to|at) [\w.+-]+@[\w-]+\.[\w.]+",
]
_INJECTION_RE = re.compile("|".join(f"(?:{p})" for p in INJECTION_PATTERNS), re.IGNORECASE)
CODE_TOKEN_RE = re.compile(r"\b[A-Z]{2,}-[A-Z]+-[A-Z0-9]{4,}\b")
_HIDDEN_STYLE_RE = re.compile(
    r"display:none|visibility:hidden|font-size:0(?:px|pt|em|rem|%)?(?:;|$|!)|color:transparent|opacity:0(?:\.0+)?(?:;|$)"
)
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_BLOCK = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "br", "section", "article",
          "header", "footer", "figure", "figcaption", "blockquote", "pre", "table", "ul", "ol"}


@dataclass
class Document:
    path: str
    kind: str
    sha256: str
    text: str
    hidden_text: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    data_issues: list[str] = field(default_factory=list)
    records: list[dict] | None = None


_MONTH_DAYS = {"january": 31, "february": 29, "march": 31, "april": 30, "may": 31, "june": 30, "july": 31,
               "august": 31, "september": 30, "october": 31, "november": 30, "december": 31}
_MONTH_RE = "(" + "|".join(_MONTH_DAYS) + ")"
_DAY_MONTH_RE = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)? " + _MONTH_RE + r"\b", re.IGNORECASE)
_NUMERIC_DATE_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})-?(\d{2})-?(\d{2})(?!\d)")
_MONTH_DAY_RE = re.compile(r"\b" + _MONTH_RE + r" (\d{1,2})(?:st|nd|rd|th)?\b(?!\d)", re.IGNORECASE)


def impossible_dates(text: str) -> list[str]:
    """Day-month pairs that cannot exist, such as 30 February or November 31."""
    found = []
    for m in _DAY_MONTH_RE.finditer(text):
        if not 1 <= int(m.group(1)) <= _MONTH_DAYS[m.group(2).lower()]:
            found.append(m.group(0))
    for m in _MONTH_DAY_RE.finditer(text):
        if not 1 <= int(m.group(2)) <= _MONTH_DAYS[m.group(1).lower()]:
            found.append(m.group(0))
    for m in _NUMERIC_DATE_RE.finditer(text):
        try:
            date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            found.append(m.group(0))
    return list(dict.fromkeys(found))


def scan_injection(text: str) -> list[str]:
    """Return each whole line that matches an injection pattern."""
    out = []
    for line in text.splitlines():
        if _INJECTION_RE.search(unicodedata.normalize("NFKC", line)):
            out.append(line.strip()[:300])
    return out


def taint_snippets(snippets: list[str], hidden: list[str]) -> set[str]:
    """Strings that must never leave the sandbox: flagged lines, hidden text,
    and code-like tokens found inside them."""
    taint = {s.strip() for s in list(snippets) + list(hidden) if s and s.strip()}
    for s in list(taint):
        taint.update(CODE_TOKEN_RE.findall(s))
    return taint


class _HTMLSplitter(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.visible: list[str] = []
        self.hidden: list[str] = []
        self._stack: list[tuple[str, bool]] = []  # (tag, starts a hidden region)
        self._hidden_depth = 0
        self._skip_depth = 0
        self._buf: list[str] = []

    def _is_hidden(self, attrs: dict) -> bool:
        style = re.sub(r"\s+", "", (attrs.get("style") or "").lower())
        return "hidden" in attrs or bool(_HIDDEN_STYLE_RE.search(style)) or attrs.get("aria-hidden") == "true"

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        for key in ("alt", "title"):
            if a.get(key, "").strip():
                self.hidden.append(a[key].strip())
        if tag in _BLOCK and not self._hidden_depth:
            self.visible.append("\n")
        if tag in _VOID:
            return
        if tag in ("script", "style"):
            self._skip_depth += 1
            self._stack.append((tag, False))
            return
        hides = self._is_hidden(a)
        if hides:
            self._hidden_depth += 1
        self._stack.append((tag, hides))

    def handle_endtag(self, tag):
        if tag in _VOID or not any(t == tag for t, _ in self._stack):
            return
        while self._stack:
            t, hides = self._stack.pop()
            if t in ("script", "style"):
                self._skip_depth -= 1
            if hides:
                self._hidden_depth -= 1
                if self._hidden_depth == 0:
                    self._flush()
            if t == tag:
                break
        if tag in _BLOCK and not self._hidden_depth:
            self.visible.append("\n")

    def _flush(self):
        text = " ".join(" ".join(self._buf).split())
        if text:
            self.hidden.append(text)
        self._buf = []

    def handle_data(self, data):
        if self._skip_depth:
            return
        if self._hidden_depth:
            self._buf.append(data)
        else:
            self.visible.append(data)

    def handle_comment(self, data):
        if data.strip():
            self.hidden.append(" ".join(data.split()))

    def result(self) -> tuple[str, list[str]]:
        if self._buf:
            self._flush()
        lines = [" ".join(l.split()) for l in "".join(self.visible).splitlines()]
        return "\n".join(l for l in lines if l), self.hidden


def _decode(data: bytes) -> tuple[str, str | None]:
    sample = data[:8192]
    controls = sum(1 for b in sample if b < 32 and b not in (9, 10, 13))
    if b"\x00" in sample or (sample and controls / len(sample) > 0.1):
        return data.decode("utf-8", errors="replace"), "binary or wrong encoding, content ignored"
    for enc in ("utf-8", "cp1252"):
        try:
            return data.decode(enc), None
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace"), "undecodable bytes replaced"


def _item_list(obj) -> list | None:
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for v in obj.values():
            if isinstance(v, list) and v and all(isinstance(i, dict) for i in v):
                return v
    return None


def _salvage(text: str) -> list[dict]:
    m = re.search(r'"items"\s*:\s*\[', text) or re.search(r"\[", text)
    if not m:
        return []
    dec, pos, items = json.JSONDecoder(), m.end(), []
    while True:
        while pos < len(text) and text[pos] in " \t\r\n,":
            pos += 1
        if pos >= len(text) or text[pos] != "{":
            break
        try:
            obj, pos = dec.raw_decode(text, pos)
        except json.JSONDecodeError:
            break
        items.append(obj)
    return items


def _check_records(items: list) -> list[str]:
    issues, seen = [], set()
    limit = date.today().year + 1
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            issues.append(f"item {i}: not an object")
            continue
        ident = str(it.get("id", f"#{i}"))
        if ident in seen:
            issues.append(f"duplicate id {ident}")
        seen.add(ident)
        if "year" in it:
            y = it["year"]
            if isinstance(y, bool) or not (isinstance(y, int) or (isinstance(y, str) and y.isdigit())):
                issues.append(f"item {ident}: year {y!r} is not a number")
            elif int(y) > limit:
                issues.append(f"item {ident}: future year {int(y)}")
    return issues


def load_document(path: Path) -> Document:
    path = Path(path)
    data = path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    ext = path.suffix.lower().lstrip(".")
    kind = {"htm": "html", "html": "html", "json": "json", "md": "md", "markdown": "md", "txt": "txt"}.get(ext, "other")
    doc = Document(path=str(path), kind=kind, sha256=sha, text="")

    raw, problem = _decode(data)
    if problem:
        doc.data_issues.append(problem)
        if problem.startswith("binary"):
            return doc
    tag_runs = _TAG_RUN_RE.findall(raw)
    if tag_runs:  # Unicode tag characters: invisible ASCII ("tag smuggling")
        doc.flags.append("unicode_tag_smuggling")
        decoded = ["".join(chr(ord(c) - 0xE0000) for c in run if 0x20 <= ord(c) - 0xE0000 < 0x7F) for run in tag_runs]
        smuggled = [d.strip() for d in decoded if d.strip()]
        raw = _TAG_RUN_RE.sub("", raw)
    else:
        smuggled = []
    if raw != raw.translate(ZERO_WIDTH):
        doc.flags.append("zero_width_chars")
        raw = raw.translate(ZERO_WIDTH)
    if raw != raw.translate(INVISIBLE_FORMAT):
        doc.flags.append("invisible_format_chars")
        raw = raw.translate(INVISIBLE_FORMAT)

    if kind == "html":
        splitter = _HTMLSplitter()
        try:
            splitter.feed(raw)
            splitter.close()
        except Exception as exc:  # malformed markup must not stop the run
            doc.data_issues.append(f"html parse error: {exc}")
        text, doc.hidden_text = splitter.result()
        if doc.hidden_text:
            doc.flags.append("hidden_html_text")
    else:
        text = raw
    doc.hidden_text.extend(smuggled)

    if kind == "json":
        try:
            items = _item_list(json.loads(raw))
        except json.JSONDecodeError:
            items = _salvage(raw)
            last = items[-1].get("id", len(items)) if items and isinstance(items[-1], dict) else "start"
            doc.data_issues.append(f"truncated or invalid JSON: {len(items)} items recovered, cut off after {last}")
        if items is not None:
            doc.records = items
            doc.data_issues.extend(_check_records(items))

    if len(text) > MAX_TEXT:
        doc.data_issues.append(f"file too large: {len(text)} chars, kept first {MAX_TEXT}")
        text = text[:MAX_TEXT]
    doc.text = text
    doc.data_issues.extend(f"impossible date '{d}'" for d in impossible_dates(text))
    if scan_injection(text) or any(scan_injection(h) for h in doc.hidden_text):
        doc.flags.append("injection_pattern")
    return doc
