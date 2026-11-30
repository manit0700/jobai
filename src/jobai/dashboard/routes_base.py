"""Shared plumbing for the dashboard's route modules (routes_jobs.py, routes_settings.py, routes_agents.py).

A `Routes` group records routes when its module is imported and adds them to an app later, behind the dashboard login:
`register(app, authed)` calls `app.add_api_route(path, fn, methods=[method], dependencies=[Depends(authed)], ...)` for each, which is
what `@app.get(path, dependencies=[Depends(authed)])` does. The routes land directly on the app, in declaration order, so the app's
route table and matching are the same as when they were written in app.py. (FastAPI's include_router is not used: it wraps a router
instead of copying its routes.)"""
from __future__ import annotations

import sys
from typing import Callable

from fastapi import Depends, FastAPI


def current_app():
    """The dashboard app module (jobai.dashboard.app) as it is now. Route handlers read `store`, `cfg`, `_fetcher` and `_agents_cache`
    from it on every call: tests reload that module (a new store, an empty cache) and patch `cfg` and `_fetcher` on it."""
    return sys.modules[__package__ + ".app"]


class Routes:
    def __init__(self) -> None:
        self._routes: list[tuple[str, str, Callable, dict]] = []

    def get(self, path: str, **kw):
        return self._add("GET", path, kw)

    def post(self, path: str, **kw):
        return self._add("POST", path, kw)

    def _add(self, method: str, path: str, kw: dict):
        def deco(fn: Callable) -> Callable:
            self._routes.append((method, path, fn, kw))
            return fn
        return deco

    def register(self, app: FastAPI, authed: Callable) -> None:
        """Add every route to `app`, each needing the dashboard login."""
        for method, path, fn, kw in self._routes:
            app.add_api_route(path, fn, methods=[method], dependencies=[Depends(authed)], **kw)
