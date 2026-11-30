"""Analytics JSON API for the dashboard: GET /api/analytics/summary (shape and definitions in jobai.analytics).

Registered on the dashboard app with `register(app, get_store, authed, cfg)`, like owner_api. Read-only; the dashboard login (`authed`) guards it."""
from __future__ import annotations

from typing import Callable

from fastapi import Depends, FastAPI

from .. import analytics


def register(app: FastAPI, get_store: Callable, authed: Callable, cfg) -> None:
    @app.get("/api/analytics/summary", dependencies=[Depends(authed)])
    def analytics_summary():
        try:
            store = get_store()
        except Exception as e:  # noqa: BLE001 - a store that cannot be opened is reported, never filled in
            return analytics.unavailable("store", e)
        return analytics.summary(store, cfg)
