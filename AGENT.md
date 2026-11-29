# AGENT.md

## Models
- Agent loop: `gemini-3.5-flash-lite` (Google Gemini API), set by `GEMINI_MODEL`.
  `gemini-3.5-flash` also works and reasons better, but its free tier allows only 20 requests per day.
- Document and paper extraction: `gemini-3.5-flash-lite`, set by `GEMINI_FAST_MODEL`. Called without tools,
  with a fixed JSON response schema.
- `--mock` mode: no model. A deterministic stand-in (`MockLLM` in `paperwatch/llm.py`) with heuristic extraction.

## API keys
| Key | Needed for | Tier |
| --- | --- | --- |
| `GEMINI_API_KEY` | real runs | Google AI Studio free tier is enough |

No other keys. arXiv's export API needs none. `--mock` needs no key at all.

## Stack
Python 3.12, `google-genai`, `python-dotenv`, FastAPI and uvicorn (dashboard), pytest.
Everything else is the Python standard library (`urllib`, `xml.etree`, `html.parser`, `hashlib`,
`concurrent.futures`, `tomllib`). No agent framework: the tool-calling loop is in `paperwatch/agent.py`.

## Where things are
| File | Role |
| --- | --- |
| `paperwatch/agent.py` | the loop, budgets, kill checks, approval replay |
| `paperwatch/policy.py` | guardrails (allow / deny / pause) |
| `paperwatch/ingest.py` | deterministic pre-processing of untrusted files |
| `paperwatch/llm.py`, `prompts.py` | Gemini client, quarantined extractor, mock |
| `paperwatch/tools.py`, `arxiv.py`, `paths.py` | workspace and tools |
| `paperwatch/control.py` | kill switch, approval queue |
| `paperwatch/audit.py` | hash-chained audit log |
| `paperwatch/dashboard.py`, `static/index.html` | live dashboard |
