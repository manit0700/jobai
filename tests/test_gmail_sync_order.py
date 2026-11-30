"""Gmail sync reads mail in the order it arrived and never advances its cursor past mail it has not listed. Fake Gmail only; fictional data."""
from test_gmail_recruiter import _cfg, _job, _msg, _now_ms

from jobai import gmail_sync
from jobai.store import SqliteStore


def _paged_gmail(msgs: dict, order: list[str], page: int = 100):
    """A mocked Gmail service that pages its listing like Gmail: `order` is newest first, `page` ids per page, then a nextPageToken."""
    class Exec:
        def __init__(s, v): s.v = v
        def execute(s): return s.v
    class Msgs:
        def list(s, userId, q, pageToken=None, maxResults=100):
            start = int(pageToken or 0)
            ids = order[start:start + min(page, maxResults)]
            r = {"messages": [{"id": i} for i in ids]}
            if start + len(ids) < len(order):
                r["nextPageToken"] = str(start + len(ids))
            return Exec(r)
        def get(s, userId, id, format, metadataHeaders=None): return Exec(msgs[id])
    class Users:
        def messages(s): return Msgs()
    class Svc:
        def users(s): return Users()
    return Svc()


def test_a_newer_rejection_is_not_undone_by_an_older_invitation_in_the_same_run(tmp_path, monkeypatch):
    st = SqliteStore(str(tmp_path / "o.sqlite")); st.put_job({**_job("a", "Hazelbrook Media"), "title": "Video Platform Engineer"})
    now = _now_ms()
    msgs = {"new": _msg("new", "Hazelbrook Media <jobs@hazelbrook.test>", "Video Platform Engineer", "Unfortunately we will not be moving forward with your application.", ts_ms=now),
            "old": _msg("old", "Hazelbrook Media <jobs@hazelbrook.test>", "Interview: Video Platform Engineer", "We'd like to schedule a call. Please share your availability.",
                        ts_ms=now - 3 * 86_400_000)}
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _paged_gmail(msgs, ["new", "old"]))       # Gmail lists the newest first
    gmail_sync.sync(st, _cfg())
    assert st.get_job("a")["status"] == "Rejected"


def test_a_receipt_then_an_invitation_in_one_run_both_count(tmp_path, monkeypatch):
    j = {**_job("a", "Wrenfield Optics", status="Held"), "title": "Imaging Software Engineer",
         "last_reason": "submit clicked but no confirmation seen; check manually"}
    st = SqliteStore(str(tmp_path / "r.sqlite")); st.put_job(j)
    now = _now_ms()
    msgs = {"inv": _msg("inv", "Wrenfield Optics <talent@wrenfield.test>", "Next steps", "Would you be available for a call this week?", ts_ms=now + 60_000),
            "rx": _msg("rx", "Wrenfield Optics <no-reply@greenhouse-mail.io>", "Thank you for applying to Wrenfield Optics",
                       "We've received your application.", ts_ms=now)}       # Held after Submit: the receipt must not predate the submit
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _paged_gmail(msgs, ["inv", "rx"]))
    gmail_sync.sync(st, _cfg())
    assert st.get_job("a")["status"] == "Phone Screen"          # the receipt made it Applied; the later company-level invitation then counts


def test_the_cursor_waits_until_every_listed_page_is_read(tmp_path, monkeypatch):
    """After an outage the backlog is longer than one listing: an old receipt at the end of it is read before the cursor moves."""
    j = {**_job("a", "Wrenfield Optics", status="Held"), "title": "Imaging Software Engineer",
         "last_reason": "submit clicked but no confirmation seen; check manually"}
    st = SqliteStore(str(tmp_path / "b.sqlite")); st.put_job(j)
    msgs = {f"n{i:03d}": _msg(f"n{i:03d}", f"friend{i}@example.test", f"hello {i}", "nothing about jobs") for i in range(420)}
    msgs["rx"] = _msg("rx", "Wrenfield Optics <no-reply@greenhouse-mail.io>", "Thank you for applying to Wrenfield Optics",
                      "We've received your application for Imaging Software Engineer.", ts_ms=_now_ms())
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _paged_gmail(msgs, [f"n{i:03d}" for i in range(420)] + ["rx"]))
    for _ in range(5):
        stats = gmail_sync.sync(st, _cfg())
        if stats["complete"]:
            break
        assert st.get_setting("gmail_last_sync") is None         # an unfinished backlog never moves the cursor
    assert stats["complete"] and st.get_setting("gmail_last_sync") is not None
    assert st.get_job("a")["status"] == "Applied" and st.get_job("a")["confirmed_at"]


def test_a_listing_cut_off_by_the_page_limit_is_not_complete(tmp_path, monkeypatch):
    st = SqliteStore(str(tmp_path / "p.sqlite"))
    msgs = {f"n{i}": _msg(f"n{i}", "friend@example.test", "hi", "x") for i in range(5)}
    monkeypatch.setattr(gmail_sync, "MAX_LIST_PAGES", 2)
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _paged_gmail(msgs, list(msgs), page=1))
    stats = gmail_sync.sync(st, _cfg())
    assert stats["complete"] is False and "more than" in stats["stopped"] and st.get_setting("gmail_last_sync") is None


def _html_only(mid, sender, subject, html, snippet, ts_ms):
    import base64
    m = _msg(mid, sender, subject, snippet, ts_ms=ts_ms)
    m["snippet"] = snippet
    m["payload"] = {"headers": m["payload"]["headers"], "mimeType": "multipart/alternative",
                    "parts": [{"mimeType": "text/html", "body": {"data": base64.urlsafe_b64encode(html.encode()).decode()}}]}
    return m


def test_a_rejection_sent_as_html_only_is_read_from_its_html(tmp_path, monkeypatch):
    """Many hiring systems send HTML with no text/plain part; the snippet alone (about 200 characters) misses a rejection further down."""
    pre = "Thank you for the time you invested in our process and for your patience over the past several weeks. " * 3
    html = (f"<html><head><style>p{{color:red}}</style></head><body><p>Dear Alex,</p><p>{pre}</p>"
            "<p>After careful consideration, we have decided to move forward with other candidates.</p></body></html>")
    st = SqliteStore(str(tmp_path / "h.sqlite")); st.put_job({**_job("a", "Example Co"), "title": "Platform Engineer"})
    msgs = {"1": _html_only("1", "Example Co <no-reply@example.test>", "Your application with Example Co", html, "Dear Alex, " + pre[:150], _now_ms())}
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _paged_gmail(msgs, ["1"]))
    gmail_sync.sync(st, _cfg())
    assert st.get_job("a")["status"] == "Rejected"


def test_html_text_drops_styles_and_decodes_entities():
    assert gmail_sync._html_text("<style>x{}</style><p>We&rsquo;d like to <b>schedule</b> a call</p><p>Thanks</p>") == "We’d like to schedule a call\nThanks"
