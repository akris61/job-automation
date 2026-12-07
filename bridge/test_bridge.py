import json
import os
import sys
import tempfile
from pathlib import Path

os.environ["APPLYPILOT_DIR"] = tempfile.mkdtemp()
os.environ["GEMINI_API_KEY"] = "test"
sys.path.insert(0, str(Path(__file__).parent))
import bridge as b  # noqa: E402
import yaml  # noqa: E402

TEST_CFG = {
    "categories": yaml.safe_load((b.ROOT / "config/categories.yaml").read_text()),
    "resumes": {"resumes": {"software-engineering": "software-engineering/base.pdf"}},
    "industries": {"include": [], "exclude": []},
    "filters": yaml.safe_load((b.ROOT / "config/filters.yaml").read_text()),
    "sources": yaml.safe_load((b.ROOT / "config/sources.yaml").read_text()),
    "scoring": yaml.safe_load((b.ROOT / "config/scoring.yaml").read_text()),
    "candidate": {"graduation": "May 2027", "degree": "B.S. CS (undergraduate)"},
    "settings": {**yaml.safe_load((b.ROOT / "config/settings.yaml").read_text()), "allow_real_submissions": False},
}
for _c in TEST_CFG["categories"]["categories"].values():
    _c["enabled"] = True
import pytest  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

URL = "https://boards.greenhouse.io/acme/jobs/1"


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.setattr(b, "cfg", lambda n: TEST_CFG[n])
    c = b.conn()
    for t in ("review_queue", "job_state_transitions", "jobs", "job_scores"):
        c.execute(f"DELETE FROM {t}")
    c.commit()
    monkeypatch.setattr(b.subprocess, "run", lambda *a, **k: pytest.fail("subprocess started"))


def seed(title="Software Engineer", score=9):
    b.add_job(URL, title)
    c = b.conn()
    c.execute("UPDATE jobs SET full_description='Python APIs', fit_score=?", (score,))
    c.execute("INSERT INTO job_scores VALUES (?,?,?,?,?,?,?)", (URL, "software-engineering", score * 10,
              "x", json.dumps({"reason": "", "missing": [], "unknown": []}), "h", b.now()))
    c.commit()


def override(monkeypatch, **files):
    real = b.cfg
    monkeypatch.setattr(b, "cfg", lambda n: {**real(n), **files.get(n, {})})


def enqueue(status="pending"):
    c = b.conn()
    c.execute("INSERT INTO review_queue VALUES (?,?,?,?,?,?,?,NULL)",
              (URL, "software-engineering", "rid", "/tmp/x.pdf", json.dumps({"passed": True, "checked": True, "issues": []}), status, b.now()))
    c.commit()


@pytest.mark.parametrize("title,cat", [
    ("Senior Software Engineer", "software-engineering"), ("Data Engineer II", "data-engineering"),
    ("Solutions Engineer", "solutions-engineering"), ("Sales Development Representative", "technology-sales"),
    ("Account Executive", "technology-sales"), ("Chef", None), ("SDRAM Designer", None)])
def test_categories(title, cat):
    assert b.categorize(title) == cat


def test_manual_url_and_dedupe():
    assert b.add_job(URL)["status"] == "queued"
    assert b.add_job(URL)["status"] == "exists"
    for bad in ("file:///etc/passwd", "nope"):
        with pytest.raises(b.BridgeError):
            b.add_job(bad)


def test_only_approval_unlocks_applypilot():
    from applypilot.apply.launcher import acquire_job
    seed()
    assert b.candidates()[0]["category"] == "software-engineering"
    enqueue()
    assert b.candidates() == []
    assert acquire_job(target_url=URL) is None
    b.decide(URL, "approved")
    assert acquire_job(target_url=URL)["url"] == URL


def test_rejected_stays_locked():
    from applypilot.apply.launcher import acquire_job
    seed(); enqueue("flagged")
    b.decide(URL, "rejected")
    assert acquire_job(target_url=URL) is None
    with pytest.raises(b.BridgeError):
        b.decide(URL, "approved")


def test_submit_blocked_by_default_and_without_approval(monkeypatch):
    seed(); enqueue()
    with pytest.raises(b.BridgeError, match="disabled"):
        b.submit(URL)
    override(monkeypatch, settings={"allow_real_submissions": True})
    with pytest.raises(b.BridgeError, match="not approved"):
        b.submit(URL)


def test_tailor_flow_with_fake_resume_matcher(monkeypatch, tmp_path):
    import httpx
    seed()
    base = tmp_path / "base.docx"
    import docx
    d = docx.Document(); d.add_paragraph("Python developer"); d.save(base)
    monkeypatch.setattr(b, "base_resume", lambda c: base)
    monkeypatch.setattr(b, "pdf_text", lambda x: "Python developer")
    calls = []
    def rm(method, path, **kw):
        calls.append(path)
        if path.endswith("/pdf"):
            return httpx.Response(200, content=b"%PDF-1.4")
        return httpx.Response(200, json={
            "/resumes": {"data": {"processed_resume": {"additional": {}}}}, "/resumes/t1": {},
            "/resumes/upload": {"resume_id": "m1", "processing_status": "ready"},
            "/jobs/upload": {"job_id": ["j1"]}, "/jobs/j1": {},
            "/resumes/improve": {"data": {"resume_id": "t1"}},
            "/ats/parse-check": {"overall_score": 90, "page_count": 1}}[path])
    monkeypatch.setattr(b, "rm", rm)
    monkeypatch.setattr(b.ap_config, "load_profile", lambda: {})
    class LLM:
        reply = '{"unsupported_claims": ["Led 50 people"], "relevance": 9}'
        def chat(self, *a, **k): return self.reply
    monkeypatch.setattr("applypilot.llm.get_client", lambda: LLM())
    monkeypatch.setattr(b, "fix_links", lambda *a: None)
    b.sync_resumes()
    out = b.tailor(URL)
    assert out["status"] == "flagged" and "unsupported: Led 50 people" in out["review"]["issues"]
    assert b.get_job(URL)["tailored_resume_path"] is None
    assert len(b.queue()) == 1
    with pytest.raises(b.BridgeError, match="already"):
        b.tailor(URL)


def test_unreadable_review_never_passes(monkeypatch):
    monkeypatch.setattr(b.ap_config, "load_profile", lambda: {})
    class LLM:
        def chat(self, *a, **k): return "looks great!"
    monkeypatch.setattr("applypilot.llm.get_client", lambda: LLM())
    r = b.review({"full_description": "x"}, "base", "tailored", {"overall_score": 99, "page_count": 1})
    assert not r["passed"]


def test_missing_base_resume_is_reported():
    with pytest.raises(b.BridgeError, match="no resume mapped"):
        b.base_resume("nope")


def test_http_auth():
    cl = TestClient(b.make_app("t" * 24))
    assert cl.get("/health").status_code == 200
    assert cl.get("/queue").status_code == 401
    h = {"Authorization": "Bearer " + "t" * 24}
    assert cl.get("/queue", headers=h).json() == []
    assert cl.post("/jobs", headers=h, json={}).status_code == 400
    assert cl.post("/submit", headers=h, json={"url": URL}).status_code == 409


def test_page_metadata():
    ld = {"@type": "JobPosting", "title": "Data Engineer", "hiringOrganization": {"name": "Acme"},
          "jobLocation": [{"address": {"addressLocality": "Chicago", "addressRegion": "IL"}}]}
    html = f'<script type="application/ld+json">{json.dumps(ld)}</script>'
    assert b.page_metadata(html) == {"title": "Data Engineer", "company": "Acme", "location": "Chicago, IL"}
    assert b.page_metadata("<title> SWE </title>")["title"] == "SWE"
    assert b.page_metadata("<p>x</p>")["title"] is None


def test_stage_failure_with_exit_zero_is_reported(monkeypatch):
    class R: returncode, stdout, stderr = 0, "", "ERROR - Enrichment failed: boom"
    monkeypatch.setattr(b.subprocess, "run", lambda *a, **k: R)
    with pytest.raises(b.BridgeError, match="enrich failed"):
        b.run_stage("enrich")


M = b.matching
J = {"title": "Software Engineer I", "location": "Austin, TX", "company": "Acme", "full_description": "Python"}


@pytest.mark.parametrize("change,why", [
    ({}, None), ({"title": "Software Engineer, New Grad"}, None), ({"title": "Associate Backend Engineer"}, None),
    ({"title": "Member of Technical Staff, Backend"}, None), ({"title": "Software Engineer II"}, None),
    ({"title": "Senior Software Engineer"}, "title: senior"), ({"title": "Staff Software Engineer"}, "title: staff"),
    ({"title": "Lead Backend Engineer"}, "title: lead"), ({"title": "Software Engineering Manager"}, "title: manager"),
    ({"title": "Sr. Software Engineer"}, "title: sr"), ({"title": "Software Engineer Intern"}, "internships disabled"),
    ({"title": "Chef"}, "no enabled category"), ({"location": "Berlin, Germany"}, "non-US"),
    ({"posted_at": "2020-01-01"}, "posted"), ({"full_description": "5+ years of software experience required"}, "requires 5"),
    ({"full_description": "Must be onsite. US citizenship required. Active clearance."}, None),
])
def test_deterministic_filter(change, why):
    got = b.reject_reason({**J, **change})
    assert got is None if why is None else (got or "").startswith(why)


@pytest.mark.parametrize("text,n", [
    ("0-2 years of experience", 0), ("3+ years of experience", 3), ("Requirements\n- 5+ years developing software", 5),
    ("Preferred Qualifications\n- 5+ years of experience", None), ("5+ years of experience is a plus", None),
    ("Bachelor's and 4 years experience, or Master's and 2 years experience", 2),
    ("Our company has 10 years of experience", None),
    ("Nice to have\n- 6 years of Go experience\nMinimum qualifications\n- 1 year of programming experience", 1)])
def test_required_years(text, n):
    assert M.required_years(text) == n


def test_overrides_merge(monkeypatch):
    cats = {"categories": {"software-engineering": {"enabled": True, "title_keywords": ["software engineer"],
                                                    "filters": {"internships": True}}}}
    override(monkeypatch, categories=cats)
    assert b.reject_reason({**J, "title": "Software Engineer Intern"}) is None
    override(monkeypatch, industries={"overrides": {"x": {"keywords": ["acme"], "filters": {"max_required_years": 0}}}})
    assert "requires" in b.reject_reason({**J, "full_description": "1 year of experience"})
    override(monkeypatch, categories={"categories": {"software-engineering": {"enabled": False}}})
    assert b.categorize("Software Engineer") is None


def test_dedupe_across_sources():
    a = {**J, "url": "1", "application_url": "https://x.com/a?utm_source=indeed"}
    c = {**J, "url": "2", "application_url": "https://x.com/a"}
    d = {**J, "url": "3", "company": "Acme, Inc.", "location": "Austin, Texas"}
    e = {**J, "url": "4", "location": "Boston, MA"}
    assert M.find_duplicates([a, c, d, e]) == {"2": "1", "3": "1"}


RESUME = "Python FastAPI Kafka"


def reply(**kw):
    return json.dumps({"required": [{"q": "Python", "s": "met", "e": "Python"}], "preferred": [],
                       "responsibilities": 5, "level": "entry", "education": "met", "reason": "ok", **kw})


def run_score(r, desc="Must have coursework remaining after the program. Python."):
    return M.score({**J, "full_description": desc}, RESUME, "software-engineering", b.cfg, lambda m: r)


def test_score_is_computed_from_labels():
    assert run_score(reply())["parts"] == {"technical": 35, "responsibilities": 25, "seniority": 20,
                                           "education": 15, "preferred": 3}
    half = [{"q": "Python", "s": "met", "e": "Python"}, {"q": "Go", "s": "missing", "e": ""}]
    r = run_score(reply(required=half))
    assert r["parts"]["technical"] == 18 and r["missing"] == ["Go"]
    assert run_score(reply(level="above"))["parts"]["seniority"] == 0
    assert run_score(reply(responsibilities=99))["parts"]["responsibilities"] == 25


def test_met_without_resume_evidence_is_downgraded():
    fake = [{"q": "Rust", "s": "met", "e": "5 years of Rust"}]
    assert run_score(reply(required=fake))["parts"]["technical"] == 18


@pytest.mark.parametrize("bad", ["nope", reply(level="wizard"), reply(education="?"), "{}"])
def test_untrusted_reply_raises(bad):
    with pytest.raises(ValueError):
        run_score(bad)


def test_missing_preferred_does_not_sink_a_job():
    pref = [{"q": "Go", "s": "missing", "e": ""}]
    assert run_score(reply(preferred=pref))["band"] == "high_priority"


def test_unknowns_come_from_posting_only():
    assert run_score(reply())["unknown"] == []
    r = run_score(reply(), "Active TS/SCI clearance. US citizenship required.")
    assert r["unknown"] == ["citizenship", "security clearance"] and r["band"] == "high_priority"


def test_blocking_needs_real_quote_and_allowed_kind():
    ok = {"kind": "enrollment", "quote": "Must have coursework remaining after the program"}
    assert run_score(reply(blocking=[ok]))["band"] == "skip"
    assert run_score(reply(blocking=[{**ok, "quote": "must hold a PhD degree"}]))["band"] == "high_priority"
    assert run_score(reply(blocking=[{**ok, "kind": "clearance"}]))["band"] == "high_priority"


@pytest.mark.parametrize("title,desc,ok", [
    ("Engineer I, Software - Autonomy - New Grad", "", True), ("Rotation Program | Engineering New Grads", "", True),
    ("New Grad 2027 - Aerodynamics Engineer I", "aerospace degree", False),
    ("Technology Program, New Grad", "computer science; work as a software engineer", True),
    ("Corporate Application Engineer", "", False)])
def test_title_word_order(title, desc, ok):
    assert (b.categorize(title, desc) == "software-engineering") is ok


def test_scores_are_cached(monkeypatch, tmp_path):
    seed(); calls = []
    c = b.conn(); c.execute("DELETE FROM job_scores"); c.commit()
    monkeypatch.setattr(b, "base_resume", lambda x: tmp_path)
    monkeypatch.setattr(b, "doc_text", lambda x: "resume")
    class LLM:
        def chat(self, *a, **k):
            calls.append(1)
            return reply()
    monkeypatch.setattr("applypilot.llm.get_client", lambda: LLM())
    assert len(b.score_candidates()["scored"]) == 1
    assert b.score_candidates()["cached"] == 1 and len(calls) == 1


def test_unclear_and_clearance_items_are_left_out():
    req = [{"q": "Python", "s": "met", "e": "Python, Kafka"}, {"q": "SECRET clearance", "s": "missing", "e": ""},
           {"q": "Leadership", "s": "unclear", "e": ""}]
    r = run_score(reply(required=req))
    assert r["parts"]["technical"] == 35 and r["missing"] == []


def test_contract_gig_rejected():
    assert b.reject_reason({**J, "full_description": "You are paid per task."}).startswith("employment")


def test_failed_rescore_drops_stale_score(monkeypatch, tmp_path):
    seed()
    monkeypatch.setattr(b, "base_resume", lambda x: tmp_path)
    monkeypatch.setattr(b, "doc_text", lambda x: "resume")
    class LLM:
        def chat(self, *a, **k): return "garbage"
    monkeypatch.setattr("applypilot.llm.get_client", lambda: LLM())
    assert b.score_candidates()["errors"] and b.candidates() == []


def test_degree_block_needs_education_not_met():
    blk = [{"kind": "degree", "quote": "Must have coursework remaining"}]
    assert run_score(reply(blocking=blk, education="unclear"))["total"] > 49
    assert run_score(reply(blocking=blk, education="not_met"))["total"] == 49


@pytest.mark.parametrize("loc,ok", [("London, United Kingdom", False), ("Toronto", False), ("Dublin", False),
    ("Dublin, OH", True), ("London, KY, USA", True), ("San Francisco, Seattle, New York", True),
    ("Remote, USA (Remote)", True), ("New York, NY or Toronto, Canada", True)])
def test_geography(loc, ok):
    assert (b.reject_reason({**J, "location": loc}) is None) is ok


@pytest.mark.parametrize("desc,ok", [
    ("Must have one or more course(s) remaining in a Bachelors or Graduate degree program post internship", False),
    ("Students returning to school in the fall", False), ("Must be available to start full-time before December 1, 2026", False),
    ("Graduating between December 2026 and August 2027", True), ("Relevant coursework in algorithms", True)])
def test_enrollment_and_start_gates(desc, ok):
    assert (b.reject_reason({**J, "full_description": desc}) is None) is ok


BASE = {"personalInfo": {"name": "A B"}, "summary": "", "additional": {"technicalSkills": ["Python", "Java", "Intern"]},
        "workExperience": [{"title": "Intern", "company": "USAA", "years": "2026", "description": ["Built tools.", "Cut an estimated 20 days."]}],
        "personalProjects": []}


def test_unsupported_bullet_is_restored_and_good_rephrase_kept(monkeypatch, tmp_path):
    import httpx
    t = json.loads(json.dumps(BASE))
    t["workExperience"][0]["description"] = ["Developed tools.", "Cut 90 days at scale."]
    patched = []
    def rm(method, path, **kw):
        if method == "PATCH": patched.append(kw["json"])
        return httpx.Response(200, content=b"%PDF-1.4") if path.endswith("/pdf") else httpx.Response(200, json={"overall_score": 90, "page_count": 1})
    monkeypatch.setattr(b, "rm", rm)
    monkeypatch.setattr(b, "rm_resume", lambda r: json.loads(json.dumps(BASE if r == "base" else t)))
    monkeypatch.setattr(b, "pdf_text", lambda x: "text")
    monkeypatch.setattr(b.ap_config, "load_profile", lambda: {})
    import docx
    base = tmp_path / "b.docx"; docx.Document().save(base)
    replies = iter(['{"unsupported_changes": [], "unsupported_claims": [], "relevance": 9}', '{"unsupported_claims": [], "relevance": 9}'])  # no verified keyword: no rewrite call
    monkeypatch.setattr(b, "chat", lambda *a, **k: next(replies))
    seed()
    status, rev, _ = b.finish(b.get_job(URL), base, "base", "t", [])
    assert patched[0]["workExperience"][0]["description"] == ["Developed tools.", "Cut an estimated 20 days."]
    assert rev["checked"] and not [i for i in rev["issues"] if i.startswith(("unsupported", "facts"))]
    replies = iter(['{"unsupported_changes": [0], "unsupported_claims": [], "relevance": 9}', '{"unsupported_claims": [], "relevance": 9}'])  # no verified keyword: no rewrite call
    assert "facts: Identity field changed" in b.finish(b.get_job(URL), base, "base", "t", ["Identity field changed"])[1]["issues"]


@pytest.mark.parametrize("review", [{"passed": True}, {"checked": True, "issues": ["unsupported: x"]}])
def test_unlocked_or_altered_resume_cannot_be_approved(review):
    seed(); enqueue()
    c = b.conn(); c.execute("UPDATE review_queue SET review=?", (json.dumps(review),)); c.commit()
    with pytest.raises(b.BridgeError, match="cannot be approved"):
        b.decide(URL, "approved")
    b.decide(URL, "rejected")


WALL = "https://www.linkedin.com/signup/cold-join?source=x"


@pytest.mark.parametrize("u,ok", [(None, False), ("", False), ("None", False), ("null", False), ("ftp://a.com", False),
    ("https://", False), ("https://localhost/x", False), ("https://a.com/x y", False), (WALL, False),
    ("https://jobs.lever.co/a/1", True), ("https://careers.a.com/login-engineer", True)])
def test_application_url(u, ok):
    assert bool(b.apply_url({"application_url": u, "url": URL, "strategy": "jobspy"})) is ok


def test_invalid_url_blocks_every_step():
    seed(); enqueue()
    c = b.conn(); c.execute("UPDATE jobs SET strategy='jobspy', application_url='None'"); c.commit()
    out = b.score_candidates()
    assert out["rejected"][URL] == "no valid application URL"
    for f in (lambda: b.tailor(URL), lambda: b.decide(URL, "approved")):
        with pytest.raises(b.BridgeError, match="application URL"):
            f()


def test_chat_backoff_is_bounded(monkeypatch):
    waits, n = [], [0]
    class LLM:
        def chat(self, *a, **k):
            n[0] += 1
            raise RuntimeError("All models exhausted after trying: x")
    monkeypatch.setattr("applypilot.llm.get_client", lambda: LLM())
    monkeypatch.setattr(b.time, "sleep", waits.append)
    with pytest.raises(b.BridgeError, match="rate limit"):
        b.chat([])
    assert n[0] == 4 and waits == [15, 30, 60]


def test_outreach_only_after_confirmed_submission(monkeypatch):
    seed(); enqueue()
    with pytest.raises(b.BridgeError, match="confirmed"):
        b.confirm_submission(URL)
    c = b.conn()
    c.execute("DELETE FROM submissions")
    c.execute("UPDATE jobs SET company='Acme', full_description='We need Python APIs built at scale for users'"); c.commit()
    ok = [{"to": "r@acme.com", "first": "Ann", "position": "Technical Recruiter", "status": "valid"},
          {"to": "e@acme.com", "first": "Bo", "position": "Engineering Manager", "status": "valid"},
          {"to": "x@acme.com", "first": "No", "position": "HR", "status": "accept_all"}]
    with pytest.raises(b.BridgeError, match="confirmed submission"):
        b.outreach_messages(URL, ok)
    c.execute("UPDATE jobs SET apply_status='applied', applied_at='x'")
    c.execute("UPDATE review_queue SET status='approved'"); c.commit()
    assert b.confirm_submission(URL)["new"] and not b.confirm_submission(URL)["new"]
    monkeypatch.setattr(b, "rm_resume", lambda r: BASE)
    reply = {"matches": [{"bullet": 0, "quote": "need Python APIs built at scale"}, {"bullet": 1, "quote": "we pay millions of dollars"}]}
    monkeypatch.setattr(b, "chat", lambda *a, **k: json.dumps(reply))
    out = b.outreach_messages(URL, ok)
    assert [m["to"] for m in out] == ["r@acme.com", "e@acme.com"] and out[0]["message"] != out[1]["message"]
    assert "Technical Recruiter" in out[0]["message"] and "Built tools." in out[0]["message"]
    assert all("millions" not in m["message"] for m in out)
    with pytest.raises(b.BridgeError, match="already drafted"):
        b.outreach_messages(URL, ok)


TEX = r"""\begin{document}
  \resumeSubheading
    {USAA}{May 2026}{Intern}{Python}
    \resumeItem{Cut time by \textbf{reducing 65\% of work}.}

    \resumeItem{Built \textbf{\textbf{3--5} tools}.}
  \resumeProjectHeading
    {\textbf{\href{https://x.co}{dcloneb}} $|$ \emph{SQL}}
    {}
    \resumeItem{Made A & B.}
\section{Technical Skills}
\textbf{Cloud \& Tools:} AWS (EC2, RDS), Docker\\
\end{document}"""


def test_latex_fill_keeps_template_and_escapes():
    L = b.latex
    D = {"workExperience": [{"company": "USAA", "description": ["Built 3–5 tools.", "Cut time by 65% & \\input{x}."]}],
         "personalProjects": [{"name": "dcloneb", "description": ["Made A & B."]}],
         "additional": {"technicalSkills": ["Docker", "Rust"]}}
    out = L.fill(TEX, D)
    assert r"\resumeItem{Built \textbf{\textbf{3--5} tools}.}" in out and r"\textbf{65\%}" in out
    assert r"\input{x}" not in out and "Docker, AWS (EC2, RDS)" in out and "Rust" not in out
    assert out.split(r"\resumeItem")[0] == TEX.split(r"\resumeItem")[0]
    with pytest.raises(ValueError, match="different jobs"):
        L.fill(TEX, {**D, "personalProjects": []} | {"workExperience": D["workExperience"] + [{"company": "Fake", "description": ["x"]}]})
    assert L.missing("A 2026\nLang: X, Y\n• old", "A 2026\nLang: Y, X\n• new") == []
    assert L.missing("A 2026\nLang: X, Y", "Lang: Y") == ["A 2026", "Lang: X, Y"]


@pytest.mark.parametrize("new,bad", [
    ("Built a distributed systems webhook platform handling 1,000+ events per second with Kafka.", False),
    ("Built a distributed webhook platform handling 2,000+ events per second with Kafka.", True),   # number
    ("Built a distributed webhook platform handling 1,000+ events per second.", True),              # lost technology
    ("Built a distributed Snowflake webhook platform handling 1,000+ events per second with Kafka.", True),  # other entry's tool
    ("Built a multithreaded programming platform handling 1,000+ events per second with Kafka.", True)])     # unsupported keyword
def test_rewrite_fact_checks(new, bad):
    old = "Built a distributed webhook platform handling 1,000+ events per second with Kafka."
    tools = ["Kafka", "Snowflake"]
    assert b.broken(old, new, old, tools, tools, ["Multithreaded programming"]) is bad


def test_skill_additions_go_to_their_category_and_coverage():
    D = {"workExperience": [{"company": "USAA", "description": ["Built 3–5 tools."]}],
         "personalProjects": [{"name": "dcloneb", "description": ["Made A & B."]}], "additional": {}}
    assert r"AWS (EC2, RDS), Docker, C\#" in b.latex.fill(TEX, D, [("Cloud & Tools", "C#")])
    assert b.latex.missing("Lang: X, Y", "Lang: Y, X, Z") == [] and b.latex.skills(TEX) == {"Cloud & Tools": ["AWS (EC2, RDS)", "Docker"]}
    r = b.coverage(["C", "C++", "Kafka"], "C", "C Kafka", ["x"], ["Kafka"])
    assert (r["before"], r["after"], r["added"], r["missing"], r["added_to_bullets"]) == (1, 2, ["Kafka"], ["C++"], ["Kafka"])


def test_keywords_need_evidence_from_the_resume():
    base = "B.S. in Computer Science\nSystems Programming, Linux, C\nconcurrent workers"
    claim = lambda k, e: {"keyword": k, "evidence": e}
    kw = ["C", "C++", "Unix/Linux environments", "Multithreaded programming", "Concurrent programming", "Networking"]
    assert b.verified(kw, [claim("C++", "C"), claim("Unix/Linux environments", "Linux"), claim("Networking", "networking"),
                           claim("Multithreaded programming", "Systems Programming"),
                           claim("Concurrent programming", "concurrent workers")], base) == [
        "C", "Unix/Linux environments", "Concurrent programming"]
    assert b.verified(kw, "junk", base) == ["C"]


def test_owner_listed_equivalents_count_as_supported(monkeypatch):
    override(monkeypatch, resumes={"equivalents": {"REST APIs": ["RESTful APIs"], "Concurrency": ["concurrent programming"]}})
    assert b.verified(["RESTful APIs", "Concurrent programming", "Go"], [], "REST APIs") == ["RESTful APIs"]
    assert not b.broken("Built REST APIs.", "Built RESTful APIs.", "", [], ["REST APIs"], [])
    assert b.broken("Built REST APIs.", "Built services.", "", [], ["REST APIs"], [])


@pytest.mark.parametrize("text,want", [
    ("A cover letter must be submitted along with your resume", True), ("Please include a cover letter.", True),
    ("Cover letter (optional)", False), ("Great team", False)])
def test_cover_letter_need(text, want):
    assert b.needs_cover_letter({"full_description": text}) is want


def test_cover_letter_checked_repaired_and_stored(monkeypatch, tmp_path):
    import httpx
    sent = []
    def rm(m, p, **k):
        if m == "PATCH": sent.append(k["json"]["content"])
        return httpx.Response(200, json={"content": "Dear Hiring Manager, I cut time by 99%."})
    monkeypatch.setattr(b, "rm", rm)
    monkeypatch.setattr(b.latex, "compile_pdf", lambda tex: BLANK)
    replies = iter(['{"unsupported": ["led a team"]}', "Dear Hiring Manager, I cut time by 99%.", '{"unsupported": ["led a team"]}'])
    monkeypatch.setattr(b, "chat", lambda *a, **k: next(replies))
    path, bad = b.cover_letter({"full_description": "x"}, "base", "r", tmp_path / "a.pdf")
    assert "unsupported: cover letter: led a team" in bad and "unsupported: cover letter: number 99" in bad
    assert sent and path.endswith("a_cover.pdf") and "99%" in (tmp_path / "a_cover.txt").read_text()
    assert r"99\%" in b.latex.letter("Dear X,\n\n99%")


def _blank():
    import io
    from pypdf import PdfWriter
    w, f = PdfWriter(), io.BytesIO(); w.add_blank_page(100, 100); w.write(f)
    return f.getvalue()


BLANK = _blank()


def test_demo_postings_are_skipped_everywhere():
    seed(); enqueue()
    c = b.conn(); c.execute("UPDATE jobs SET full_description='#demo' WHERE url=?", (URL,)); c.commit()
    for call in (lambda: b.tailor(URL), lambda: b.decide(URL, "approved")):
        with pytest.raises(b.BridgeError, match="skipped posting"):
            call()
