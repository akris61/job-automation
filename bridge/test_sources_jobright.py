import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import sources as s  # noqa: E402

README = """
| Company | Job Title | Location | Work Model | Date Posted |
| ----- | --------- | --------- | ---- | ------- |
| **[OnLogic](https://www.onlogic.com)** | **[Sales Engineer](https://jobright.ai/jobs/info/abc?utm_campaign=Sales)** | Cary, NC, United States | On Site | Dec 09 |
| **↳** | **[Solutions Engineer](https://jobright.ai/jobs/info/def)** | Remote | Remote | Dec 08 |
"""


def test_parse_jobright_full_rows_and_repeat_company():
    rows = s.parse_jobright_full(README)
    assert [(r["company"], r["title"], r["site"]) for r in rows] == [
        ("OnLogic", "Sales Engineer", "https://www.onlogic.com"), ("OnLogic", "Solutions Engineer", "https://www.onlogic.com")]
    assert rows[0]["url"].startswith("https://jobright.ai/jobs/info/abc")


def test_slugs_from_site_and_name():
    assert s._slugs("Acme Robotics, Inc.", "https://www.acmerobotics.com/careers") == ["acmerobotics", "acme-robotics"]
    assert "onlogic" in s._slugs("OnLogic", "https://www.onlogic.com")


def test_resolve_drops_unmatched_and_keeps_employer_link(monkeypatch):
    board = [s._row("forager", "https://job-boards.greenhouse.io/onlogic/jobs/1", "Sales Engineer", "onlogic", "Cary, NC", None)]
    monkeypatch.setattr(s, "poll_board", lambda client, kind, slug: (200, board) if kind == "greenhouse" and slug == "onlogic" else (404, []))
    out = s.resolve_jobright(None, s.parse_jobright_full(README))
    assert [(r["title"], r["url"]) for r in out] == [("Sales Engineer", "https://job-boards.greenhouse.io/onlogic/jobs/1")]
