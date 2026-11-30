"""Optional LLM access behind a pluggable provider (see llm_providers.py for the selection rules).
Used only where judgment is needed: strategist, free-text answers, interview prep.
Resume tailoring is deterministic and does not call a model.

Provider `none` (the fresh-install default) makes every call return None; `vertex` is the original
Vertex AI Gemini path, billed to the Google Cloud credit, kept unchanged and selected automatically
when GCP_PROJECT is set and JOBAI_LLM_PROVIDER is not. Paid providers are gated by budget.py;
ollama and none are free and never counted. Errors are reported as provider + error class only."""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess

import httpx

from . import budget
from . import llm_providers as P
from .config import Config

log = logging.getLogger("jobai.llm")

MODEL_DEFAULT = "gemini-3.5-flash-lite"
LOCATION = "global"          # the 3.x models are served from the global endpoint in this project
# USD per 1M tokens (input, output). Unknown models use the pessimistic fallback.
PRICES = {}                  # unknown prices fall back to the pessimistic estimate below
FALLBACK_PRICE = (1.00, 5.00)
BUDGET_REFUSED = "budget cap reached; LLM call refused"


def _token() -> str:
    try:
        import google.auth
        import google.auth.transport.requests
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(google.auth.transport.requests.Request())
        return creds.token
    except Exception:
        gcloud = shutil.which("gcloud") or "gcloud"            # gcloud.cmd on Windows: CreateProcess does not apply PATHEXT to a bare name
        return subprocess.run([gcloud, "auth", "print-access-token"], capture_output=True, text=True,
                              check=True, encoding="utf-8", errors="replace").stdout.strip()


def _cost(model: str, tin: int, tout: int) -> float:
    pin, pout = PRICES.get(model, FALLBACK_PRICE)
    return (tin * pin + tout * pout) / 1_000_000


class BudgetRefused(RuntimeError):
    def __init__(self):
        super().__init__(BUDGET_REFUSED)


def _vertex(store, cfg: Config, prompt: str, system: str, json_mode: bool, max_tokens: int, model: str) -> str:
    """The original Gemini call, unchanged."""
    if not budget.allow_paid(store, extra=0.02):
        raise BudgetRefused()
    host = "aiplatform.googleapis.com" if LOCATION == "global" else f"{LOCATION}-aiplatform.googleapis.com"
    url = (f"https://{host}/v1/projects/{cfg.gcp_project}"
           f"/locations/{LOCATION}/publishers/google/models/{model}:generateContent")
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": max_tokens, "temperature": 0.2,
                             **({"responseMimeType": "application/json"} if json_mode else {})},
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    r = httpx.post(url, json=body, headers={"Authorization": f"Bearer {_token()}"}, timeout=60)
    r.raise_for_status()
    data = r.json()
    u = data.get("usageMetadata", {})
    budget.add_llm(store, _cost(model, u.get("promptTokenCount", 0), u.get("candidatesTokenCount", 0)))
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts)


def _other(store, cfg: Config, provider: str, prompt: str, system: str, json_mode: bool,
           max_tokens: int, model: str | None) -> str:
    m = P.model_for(provider, cfg, model)
    paid = not P.is_free(provider)
    if paid and not budget.allow_paid(store, extra=max(0.02, P.estimate(m, prompt, system, max_tokens))):
        raise BudgetRefused()
    text, tin, tout = P.CALLS[provider](prompt, system, json_mode, max_tokens, m, cfg)
    if paid:
        budget.add_llm(store, P.cost(m, tin, tout))
    return text


def _safe(provider: str, e: Exception) -> Exception:
    """Map any failure to provider + error class (+ HTTP status). Nothing from the message survives."""
    if isinstance(e, (P.LLMError, BudgetRefused)):
        return e
    status = getattr(getattr(e, "response", None), "status_code", None)
    return P.LLMError(provider, type(e).__name__, status if isinstance(status, int) else None)


def generate(store, cfg: Config, prompt: str, system: str = "", json_mode: bool = False,
             max_tokens: int = 1024, model: str | None = None) -> str:
    """One model call. Refuses (BudgetRefused, a RuntimeError) when the spend cap is reached, raises
    LLMDisabled for provider none, and re-raises any other failure as LLMError."""
    provider = P.provider_name(cfg)
    if provider == "none":
        raise P.LLMDisabled()
    try:
        if provider == "vertex":
            return _vertex(store, cfg, prompt, system, json_mode, max_tokens,
                           model or str(P.setting("JOBAI_LLM_MODEL", "llm_model", cfg, MODEL_DEFAULT)))
        return _other(store, cfg, provider, prompt, system, json_mode, max_tokens, model)
    except Exception as e:  # noqa: BLE001 - strip anything that could carry a key, URL or body
        safe = _safe(provider, e)
        if safe is e:
            raise
        raise safe from None


def generate_json(store, cfg: Config, prompt: str, system: str = "", **kw) -> dict:
    text = generate(store, cfg, prompt, system, json_mode=True, **kw)
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        return json.loads(text)
    except ValueError:
        raise P.LLMError(P.provider_name(cfg), "InvalidJSON") from None


def try_json(store, cfg: Config, prompt: str, system: str = "", **kw) -> dict | None:
    """Best-effort LLM call: returns None (and logs once) when no provider is configured, the model is
    unreachable or the budget is spent. Every caller must have a deterministic fallback."""
    try:
        if P.provider_name(cfg) == "none":
            return None                                   # the configured state: no network, no event
        return generate_json(store, cfg, prompt, system, **kw)
    except Exception as e:  # noqa: BLE001 - degrade, never block the pipeline
        err = _safe("llm", e)
        log.warning("LLM unavailable: %s", err)
        if not store.get_setting("llm_unavailable_logged"):
            store.set_setting("llm_unavailable_logged", True)
            store.add_event(None, "llm_unavailable", error=str(err)[:200])
        return None
