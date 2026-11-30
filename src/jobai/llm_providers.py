"""LLM provider selection and the non-Vertex HTTP adapters.

Selection (JOBAI_LLM_PROVIDER, else the config attribute `llm_provider`):
  none       every call returns None; callers use their deterministic fallback (fresh-install default)
  vertex     Vertex AI Gemini through Google credentials (the original deployment; see llm.py)
  anthropic  Claude Messages API; key ANTHROPIC_API_KEY or credstore entry llm/anthropic
  openai     Chat Completions API; key OPENAI_API_KEY or credstore entry llm/openai
  ollama     a local Ollama server (default http://127.0.0.1:11434); free, never budget-counted
When the provider is unset and GCP_PROJECT is set in the environment, vertex is selected, so the
existing cloud deployment keeps working with no new variable.

Model: JOBAI_LLM_MODEL (config `llm_model`). anthropic defaults to claude-haiku-5-5; openai and ollama
need it set. JOBAI_LLM_BASE_URL (config `llm_base_url`) points openai or ollama at another server.

Keys never leave this module except in the request header: errors carry the provider and the error
class only (LLMError), never the key, the URL or the response body.
"""
from __future__ import annotations

import os
import re

import httpx

PROVIDERS = ("none", "vertex", "anthropic", "openai", "ollama")
FREE = frozenset({"none", "ollama"})            # never gated by or counted against the budget
KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_DEFAULT_MODEL = "claude-haiku-5-5"
OPENAI_BASE = "https://api.openai.com"
OLLAMA_BASE = "http://127.0.0.1:11434"
JSON_NOTE = "Reply with one JSON object only, no prose and no code fences."

# USD per 1M tokens (input, output). Deliberately pessimistic: above list price, and any model not
# listed is charged at PAID_FALLBACK so an expensive model can never be under-counted.
PRICES = {
    "claude-haiku-5-5": (1.00, 5.00),
}
PAID_FALLBACK = (15.00, 75.00)


class LLMError(RuntimeError):
    """A provider failure reported as provider + error class (+ HTTP status). Never holds a secret."""

    def __init__(self, provider: str, kind: str, status: int | None = None):
        self.provider, self.kind, self.status = provider, kind, status
        super().__init__(f"{provider}: {kind}" + (f" (HTTP {status})" if status else ""))


class LLMDisabled(LLMError):
    def __init__(self):
        super().__init__("none", "LLMDisabled")


def _config_module():
    try:
        from . import config
        return config
    except Exception:  # noqa: BLE001 - settings fall back to env + defaults
        return None


def setting(env: str, attr: str, cfg=None, default=None):
    """Environment first, then a `cfg` attribute, then a `jobai.config` module attribute, then default."""
    v = os.environ.get(env)
    if v is not None and v.strip() != "":
        return v.strip()
    for src in (cfg, _config_module()):
        val = getattr(src, attr, None) if src is not None else None
        if val is not None and not callable(val) and str(val).strip() != "":
            return val
    return default


def provider_name(cfg=None) -> str:
    p = setting("JOBAI_LLM_PROVIDER", "llm_provider", cfg)
    if p is None:
        return "vertex" if os.environ.get("GCP_PROJECT", "").strip() else "none"
    p = str(p).strip().lower()
    if p not in PROVIDERS:
        raise LLMError(p if re.fullmatch(r"[a-z0-9_-]{1,32}", p) else "unknown", "UnknownProvider")
    return p


def is_free(provider: str) -> bool:
    return provider in FREE


def model_for(provider: str, cfg=None, explicit: str | None = None) -> str:
    m = explicit or setting("JOBAI_LLM_MODEL", "llm_model", cfg)
    if m:
        return str(m)
    if provider == "anthropic":
        return ANTHROPIC_DEFAULT_MODEL
    raise LLMError(provider, "MissingModel")


def price(model: str) -> tuple[float, float]:
    return PRICES.get(model, PAID_FALLBACK)


def cost(model: str, tin: int, tout: int) -> float:
    pin, pout = price(model)
    return (tin * pin + tout * pout) / 1_000_000


def estimate(model: str, prompt: str, system: str, max_tokens: int) -> float:
    """Worst case before the call: ~3 chars per input token and the full output allowance."""
    return cost(model, (len(prompt) + len(system)) // 3 + 1, max_tokens)


def _credstore_get(ref: str, cfg=None) -> str | None:
    try:
        from .credstore import open_credential_store
        s = open_credential_store(cfg).get(ref)
        return s.reveal() if s else None
    except Exception:  # noqa: BLE001 - no store, no key file, no cryptography: treated as "no key"
        return None


def api_key(provider: str, cfg=None) -> str:
    v = os.environ.get(KEY_ENV[provider], "").strip()
    if v:
        return v
    v = (_credstore_get(f"llm/{provider}", cfg) or "").strip()
    if v:
        return v
    raise LLMError(provider, "MissingAPIKey")


def _base(default: str, cfg=None) -> str:
    return str(setting("JOBAI_LLM_BASE_URL", "llm_base_url", cfg, default)).rstrip("/")


def _post(url: str, body: dict, headers: dict, timeout: float) -> dict:
    r = httpx.post(url, json=body, headers=headers, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _anthropic_effort(model: str) -> dict:
    """Low effort for the 5.x family (keeps the reply inside max_tokens); older models reject the field."""
    return {"output_config": {"effort": "low"}} if re.match(r"claude-(haiku|sonnet|opus)-5", model) else {}


def call_anthropic(prompt: str, system: str, json_mode: bool, max_tokens: int, model: str, cfg=None):
    """Returns (text, input_tokens, output_tokens). Uses the anthropic SDK only if it is installed."""
    key = api_key("anthropic", cfg)
    system = (system + "\n\n" + JSON_NOTE).strip() if json_mode else system
    messages = [{"role": "user", "content": prompt}]
    extra = _anthropic_effort(model)
    try:
        import anthropic  # optional; never a hard dependency
    except ImportError:
        anthropic = None
    if anthropic is not None:
        client = anthropic.Anthropic(api_key=key, timeout=60, max_retries=1)
        kw = {"system": system} if system else {}
        resp = client.messages.create(model=model, max_tokens=max_tokens, messages=messages,
                                      **kw, **({"extra_body": extra} if extra else {}))
        if getattr(resp, "stop_reason", None) == "refusal":
            raise LLMError("anthropic", "Refusal")
        text = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text")
        u = resp.usage
        return text, int(getattr(u, "input_tokens", 0) or 0), int(getattr(u, "output_tokens", 0) or 0)
    body = {"model": model, "max_tokens": max_tokens, "messages": messages, **extra}
    if system:
        body["system"] = system
    data = _post(ANTHROPIC_URL, body, {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION,
                                       "content-type": "application/json"}, 60)
    if data.get("stop_reason") == "refusal":
        raise LLMError("anthropic", "Refusal")
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    u = data.get("usage", {}) or {}
    return text, int(u.get("input_tokens", 0) or 0), int(u.get("output_tokens", 0) or 0)


def _chat_messages(prompt: str, system: str) -> list[dict]:
    return ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]


def call_openai(prompt: str, system: str, json_mode: bool, max_tokens: int, model: str, cfg=None):
    key = api_key("openai", cfg)
    system = (system + "\n\n" + JSON_NOTE).strip() if json_mode else system
    body = {"model": model, "messages": _chat_messages(prompt, system), "max_completion_tokens": max_tokens}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    data = _post(_base(OPENAI_BASE, cfg) + "/v1/chat/completions", body,
                 {"Authorization": f"Bearer {key}", "content-type": "application/json"}, 60)
    text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    u = data.get("usage", {}) or {}
    return text, int(u.get("prompt_tokens", 0) or 0), int(u.get("completion_tokens", 0) or 0)


def call_ollama(prompt: str, system: str, json_mode: bool, max_tokens: int, model: str, cfg=None):
    body = {"model": model, "messages": _chat_messages(prompt, system), "stream": False,
            "options": {"num_predict": max_tokens, "temperature": 0.2}}
    if json_mode:
        body["format"] = "json"
    data = _post(_base(OLLAMA_BASE, cfg) + "/api/chat", body, {"content-type": "application/json"}, 180)
    text = (data.get("message") or {}).get("content") or ""
    return text, int(data.get("prompt_eval_count", 0) or 0), int(data.get("eval_count", 0) or 0)


CALLS = {"anthropic": call_anthropic, "openai": call_openai, "ollama": call_ollama}
