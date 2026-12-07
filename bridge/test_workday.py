"""Workday adapter: the parts that run without a browser."""
from test_bridge import b  # noqa: F401

import answers as a
import workday as wd


def test_pick_prefers_exact_then_single_prefix():
    assert wd.pick(["Yes", "No"], "no") == "No"
    assert wd.pick(["Bachelor's Degree", "Master's Degree"], "Bachelor") == "Bachelor's Degree"
    assert wd.pick(["Bachelor of Arts", "Bachelor of Science"], "Bachelor") is None  # two candidates: no guess


def test_self_identify_disability_is_declined():
    label = "Disability status: Please check one of the boxes below:"
    opts = ["Yes, I have a disability, or have had one in the past", "No, I do not have a disability and have not had one in the past", "I do not want to answer"]
    p = a.plan([{"label": label, "required": True, "fields": [{"name": "f", "type": "select", "values": [{"label": o} for o in opts]}]}],
               {"personal": {"full_name": "A B", "email": "e", "phone": "1", "city": "X", "province_state": "IL", "country": "US", "postal_code": "1",
                             "address": "1", "linkedin_url": "l", "github_url": "g"}}, "Brambles")
    assert p["answers"] == {"f": "I do not want to answer"}


def test_linkedin_is_given_in_the_www_form(monkeypatch, tmp_path):
    import json
    home = tmp_path / "home"
    (home / ".job-apply").mkdir(parents=True)
    (home / ".job-apply/profile.json").write_text(json.dumps({"profile": {"workHistory": [], "education": [], "linkedInUrl": "https://linkedin.com/in/someone"}}))
    (tmp_path / "ap").mkdir()
    (tmp_path / "ap/profile.json").write_text(json.dumps({"resume_facts": {"preserved_companies": [], "preserved_school": "U"}}))
    monkeypatch.setattr(wd.Path, "home", lambda: home)
    monkeypatch.setenv("APPLYPILOT_DIR", str(tmp_path / "ap"))
    assert wd.history()["links"]["linkedin"] == "https://www.linkedin.com/in/someone"
