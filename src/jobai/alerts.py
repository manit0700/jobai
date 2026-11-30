"""Alerts: events of kind 'alert' that something needs the owner's attention. Nothing is sent anywhere (no mail, no push): the dashboard and the
run report read them from the audit trail. Severity is 'critical' (a submission may exist without a record, or the run broke) or 'warning'."""
from __future__ import annotations

SEVERITIES = ("critical", "warning", "info")


def alert(store, severity: str, code: str, text: str, job: dict | None = None) -> None:
    """Record an alert. Never raises: an alert about a failing store must not become a second failure."""
    try:
        store.add_event((job or {}).get("id"), "alert", severity=severity if severity in SEVERITIES else "warning", code=code, text=str(text)[:300],
                        company=(job or {}).get("company"), title=(job or {}).get("title"))
    except Exception:  # noqa: BLE001
        pass


def recent(store, limit: int = 50, severity: str | None = None) -> list[dict]:
    rows = [e for e in store.list_events(1000) if e.get("kind") == "alert" and (severity is None or e.get("severity") == severity)]
    return rows[:limit]
