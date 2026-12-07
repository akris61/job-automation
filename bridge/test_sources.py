import json

import httpx
import pytest
from test_bridge import TEST_CFG, b, clean  # noqa: F401

import eligibility as e
import sources as s

CFG = lambda n: TEST_CFG[n]  # noqa: E731
G = (2027, 5)
DESC = "About the role\n" + "Build Python services with our team. " * 12


@pytest.mark.parametrize("title,text,want", [
    ("SWE New Grad 2027", "", "eligible"), ("SWE New Grad 2026", "", "ineligible"), ("SWE 2026/2027", "", "eligible"),
    ("SWE", "Graduating between December 2026 and June 2027.", "eligible"),
    ("SWE", "Graduating between December 2025 and August 2026.", "ineligible"),
    ("SWE", "Must graduate by June 2027.", "eligible"), ("SWE", "Must graduate by December 2026.", "ineligible"),
    ("SWE", "Expected graduation date of Spring 2027", "eligible"), ("SWE", "Graduation date after January 2027", "eligible"),
    ("SWE", "Class of 2026 only", "ineligible"), ("SWE", "Class of 2027", "eligible"), ("SWE", "Graduating in 2028", "ineligible"),
    ("SWE", "You must have already graduated.", "ineligible"), ("SWE", "Founded by 2021 graduates.", "unstated"),
    ("SWE", "Build things.", "unstated"), ("SWE", "Graduating December 2026", "ineligible")])
def test_graduation(title, text, want):
    got = e.graduation(title, text, G)[0]
    assert got == want


@pytest.mark.parametrize("title,text,bad", [
    ("ML Engineer, PhD", "", True), ("ML Engineer (BS/MS/PhD)", "", False),
    ("ML Engineer", "PhD in Computer Science required", True), ("ML Engineer", "Master's degree in CS", True),
    ("ML Engineer", "Bachelor's or Master's degree in CS required", False), ("ML Engineer", "Master's degree preferred", False),
    ("ML Engineer", "Requirements\nBS in CS\nPreferred\nPhD in CS required for research", False),
    ("ML Engineer", "Work with our PhDs daily", False)])
def test_degree(title, text, bad):
    assert bool(e.degree(title, text)) is bad


def test_experience():
    job = {"title": "Software Engineer", "full_description": "Requires 3+ years of experience in software development"}
    assert "experience" in e.reject(job, CFG)
    job["full_description"] = "0-2 years of software development experience"
    assert e.reject(job, CFG) is None


def test_keys_ignore_tracking_and_hosts():
    assert s.key("https://boards.greenhouse.io/a/jobs/12?gh_src=x") == s.key("https://job-boards.greenhouse.io/a/jobs/12") == s.key("https://a.com/jobs?gh_jid=12")
    assert s.key("https://a.wd1.myworkdayjobs.com/en-US/x/job/NY/Dev_R123-1/apply") == s.key("https://a.wd1.myworkdayjobs.com/x/job/NY/Dev_R123")
    assert s.key("https://a.com/job?id=1&utm_source=z") != s.key("https://a.com/job?id=2")


@pytest.mark.parametrize("u", ["http://127.0.0.1/x", "http://localhost:5678/", "http://169.254.169.254/latest", "file:///etc/passwd", "http://10.0.0.1/", "https://u:p@example.com/"])
def test_private_addresses_are_refused(u):
    with pytest.raises((s.Unsafe, httpx.ConnectError)):
        s._public(u)


def test_redirect_to_private_address_is_refused(monkeypatch):
    real = s._public
    monkeypatch.setattr(s, "_public", lambda u: None if "example" in u else real(u))
    c = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(302, headers={"location": "http://127.0.0.1:8002/score"})))
    assert s.verify(c, "https://example.com/j")["why"] == "unsafe URL"


def feed_client(monkeypatch, title="Software Engineer, New Grad 2027", content=DESC, code=200):
    monkeypatch.setattr(s, "_public", lambda u: None)
    seen = []

    def handler(r):
        u = str(r.url)
        seen.append(u)
        if "new-grad-jobs.json" in u:
            return httpx.Response(200, json={"jobs": [{"company": "Acme", "title": title, "location": "New York, NY", "posted": b.now()[:10],
                                                       "listingUrl": "https://boards.greenhouse.io/acme/jobs/7?gh_src=x"}]})
        if "listings.json" in u:
            return httpx.Response(200, json=[{"active": True, "is_usa": True, "apply_url": "https://job-boards.greenhouse.io/acme/jobs/7", "title": title,
                                              "company": "Acme", "locations": ["New York, NY"], "date_posted": None}])
        if "boards-api.greenhouse.io" in u:
            return httpx.Response(code, json={"title": title, "content": content, "location": {"name": "New York, NY"}, "first_published": b.now(), "company_name": "Acme"})
        return httpx.Response(500)
    return httpx.Client(transport=httpx.MockTransport(handler)), seen


@pytest.fixture
def small(monkeypatch, tmp_path):
    cfg = json.loads(json.dumps(TEST_CFG["sources"]))
    cfg["boards"] = {}
    monkeypatch.setitem(TEST_CFG, "sources", cfg)
    c = b.conn()
    s.tables(c)
    for t in ("feed_jobs", "feed_seen", "feed_runs", "feed_state", "feed_boards"):
        c.execute(f"DELETE FROM {t}")
    c.commit()
    return c, tmp_path / "none.jsonl"


def test_run_stores_once_and_is_incremental(monkeypatch, small):
    c, log = small
    client, seen = feed_client(monkeypatch)
    out = s.run(c, b.db, CFG, log, client)
    assert out["results"] == {"eligible": 1} and out["sources"]["agnikulu"]["error"] == "HTTP 500"
    j = dict(c.execute("SELECT * FROM jobs").fetchone())
    assert j["company"] == "Acme" and j["full_description"] and j["application_url"].startswith("https://job-boards.greenhouse.io/acme")
    assert b.apply_url(j) and j["tailored_resume_path"] is None
    rep = s.report(c)
    assert rep["applyguy"]["eligible"] == rep["tarive"]["eligible"] == 1 and rep["applyguy"]["unique_eligible"] == 0
    seen.clear()
    assert s.run(c, b.db, CFG, log, client)["results"] == {}
    assert not any("boards-api" in u for u in seen)


def test_applied_jobs_and_prior_log_are_duplicates(monkeypatch, small):
    c, log = small
    log.write_text(json.dumps({"company": "Acme", "role": "Software Engineer, New Grad 2027"}))
    client, _ = feed_client(monkeypatch)
    assert s.run(c, b.db, CFG, log, client)["results"] == {"duplicate": 1}


@pytest.mark.parametrize("kw,status", [({"code": 404}, "dead"), ({"code": 500}, "error"), ({"content": DESC + "\nMaster's degree in CS required"}, "ineligible"),
                                       ({"title": "Senior Software Engineer"}, "filtered")])
def test_bad_postings_are_not_stored(monkeypatch, small, kw, status):
    c, log = small
    client, _ = feed_client(monkeypatch, **kw)
    assert s.run(c, b.db, CFG, log, client)["results"] == {status: 1}
    assert c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_enqueue_uses_the_standard_resume_and_approves_nothing(monkeypatch, tmp_path):
    b.add_job("https://boards.greenhouse.io/acme/jobs/1", "Software Engineer")
    c = b.conn()
    c.execute("UPDATE jobs SET full_description='Python APIs', company='Acme', location='New York, NY', posted_at=?", (b.now(),))
    c.execute("INSERT INTO job_scores VALUES (?,?,?,?,?,?,?)", ("https://boards.greenhouse.io/acme/jobs/1", "software-engineering", 90, "x",
              json.dumps({"reason": "", "missing": [], "unknown": []}), "h", b.now()))
    c.commit()
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"x")
    monkeypatch.setattr(b, "base_resume", lambda cat: pdf)
    assert len(b.enqueue_standard()["queued"]) == 1
    row = c.execute("SELECT * FROM review_queue").fetchone()
    assert row["status"] == "pending" and row["pdf_path"] == str(pdf)
    assert c.execute("SELECT tailored_resume_path FROM jobs").fetchone()[0] is None
    assert b.enqueue_standard()["queued"] == []


@pytest.mark.parametrize("loc,ok", [("Copenhagen", False), ("Dubai, United Arab Emirates", False), ("Oslo", False), ("Remote - Canada", False), ("Medellin, Antioquia", False),
                                    ("San Francisco", True), ("Remote (US)", True), ("Chicago, IL, US", True), ("Remote", True), ("US-WA-Bellevue", True), ("Austin, Texas", True)])
def test_us_only(loc, ok):
    assert e.in_us(loc) is ok


@pytest.mark.parametrize("d,bad", [
    ("- Bachelor's degree plus 5+ years relevant technical experience (or 3+ years with a Master's)", True), ("- 5+ years in presales", True),
    ("We're looking for a Staff Engineer that will", True), ("Active TS/SCI and the ability to maintain access", True), ("three years of experience in the job offered", True),
    ("- 1-3 years of experience", False), ("Ability to obtain a Secret clearance", False), ("Nice to have: 5+ years of Go", False), ("2+ years or 5+ years", False),
    ("You will work with our senior engineers and lead projects", False)])
def test_hard_requirements(d, bad):
    import eligibility
    assert bool(eligibility.hard_requirements(d, 2)) is bad


def test_entry_level_needs_evidence():
    import eligibility as e
    assert e.entry_level({"title": "Jr Software Developer"}) and e.entry_level({"title": "Software Engineer I"}) and e.entry_level({"title": "SWE", "full_description": "0-2 years"})
    assert not e.entry_level({"title": "Infrastructure Engineer", "full_description": "Strong Go. In this role I build things."})


def test_gh_jid_is_resolved_only_by_a_board_that_has_the_job(monkeypatch):
    monkeypatch.setattr(s, "fetch", lambda c, u, *a, **k: httpx.Response(200 if u.endswith("/acme/jobs/12") else 404))
    assert s.greenhouse_link(None, "https://www.acme.com/jobs?gh_jid=12") == "https://job-boards.greenhouse.io/acme/jobs/12"
    assert s.greenhouse_link(None, "https://jobs.acmecareers.com/x?gh_jid=12") == "https://job-boards.greenhouse.io/acme/jobs/12"
    assert s.greenhouse_link(None, "https://other.com/jobs?gh_jid=12") is None and s.greenhouse_link(None, "https://acme.com/jobs") is None


def test_identity_sees_through_board_names_and_spellings():
    import matching as m
    d = "We build things. " * 40
    j = lambda c, t="Member of Technical Staff - Applied AI", d=d: {"company": c, "title": t, "full_description": d}  # noqa: E731
    assert m.identity(j("Atoms", d="")) & m.identity(j("ATOMS Careers page", d="")) and m.identity(j("Brain Co.", d="")) & m.identity(j("brainco", d=""))
    assert m.identity(j("Acme")) & m.identity(j("Totally Different Name"))  # same title and text
    assert not m.identity(j("Acme")) & m.identity(j("Acme", "Data Engineer", "Other text " * 60))
    assert m.identity(j("Acme", "A", "Req ID: 42735")) & m.identity(j("Acme Inc", "B", "Requisition ID 42735"))
