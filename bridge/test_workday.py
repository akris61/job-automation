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


def test_ai_option_only_returns_a_listed_option(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    opts = ["Associate's", "BS - Bachelor of Science", "MS - Master of Science"]
    wd.AI_PICKS.clear()
    monkeypatch.setattr(wd.b, "chat", lambda *a, **k: "BS - Bachelor of Science")
    assert wd.ai_option("Degree", ["Bachelor's Degree"], opts) == "BS - Bachelor of Science"
    wd.AI_PICKS.clear()
    monkeypatch.setattr(wd.b, "chat", lambda *a, **k: "Bachelor of Arts")  # not listed: ignored
    assert wd.ai_option("Degree", ["Bachelor's Degree"], opts) is None
    wd.AI_PICKS.clear()
    monkeypatch.setattr(wd.b, "chat", lambda *a, **k: "NONE")
    assert wd.ai_option("Degree", ["Bachelor's Degree"], opts) is None
    monkeypatch.setenv("GEMINI_API_KEY", "unused")  # no key: no call
    assert wd.ai_option("Degree", ["x"], opts) is None


def test_read_back_accepts_the_ai_pick(monkeypatch):
    wd.AI_PICKS.clear()
    wd.AI_PICKS[("Degree", ("Bachelor's Degree", "BS"), ("Bachelor Degree",))] = "Bachelor Degree"
    calls = []

    def scan(page, scope=None):  # empty before the fill, Gemini's pick after it
        calls.append(1)
        return [{"label": "Degree", "value": "" if len(calls) == 1 else "Bachelor Degree", "widget": "list"}]
    monkeypatch.setattr(wd, "scan", scan)
    monkeypatch.setattr(wd, "put", lambda *a: False)
    monkeypatch.setattr(wd, "put_ai", lambda *a: True)
    assert wd.fill_entry(None, "Education-1", [(r"^degree", ["Bachelor's Degree", "BS"])]) == []


def test_auto_fill_takes_only_listed_options_and_signs_with_the_real_name(monkeypatch):
    fields = [{"label": "Do you need sponsorship?", "required": True, "value": "", "widget": "list", "options": []},
              {"label": "By typing my name below I verify", "required": True, "value": "", "widget": "text", "options": []},
              {"label": "Travel?", "required": True, "value": "", "widget": "list", "options": []}]
    put = {}
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(wd, "scan", lambda page, scope=None: [dict(f, value=put.get(f["label"], "")) for f in fields])
    monkeypatch.setattr(wd, "all_options", lambda page, f: ["Yes", "No"])
    monkeypatch.setattr(wd, "put", lambda page, f, v: put.__setitem__(f["label"], v) or True)
    monkeypatch.setattr(wd.b, "chat", lambda *a, **k: '[{"i": 0, "answer": "No"}, {"i": 1, "answer": "Maybe"}]')
    left = wd.auto_fill(None, "Jane Doe")
    assert put == {"By typing my name below I verify": "Jane Doe", "Do you need sponsorship?": "No"}
    assert left == ["required and empty: Travel?"]  # "Maybe" is not a listed option
