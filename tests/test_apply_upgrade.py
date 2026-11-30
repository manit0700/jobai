from datetime import date, timedelta

from jobai.answers import build_profile, resolve
from jobai.applier import NOT_COVER
from jobai.config import load_config
from jobai.legit import check_legit, is_closed
from jobai.resume import file_title
from jobai.sourcing import detect_ats, parse_speedy
from tests.tooling import needs_resume_tools    # skipped without tectonic and poppler


def prof():
    return build_profile(load_config())


def test_other_links_gets_portfolio_and_twitter_stays_blank():
    p = prof()
    a = resolve({"type": "text", "label": "Other Links", "name": "urls[Other]", "options": [], "required": False}, p)
    assert a and a.value == "https://alex.example.com"
    assert resolve({"type": "text", "label": "Twitter URL", "name": "twitter", "options": [], "required": False}, p) is None
    assert resolve({"type": "text", "label": "Portfolio URL", "name": "p", "options": [], "required": False}, p).value == "https://alex.example.com"


def test_how_heard_options_listing_facebook_still_answers():
    a = resolve({"type": "select", "label": "How did you hear about us?", "name": "h", "options": ["Facebook", "LinkedIn", "Other"], "required": True}, prof())
    assert a and a.value == "LinkedIn"


def test_cover_letter_slots_but_not_transcripts():
    assert NOT_COVER.search("Upload your transcript")
    assert not NOT_COVER.search("Attach")
    assert not NOT_COVER.search("Additional documents")


def test_resume_file_name_is_name_and_role():
    assert file_title("Alex Example - Software Engineer, New Grad / 2027: Backend") == "Alex Example - Software Engineer, New Grad 2027 Backend"
    assert file_title("") == "Role"


def test_legit_screen():
    ok = check_legit("Acme", "Software Engineer I", "https://boards.greenhouse.io/acme/jobs/1", "Build APIs in Python.")
    assert ok.ok
    assert not check_legit("Acme", "Software Engineer", "http://boards.greenhouse.io/acme/jobs/1", "x").ok
    assert not check_legit("Acme", "Software Engineer", "https://bit.ly/abc", "x").ok
    assert not check_legit("Acme", "Software Engineer", "https://acme.com/j/1", "Send a gift card to start. Contact us on Telegram to interview").ok
    assert not check_legit("Acme", "Software Engineer", "https://acme.com/j/1", "Please email your resume to hr.acme@" + "gmail.com").ok
    assert not check_legit("Revature", "Software Engineer", "https://revature.com/j/1", "Python").ok
    assert not check_legit("Acme", "URGENT HIRING Software Engineer", "https://acme.com/j/1", "Python").ok


def test_closed_postings_detected():
    assert is_closed("Sorry, this position has been filled.")
    assert is_closed("This job is no longer accepting applications")
    assert not is_closed("We are hiring a Software Engineer to build APIs.")


def test_speedy_rows_parse_with_age_and_direct_link():
    md = ('| Company | Position | Location | Salary | Posting | Age |\n|---|---|---|---|---|---|\n'
          '| <a href="https://www.glimmerfall.example"><strong>Glimmerfall</strong></a> | Software Engineer I - Payments | San Francisco, CA | $150k/yr | '
          '<a href="https://job-boards.greenhouse.io/glimmerfall/jobs/1000000002"><img src="x" alt="Apply"/></a> | 2d |\n'
          '| <a href="https://x.com"><strong>Foo</strong></a> | Mechanical Engineer | Austin, TX | $1 | <a href="https://foo.com/j/1">a</a> | 1d |\n'
          '| <a href="https://y.com"><strong>Bar</strong></a> | Backend Engineer, New Grad | Remote in London, UK | $1 | <a href="https://bar.com/j/2">a</a> | 1d |\n')
    rows = parse_speedy(md, today=date(2026, 11, 15))
    assert len(rows) == 1
    r = rows[0]
    assert r["company"] == "Glimmerfall" and r["ats"] == "greenhouse" and r["posted"] == (date(2026, 11, 15) - timedelta(days=2)).isoformat()


def test_ats_detection_reclassifies_old_other_rows():
    assert detect_ats("https://apply.workable.com/wrenhire-dot-a-i/j/A1B2C3D4E5/apply") == "workable"
    assert detect_ats("https://ats.rippling.com/oxmere-health/jobs/1") == "rippling"
    assert detect_ats("https://jobs.lakeview.com/job/springfield/software-engineer-1/12345") == "other"


@needs_resume_tools
def test_cover_letter_pdf_is_named_and_one_page(tmp_path):
    import subprocess
    from jobai import coverletter
    from jobai.store import SqliteStore
    cfg = load_config()
    job = {"id": "cl1", "title": "Software Engineer, New Grad", "company": "Acme", "description": "Build Python APIs."}
    edits = {"projects": [{"name": "TripWeaver"}, {"name": "ShiftSwap"}]}
    pdf = coverletter.write(SqliteStore(str(tmp_path / "s.db")), cfg, job, edits, workdir=tmp_path)
    assert pdf.endswith("Alex Example - Software Engineer, New Grad Cover Letter.pdf")
    info = subprocess.run(["pdfinfo", pdf], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    import re
    assert re.search(r"Pages:\s+1\b", info)
    text = subprocess.run(["pdftotext", pdf, "-"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    assert "Dear Hiring Team" in text and "Acme" in text and "TripWeaver" in text
    assert not any(w in text.lower() for w in ("visa", "sponsor"))
