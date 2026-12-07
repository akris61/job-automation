"""Graduation, degree and experience checks. Pure code, run before any LLM call."""
from __future__ import annotations

import re

import matching

MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
MONTHS.update(spring=5, summer=6, fall=9, winter=12)
# A season or month, then a year. "Summer/Fall 2027" reads as its last part; the range test below still brackets it.
DATE = re.compile(r"(?:\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|spring|summer|fall|winter)[a-z]*\.?(?:\s+\d{1,2},?)?\s+(?:of\s+)?)?\b(20[2-3]\d)\b", re.I)
GRAD = re.compile(r"graduat|class of 20|degree (?:conferr|complet|by|between)|complet\w+ (?:of )?(?:your |a |an |their )?(?:bachelor|degree|undergrad)", re.I)
NOT_GRAD = re.compile(r"post[- ]?graduat|graduate[- ]level|founded|established|since 20", re.I)
MASTERS = re.compile(r"\b(ph\.?\s?d|doctora\w+|master'?s?|m\.?s\.?c?|mba|graduate degree|advanced degree)\b", re.I)
BACHELORS = re.compile(r"\b(bachelor|b\.?s\.?c?|b\.?a|undergraduate|4[- ]year|four[- ]year|any degree|equivalent)\b", re.I)
REQUIRE = re.compile(r"\b(required|must have|must be|must hold|minimum|requires?)\b", re.I)
HARD_GRAD = re.compile(r"\b(must have (?:already )?graduated|already (?:have )?graduated|(?:have|has) (?:recently )?completed (?:a|an|your|their) (?:bachelor|degree)|completed bachelor)", re.I)


STATES = ("alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|"
          "louisiana|maine|maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|new mexico|new york|"
          "north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|south carolina|south dakota|tennessee|texas|utah|vermont|virginia|"
          "washington|west virginia|wisconsin|wyoming|puerto rico|district of columbia")
CITIES = ("san francisco|\bsf\b|bay area|silicon valley|palo alto|mountain view|menlo park|san mateo|redwood city|sunnyvale|santa clara|san jose|cupertino|seattle|"
          "bellevue|los angeles|san diego|irvine|boston|cambridge, ma|chicago|austin|dallas|houston|atlanta|denver|boulder|miami|philadelphia|pittsburgh|"
          "nyc|brooklyn|manhattan|detroit|minneapolis|portland|phoenix|nashville|raleigh|salt lake|st\\. louis|el segundo|hawthorne")
ABROAD = re.compile(r"\b(canada|toronto|vancouver|india|dubai|emirates|denmark|copenhagen|norway|oslo|colombia|medell.n|emea|apac|latam|europe|germany|france|spain|poland|"
                    r"brazil|mexico|israel|singapore|japan|china|australia|ireland|netherlands|philippines|portugal|romania|ukraine|argentina)\b", re.I)


def in_us(location: str | None) -> bool:
    loc = location or ""
    us = bool(matching.US.search(loc) or re.search(rf"\b({STATES})\b|{CITIES}|\bU\.S\.|\bUS\b|\bUS-", loc, re.I))
    return us or (bool(re.search(r"\bremote\b", loc, re.I)) and not ABROAD.search(loc) and len(loc) < 30)


def _dates(text: str) -> list[tuple[int, int | None]]:
    return [(int(y), MONTHS.get((m or "")[:3].lower()) or MONTHS.get((m or "").lower())) for m, y in DATE.findall(text)]


def _index(year: int, month: int | None, end: bool) -> int:
    return year * 12 + (month or (12 if end else 1))


def window(sentence: str, grad: tuple[int, int]) -> str | None:
    """'in' or 'out' when the sentence states when the candidate must graduate, else None."""
    dates = _dates(sentence)
    if not dates:
        return None
    me = _index(*grad, True)
    if len(dates) >= 2:
        lo, hi = min(_index(y, m, False) for y, m in dates), max(_index(y, m, True) for y, m in dates)
        # A month list ("December 2026, May 2027") is read as a span: too permissive rather than wrongly rejecting.
        return "in" if lo - 1 <= me <= hi + 1 else "out"
    (y, m), = dates
    if re.search(r"\b(before|by|prior to|no later than|on or before|until)\b", sentence, re.I):
        return "in" if me <= _index(y, m, True) + 1 else "out"
    if re.search(r"\b(after|since|or later|no earlier than|on or after|from)\b", sentence, re.I):
        return "in" if me >= _index(y, m, False) else "out"
    if m is None or y != grad[0]:
        return "in" if y == grad[0] else "out"
    return "in" if abs(_index(y, m, True) - me) <= 4 else "out"  # "Spring/Summer 2027"


def graduation(title: str, desc: str, grad: tuple[int, int]) -> tuple[str, str]:
    """(eligible | ineligible | unstated, evidence)."""
    years = {int(y) for y in re.findall(r"\b(20[2-3]\d)\b", title or "")}
    if years and grad[0] not in years:
        return "ineligible", f"title names {', '.join(map(str, sorted(years)))}"
    found = ("eligible", title) if years else ("unstated", "")
    for s in re.split(r"(?<=[.;!?])\s+|\n", desc or ""):
        if not GRAD.search(s) or NOT_GRAD.search(s) or len(s) > 600:
            continue
        w = window(s, grad)
        if w == "out":
            return "ineligible", s.strip()[:160]
        if w == "in":
            found = ("eligible", s.strip()[:160])
    if m := HARD_GRAD.search(desc or ""):
        return "ineligible", m.group()
    return found


def degree(title: str, desc: str) -> str | None:
    """Why a bachelor's candidate is ruled out, or None."""
    if re.search(r"\b(ph\.?\s?d|doctoral|postdoc\w*|master'?s|mba)\b", title or "", re.I) and not re.search(
            r"\b(bs|b\.s\.?|bachelor'?s?|undergrad\w*)\b", title or "", re.I):
        return f"title: {title}"
    lines, preferred = (desc or "").splitlines(), False
    for raw in lines:
        line = raw.strip(" *-•\t#")
        if not line:
            continue
        if len(line) < 70 and matching.PREFERRED.search(line) and not MASTERS.search(line):
            preferred = True
            continue
        if len(line) < 70 and matching.REQUIRED.search(line):
            preferred = False
        for s in re.split(r"(?<=[.;])\s+", line):
            if preferred or matching.PREFERRED.search(s) or BACHELORS.search(s) or not MASTERS.search(s):
                continue
            # "Ph.D." and "Master's" need a requirement next to them; a bare mention ("our PhDs") is not one.
            if REQUIRE.search(s) or re.match(r"\W*(a |an )?(ph\.?\s?d|master'?s?|doctora\w+)\b.{0,60}\b(in|degree)\b", s, re.I):
                if not re.search(r"\b(bachelor|b\.?s\.?\b|undergrad)", desc or "", re.I):
                    return s.strip()[:160]
    return None


SENIOR = re.compile(r"(?:looking for|seeking|hiring|searching for|join us as)\s+(?:an?\s+)?(?:\w+\s+){0,2}?(?:staff|senior|sr\.?|principal|lead)\b", re.I)
CLEARED = re.compile(r"\b(?:active|current)\s+(?:\w+\s+){0,2}?(?:ts\b|ts/sci|top secret|secret|security clearance|clearance|polygraph)|"
                     r"(?:must|required to)\s+(?:currently\s+)?(?:have|hold|possess)\s+(?:an?\s+)?(?:\w+\s+){0,3}?clearance", re.I)
OPTIONAL = re.compile(r"preferred|nice[- ]to[- ]have|bonus|\ba (?:big |huge |strong )?plus\b|desired", re.I)  # "degree plus 5+ years" is not optional
OTHER_FIELD = re.compile(r"(?:degree|university|bachelor).{0,60}\b(?:mechanical|electrical|civil|chemical|construction|nursing)\b", re.I)
MANY_YEARS = re.compile(r"\b(\d{1,2})\s*\+\s*(?:years?|yrs?)\b", re.I)


ENTRY_TITLE = re.compile(r"new ?grad|\bjr\b|junior|associate|entry|early.?career|graduate|university|campus|apprentice|20(?:26|27)|\b(?:engineer|developer|analyst|scientist|consultant)(?: \w+)? (?:i|1)\b|\bI\b(?=[,\s(]|$)", re.I)
ENTRY_TEXT = re.compile(r"new grad|recent(?:ly)? (?:college |university )?grad|entry.level|early.career|(?:graduating|graduate) (?:in|by|between).{0,25}2027|class of 2027|internships? (?:count|or|and|included)|"
                        r"\b0\s*(?:-|–|to)\s*[1-5]\+?\s*(?:years|yrs)|\b1\s*(?:-|–|to)\s*[2-4]\s*(?:years|yrs)|\b[01]\+\s*(?:years?|yrs?)|no (?:prior )?experience (?:required|necessary)|including internships", re.I)


def entry_level(job: dict) -> bool:
    """The posting itself says it is for someone starting out. Silence is not evidence."""
    return bool(ENTRY_TITLE.search(job.get("title") or "") or ENTRY_TEXT.search(job.get("full_description") or ""))


def hard_requirements(desc: str, cap: int) -> str | None:
    """Plain disqualifiers the years parser does not see."""
    if re.search(r"experience in the job offered", desc, re.I):
        return "experience: labor certification posting"
    if m := SENIOR.search(desc):
        return f"level: {m.group()[:50]}"
    if m := CLEARED.search(desc):
        return f"clearance: {m.group()[:50]}"
    if OTHER_FIELD.search(desc) and not re.search(r"computer|software|data science", desc, re.I):
        return "degree: another field"
    preferred = False
    for line in desc.splitlines():
        if len(line.strip()) < 70 and not MANY_YEARS.search(line):
            if OPTIONAL.search(line):
                preferred = True
            elif matching.REQUIRED.search(line) or re.search(r"qualif|responsib|benefit|about", line, re.I):
                preferred = False
            continue
        if preferred or OPTIONAL.search(line):
            continue
        n = [int(x) for x in matching.YEARS.findall(line)]
        if MANY_YEARS.search(line) and n and cap < min(n) <= 15:
            return f"experience: {line.strip()[:60]}"
    return None


def reject(job: dict, cfg) -> str | None:
    e = cfg("sources")["eligibility"]
    y, m = map(int, str(e["graduation"]).split("-"))
    title, desc = job.get("title") or "", job.get("full_description") or ""
    if job.get("location") and not in_us(job["location"]):
        return f"location: {job['location'][:60]}"
    verdict, why = graduation(title, desc, (y, m))
    if verdict == "ineligible":
        return f"graduation: {why}"
    if why := degree(title, desc):
        return f"degree: {why}"
    years = matching.required_years(desc)
    if years is not None and years > e["max_required_years"]:
        return f"experience: requires {years}+ years"
    return hard_requirements(desc, e["max_required_years"])
