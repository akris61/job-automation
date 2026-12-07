import sys
from pathlib import Path

import pytest
from test_bridge import URL, b, clean, seed  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import apply_next as a  # noqa: E402


@pytest.fixture
def job(tmp_path, monkeypatch):
    seed()
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"x")
    c = b.conn()
    c.execute("DELETE FROM submissions")
    c.execute("UPDATE jobs SET tailored_resume_path=?, application_url=url, company='Acme'", (str(pdf),))
    c.execute("INSERT INTO review_queue (url, status, review) VALUES (?, 'approved', '{}')", (URL,))
    c.commit()
    sent = []
    monkeypatch.setattr(a, "notify", lambda j: sent.append(j["url"]) or True)

    def run(cmd, **k):  # stands in for ApplyPilot's own --mark-applied / --mark-failed
        c.execute("UPDATE jobs SET apply_status=?, applied_at=?", ("applied", b.now()) if "--mark-applied" in cmd else ("failed", None))
        c.commit()
    monkeypatch.setattr(a.subprocess, "run", run)
    return sent


def put(sql):
    c = b.conn()
    c.execute(sql)
    c.commit()


def test_approved_job_is_offered_and_submitting_notifies_once(job):
    assert [j["url"] for j in a.waiting()] == [URL] and a.waiting("nothing") == []
    assert "outreach started" in a.mark(URL, "submitted") and job == [URL]
    assert a.waiting() == [] and "already submitted" in a.mark(URL, "submitted") and job == [URL]


@pytest.mark.parametrize("sql", [
    "UPDATE review_queue SET status='pending'", "UPDATE jobs SET apply_status='in_progress'",
    "UPDATE jobs SET apply_status='failed'", "UPDATE jobs SET apply_status='needs_human', needs_human_reason='unverified'",
    "UPDATE jobs SET apply_status='applied', applied_at='2026-01-01'", "UPDATE jobs SET tailored_resume_path='/nope.pdf'",
    f"INSERT INTO submissions VALUES ('{URL}','2026-01-01',NULL)"])
def test_never_offered(job, sql):
    put(sql)
    assert a.waiting() == []
    assert a.mark(URL, "submitted").startswith("not changed") and job == []


def test_another_posting_of_a_submitted_job_is_refused(job):
    put(f"INSERT INTO jobs (url, title, company, application_url, applied_at, apply_status) "
        f"VALUES ('https://x.test/2', 'Software Engineer', 'Acme', '{URL}', '2026-01-01', 'applied')")
    assert a.waiting() == []


def test_skip_and_block_never_trigger_outreach(job):
    assert "blocked" in a.mark(URL, "blocked", "needs account")
    assert [j["needs_human_instructions"] for j in a.waiting()] == ["needs account"]  # offered again
    assert a.mark(URL, "skipped") == "skipped" and a.waiting() == [] and job == []


@pytest.mark.parametrize("answers", [["q"], ["s", "no"], ["s", "q"]])
def test_nothing_changes_without_a_confirmed_submission(job, monkeypatch, answers):
    it = iter(answers)
    monkeypatch.setattr(a, "ask", lambda p: next(it))
    monkeypatch.setattr(a, "prepare", lambda j: Path("r.pdf"))
    a.main([])
    assert job == [] and [j["url"] for j in a.waiting()] == [URL]


def test_workday_jobs_the_agent_skips_are_offered(job):
    put("UPDATE jobs SET apply_status='manual'")
    assert len(a.waiting()) == 1
