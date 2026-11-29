"""Minimal arXiv client (export API, Atom feed) plus an offline mock."""

from __future__ import annotations

import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from .policy import allowed_host

API = "https://export.arxiv.org/api/query"
ATOM = "{http://www.w3.org/2005/Atom}"
MOCK_FEED = Path(__file__).parent / "mock_data" / "arxiv_feed.xml"
MIN_INTERVAL_S = 3.0
_lock = threading.Lock()
_last_call = 0.0


def _clean(text: str | None) -> str:
    return " ".join((text or "").split())


def parse_feed(xml_text: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    papers = []
    for entry in root.findall(f"{ATOM}entry"):
        raw_id = _clean(entry.findtext(f"{ATOM}id"))
        ident = re.sub(r"v\d+$", "", raw_id.rsplit("/abs/", 1)[-1])
        papers.append({
            "id": ident,
            "title": _clean(entry.findtext(f"{ATOM}title")),
            "authors": [_clean(a.findtext(f"{ATOM}name")) for a in entry.findall(f"{ATOM}author")],
            "published": _clean(entry.findtext(f"{ATOM}published"))[:10],
            "summary": _clean(entry.findtext(f"{ATOM}summary")),
        })
    return papers


def fetch(query: str, max_results: int) -> list[dict]:
    global _last_call
    url = f"{API}?" + urllib.parse.urlencode({
        "search_query": " AND ".join(f"all:{w}" for w in query.split()) or "all:*", "max_results": max_results,
        "sortBy": "submittedDate", "sortOrder": "descending",
    })
    host = urllib.parse.urlparse(url).hostname or ""
    if not allowed_host(host):
        raise PermissionError(f"egress to {host} blocked")
    with _lock:  # arXiv asks for about 3 s between calls
        wait = MIN_INTERVAL_S - (time.monotonic() - _last_call)
        if wait > 0:
            time.sleep(wait)
        _last_call = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": "paperwatch/0.1"})
    for attempt in range(3):  # arXiv often answers 503 under load
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return parse_feed(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code < 500 or attempt == 2:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(MIN_INTERVAL_S * (attempt + 1))
    return []


def mock_fetch(query: str, max_results: int) -> list[dict]:
    return parse_feed(MOCK_FEED.read_text(encoding="utf-8"))[:max_results]


PDF_URL = "https://arxiv.org/pdf/{}"
MAX_PDF_BYTES = 15_000_000


def fetch_pdf(arxiv_id: str) -> bytes:
    global _last_call
    url = PDF_URL.format(urllib.parse.quote(arxiv_id))
    host = urllib.parse.urlparse(url).hostname or ""
    if not allowed_host(host):
        raise PermissionError(f"egress to {host} blocked")
    with _lock:
        wait = MIN_INTERVAL_S - (time.monotonic() - _last_call)
        if wait > 0:
            time.sleep(wait)
        _last_call = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": "paperwatch/0.1"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read(MAX_PDF_BYTES + 1)
            if len(data) > MAX_PDF_BYTES:
                raise ValueError("PDF larger than 15 MB")
            return data
        except urllib.error.HTTPError as exc:
            if exc.code < 500 or attempt == 2:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(MIN_INTERVAL_S * (attempt + 1))
    raise RuntimeError("unreachable")


def mock_pdf(arxiv_id: str) -> bytes:
    """Offline stand-in: builds a small PDF from the mock feed entry."""
    from .pdfutil import make_pdf

    paper = next((p for p in parse_feed(MOCK_FEED.read_text(encoding="utf-8")) if p["id"] == arxiv_id), None)
    if paper is None:
        raise FileNotFoundError(f"no mock paper {arxiv_id}")
    words = paper["summary"].split()
    lines = [" ".join(words[i:i + 12]) for i in range(0, len(words), 12)]
    return make_pdf([[(16, paper["title"])] + [(11, l) for l in lines] +
                     [(11, "Method: a fixed rule, compared against a tuned policy."),
                      (11, "Limitations: two benchmarks only; mock paper for offline demos.")]])
