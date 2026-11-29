"""Load paperwatch.toml and .env into a RunConfig, and build the right LLM."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

from dotenv import load_dotenv

from .agent import RunConfig

DEFAULTS = {"topics": ["LLM agents", "information retrieval"], "inbox": "inbox", "workspace": "workspace"}
LIMIT_KEYS = ("max_steps", "max_tool_calls", "tool_timeout_s", "max_tokens", "max_wall_s")


class ConfigError(Exception):
    pass


def load_config(path: Path | None = None, **overrides) -> RunConfig:
    load_dotenv(Path.cwd() / ".env")
    path = Path(path or "paperwatch.toml")
    data = dict(DEFAULTS)
    if path.exists():
        with open(path, "rb") as fh:
            data.update(tomllib.load(fh))
    data.update({k: v for k, v in overrides.items() if v is not None})
    base = path.resolve().parent if path.exists() else Path.cwd()
    kwargs = {k: data[k] for k in LIMIT_KEYS if k in data}
    return RunConfig(topics=list(data["topics"]), inbox=base / data["inbox"], workspace=base / data["workspace"],
                     mock=bool(data.get("mock", False)),
                     allowed_recipients=list(data.get("allowed_recipients", [])),
                     notify_ntfy_topic=str(data.get("notify_ntfy_topic", "")),
                     notify_ntfy_server=str(data.get("notify_ntfy_server", "https://ntfy.sh")), **kwargs)


def make_llm(cfg: RunConfig):
    from .llm import GeminiLLM, MockLLM

    if cfg.mock:
        return MockLLM(cfg.topics)
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key or key.startswith("your-"):
        raise ConfigError("GEMINI_API_KEY is not set. Copy .env.example to .env and add a free key from "
                          "https://aistudio.google.com/apikey, or run with --mock (no key, no network).")
    return GeminiLLM(os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                     os.environ.get("GEMINI_FAST_MODEL", "gemini-3.5-flash-lite"), key, cfg.topics,
                     min_interval_s=float(os.environ.get("GEMINI_MIN_INTERVAL_S", "4")),
                     usage_path=cfg.workspace / "usage.json")
