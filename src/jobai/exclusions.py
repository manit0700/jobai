"""Exclusions: companies and sites the apply run never applies to.

The lists themselves stay where the picker and the Learning agent already read them (settings 'blocked_companies' and 'blocked_hosts',
plain lists of names). This module adds what those lists could not say:

* matching that ignores case and spacing on both sides ("ACME  Corp" excludes a job stored as "Acme Corp");
* who added each entry and when (setting 'exclusions_meta': {"company"|"host": {key: {"value", "by", "at", "source"}}});
* owner removals that stick (setting 'exclusions_removed', same shape): the Learning agent never re-adds an entry the owner removed,
  until the owner adds it again themselves;
* the apply-time check for jobs already in Ready to Submit (`drop_excluded`), which only skips them for the run and records why on the job
  (`excluded_skip`), never changing their status, hold or anything else they hold.

Every owner add or remove writes an `exclusion_changed` audit event with by and at."""
from __future__ import annotations

from typing import Callable

from .improve import host_of
from .store import now_iso, update_job

SETTINGS = {"company": "blocked_companies", "host": "blocked_hosts"}
META = "exclusions_meta"
REMOVED = "exclusions_removed"
LEARNED_BY = "Learning agent"


def norm_company(name) -> str:
    """Case- and whitespace-insensitive company key: 'ACME  corp ' and 'Acme Corp' are the same."""
    return " ".join(str(name or "").split()).casefold()


def norm_host(value) -> str:
    v = str(value or "").strip().lower()
    h = host_of(v) if "://" in v else v.split("/")[0].split(":")[0]
    h = h.rstrip(".")
    return h[4:] if h.startswith("www.") else h


def key(kind: str, value) -> str:
    return norm_host(value) if kind == "host" else norm_company(value)


def listed(store, kind: str) -> list[str]:
    return [str(v) for v in (store.get_setting(SETTINGS[kind], []) or []) if str(v).strip()]


def keys(store, kind: str) -> set[str]:
    return {key(kind, v) for v in listed(store, kind)}


def _book(store, name: str) -> dict:
    raw = store.get_setting(name, {}) or {}
    return {k: dict(raw.get(k) or {}) for k in SETTINGS}


def removed_by_owner(store, kind: str, value) -> bool:
    return key(kind, value) in _book(store, REMOVED)[kind]


def matcher(store) -> Callable[[dict], dict | None]:
    """A function job -> {"kind", "value", "why"} for an excluded job, else None. Reads the lists once."""
    cos = {key("company", v): v for v in listed(store, "company")}
    hosts = {key("host", v): v for v in listed(store, "host")}

    def check(job: dict) -> dict | None:
        c = norm_company(job.get("company"))
        if c and c in cos:
            return {"kind": "company", "value": cos[c], "why": f"excluded by the owner: company {cos[c]}"}
        h = norm_host(job.get("apply_url") or job.get("url") or "")
        if h and h in hosts:
            return {"kind": "host", "value": hosts[h], "why": f"excluded by the owner: site {hosts[h]}"}
        return None
    return check


def job_exclusion(store, job: dict) -> dict | None:
    return matcher(store)(job)


def _write(store, kind: str, values: list[str]) -> None:
    store.set_setting(SETTINGS[kind], sorted(values, key=str.lower) if kind == "company" else values)


def add(store, kind: str, value: str, by: str, source: str = "owner", limit: int | None = None) -> bool:
    """Add one entry. Returns False when an equivalent entry is already listed. An owner add clears an earlier owner removal."""
    k, at = key(kind, value), now_iso()
    cur = listed(store, kind)
    changed = k not in {key(kind, v) for v in cur}
    if changed:
        if limit is not None and len(cur) >= limit:
            raise OverflowError(kind)
        _write(store, kind, cur + [value])
        meta = _book(store, META)
        meta[kind][k] = {"value": value, "by": str(by)[:200], "at": at, "source": source}
        store.set_setting(META, meta)
    if source == "owner":
        rem = _book(store, REMOVED)
        if rem[kind].pop(k, None) is not None:
            store.set_setting(REMOVED, rem)
    if changed:
        store.add_event(None, "exclusion_changed", by=str(by)[:200], at=at, action="add", list=kind, value=value[:200], source=source)
    return changed


def remove(store, kind: str, value: str, by: str) -> bool:
    """The owner removes one entry (any spelling of it). The removal is remembered so the Learning agent does not add it back."""
    k, at = key(kind, value), now_iso()
    cur = listed(store, kind)
    keep = [v for v in cur if key(kind, v) != k]
    changed = len(keep) != len(cur)
    if changed:
        _write(store, kind, keep)
        meta = _book(store, META)
        if meta[kind].pop(k, None) is not None:
            store.set_setting(META, meta)
        rem = _book(store, REMOVED)
        rem[kind][k] = {"value": value, "by": str(by)[:200], "at": at}
        store.set_setting(REMOVED, rem)
        store.add_event(None, "exclusion_changed", by=str(by)[:200], at=at, action="remove", list=kind, value=value[:200], source="owner")
    return changed


def learned_add(store, kind: str, value: str, limit: int) -> bool:
    """The Learning agent's add: refused when the owner removed this entry, or when the list is full."""
    if not value or removed_by_owner(store, kind, value) or len(listed(store, kind)) >= limit:
        return False
    try:
        return add(store, kind, value, by=LEARNED_BY, source="learning")
    except OverflowError:
        return False


def view(store) -> dict:
    """Each listed entry with who added it and when (unknown for entries made before this was recorded), plus the owner's removals."""
    meta, rem = _book(store, META), _book(store, REMOVED)
    out = {}
    for kind in SETTINGS:
        rows = [{"value": v, **{f: (meta[kind].get(key(kind, v)) or {}).get(f) for f in ("by", "at", "source")}} for v in listed(store, kind)]
        out[kind] = sorted(rows, key=lambda r: r["value"].lower())
    out["removed"] = {kind: sorted(rem[kind].values(), key=lambda r: str(r.get("at") or ""), reverse=True) for kind in SETTINGS}
    return out


def drop_excluded(store, jobs: list[dict]) -> list[dict]:
    """Jobs from the Ready to Submit pool that are now excluded are left out of this run. Their stored record keeps its status, hold and
    approval; only `excluded_skip` records why (written once per reason, with an `exclusion_skipped` event), and it is cleared when the
    exclusion is lifted, so the job is picked again exactly as it was."""
    check = matcher(store)
    out = []
    for j in jobs:
        hit = check(j)
        prev = j.get("excluded_skip") if isinstance(j.get("excluded_skip"), dict) else None
        if hit:
            if not prev or prev.get("why") != hit["why"]:
                rec = {**hit, "at": now_iso()}
                update_job(store, j["id"], excluded_skip=rec)
                store.add_event(j["id"], "exclusion_skipped", company=j.get("company"), title=j.get("title"), status=j.get("status"), why=hit["why"])
            continue
        if prev:
            update_job(store, j["id"], excluded_skip=None)
            j = {**j, "excluded_skip": None}
        out.append(j)
    return out
