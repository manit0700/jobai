"""Spend guard with a hard stop. Estimates are deliberately pessimistic (x1.5, plus per-provider
prices above list in llm.py / llm_providers.py); the limit is on estimated spend.

Limit (USD), resolved on every check:
  1. JOBAI_BUDGET_LIMIT_USD (env), else the config attribute `budget_limit_usd`, when set.
  2. Compatibility rule for the original cloud deployment: when neither is set and GCP_PROJECT is set
     in the environment, the original values apply unchanged: $300 credit, stop with $100 left, so a
     $200 cap, with Cloud Run seconds and the fixed daily cost counted. (The deploy env will carry an
     explicit JOBAI_BUDGET_LIMIT_USD later; until then this rule keeps production on today's cap.)
  3. Otherwise 0: no paid LLM call is allowed until the user sets a limit.
Free providers (ollama, none) are never gated or counted. Infrastructure (Cloud Run seconds, the fixed
daily cost) is counted only when GCP_PROJECT is set and the limit is above 0; a local install pays
for no infrastructure. Reaching the limit stops and pauses everything (hard stop); a Google Cloud
billing budget, when there is one, is the independent backstop.

`can_spend` is the general gate the pipeline checks (False only after a stop or at the limit);
`allow_paid` is the stricter gate for a paid model call (also False while the limit is 0)."""
from __future__ import annotations

import os

# Compatibility values for the original cloud deployment (rule 2 above). Not defaults for anyone else.
GCP_COMPAT_CREDIT = 300.0
GCP_COMPAT_RESERVE = 100.0
GCP_COMPAT_CAP = GCP_COMPAT_CREDIT - GCP_COMPAT_RESERVE     # 200.0
# Older names, kept for importers; the effective cap is limit(), never these.
TOTAL_CREDIT, RESERVE, HARD_CAP = GCP_COMPAT_CREDIT, GCP_COMPAT_RESERVE, GCP_COMPAT_CAP
SAFETY = 1.5                                # inflate estimates; never under-count
# Cloud Run (2 vCPU, 4 GiB) approx USD per second while a job runs.
INFRA_USD_PER_SEC = 0.00006
FIXED_DAILY_USD = 0.25                      # Firestore, Scheduler, registry, logging, margin

KEY = "budget"


def _gcp() -> bool:
    return bool(os.environ.get("GCP_PROJECT", "").strip())


def _configured_limit() -> float | None:
    raw = os.environ.get("JOBAI_BUDGET_LIMIT_USD")
    if raw is None or raw.strip() == "":
        try:
            from . import config
            raw = getattr(config, "budget_limit_usd", None)
        except Exception:  # noqa: BLE001
            raw = None
    if raw is None or str(raw).strip() == "":
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return 0.0                           # unreadable limit fails closed: no paid calls
    return v if v > 0 and v != float("inf") else 0.0


def limit() -> float:
    v = _configured_limit()
    if v is not None:
        return v
    return GCP_COMPAT_CAP if _gcp() else 0.0


def reserve() -> float:
    return GCP_COMPAT_RESERVE if _configured_limit() is None and _gcp() else 0.0


def _state(store) -> dict:
    return store.get_setting(KEY, {"llm": 0.0, "infra": 0.0, "fixed": 0.0, "calls": 0, "stopped": False})


def spent(store) -> float:
    s = _state(store)
    return round(s["llm"] + s["infra"] + s["fixed"], 4)


def remaining_credit(store) -> float:
    return round(limit() + reserve() - spent(store), 2)


def can_spend(store, extra: float = 0.0) -> bool:
    """General gate: False after a stop or at the limit. With limit 0 nothing paid can run (see
    allow_paid), so there is nothing to cap and free work continues."""
    s = _state(store)
    if s.get("stopped"):
        return False
    cap = limit()
    return True if cap <= 0 else (spent(store) + extra * SAFETY) < cap


def allow_paid(store, extra: float = 0.0) -> bool:
    """Gate for one paid model call costing up to `extra` USD (before the x1.5 safety factor)."""
    s = _state(store)
    cap = limit()
    return not s.get("stopped") and cap > 0 and (spent(store) + extra * SAFETY) < cap


def _add(store, field: str, usd: float) -> None:
    s = _state(store)
    s[field] = round(s[field] + usd * SAFETY, 6)
    cap = limit()
    total = spent_from(s)
    if (cap > 0 and total >= cap) or (cap <= 0 and total > 0):
        s["stopped"] = True
        store.add_event(None, "budget_stop", spent=total, cap=cap)
        store.set_setting("paused", True)
    store.set_setting(KEY, s)


def spent_from(s: dict) -> float:
    return round(s["llm"] + s["infra"] + s["fixed"], 4)


def add_llm(store, usd: float) -> None:
    """Record one paid call. Free providers never call this."""
    s = _state(store); s["calls"] = s.get("calls", 0) + 1; store.set_setting(KEY, s)
    _add(store, "llm", usd)


def _count_infra() -> bool:
    return _gcp() and limit() > 0


def add_infra_seconds(store, seconds: float) -> None:
    if _count_infra():
        _add(store, "infra", seconds * INFRA_USD_PER_SEC)


def add_fixed_daily(store) -> None:
    if _count_infra():
        _add(store, "fixed", FIXED_DAILY_USD)


def stop_from_gcp_budget_alert(store) -> None:
    """Called when the Cloud Billing budget (independent backstop) fires."""
    s = _state(store); s["stopped"] = True
    store.set_setting(KEY, s); store.set_setting("paused", True)
    store.add_event(None, "budget_stop", source="gcp_billing_budget")


def summary(store) -> dict:
    s = _state(store)
    cap, res = limit(), reserve()
    return {"spent": spent(store), "cap": cap, "credit_total": round(cap + res, 2),
            "credit_left_est": remaining_credit(store), "reserve": res,
            "llm": s["llm"], "infra": s["infra"], "fixed": s["fixed"],
            "llm_calls": s.get("calls", 0), "stopped": bool(s.get("stopped"))}


def from_gcp_notification(store, data: dict) -> bool:
    """Cloud Billing sends routine spend updates all day, not only alerts. Stop ONLY when the
    reported cost has actually reached the budget amount."""
    try:
        cost, limit_ = float(data.get("costAmount", 0)), float(data.get("budgetAmount", 0))
    except (TypeError, ValueError):
        return False
    store.set_setting("gcp_cost_seen", {"cost": cost, "budget": limit_})
    if limit_ > 0 and cost >= limit_:
        stop_from_gcp_budget_alert(store)
        return True
    return False
