"""Internship applications: the owner's internship resume (2026-12-01) on the unchanged engine in autoapply.py.

  ApplyPilot/.venv/bin/python bridge/interns.py screen|submit N [llm] [ats=greenhouse,ashby]

Reads data/internships/jobs.json. For someone admitted to a master's that follows the bachelor's: the current degree is still the
bachelor's. Dates, degrees and the resume come from the internships section of config/applicant.yaml."""
import copy
import functools
import json
import re
import sys

import answers
import applicant
import autoapply as aa
import bridge as b
import sources as s

IN = applicant.get("internships") or {}
RESUME = b.ROOT / IN.get("resume", "resumes/internship/base.pdf")
MS = IN.get("masters", "")
BS = IN.get("bachelors_summary", "")
(Y1, M1), (Y2, M2) = IN.get("bachelors_end", (2027, 5)), IN.get("masters_end", (2028, 5))
NOW27, NOW28 = Y1 * 12 + M1, Y2 * 12 + M2  # bachelor's end, master's end
MONTH = "January February March April May June July August September October November December".split()
MON = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
SEAS = {"spring": (1, 6), "summer": (5, 8), "fall": (8, 12), "autumn": (8, 12), "winter": (11, 12)}
MO = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
PT = re.compile(rf"\b(?:(?P<m>{MO})\.?|(?P<s>spring|summer|fall|autumn|winter))?(?:\s*(?:/|or|-|–|and)\s*(?P<m2>{MO}|spring|summer|fall|winter))?[,\s]*(?:of\s+)?(?P<y>20(?:2[4-9]|3[0-5]))\b", re.I)
UG = re.compile(r"bachelor|undergrad|current (?:degree|studies|program)|currently pursuing|\bb\.?s\.?\b|high school|first degree", re.I)


def window(t):
    """(first, last) month an option or a question names, or None."""
    out = []
    for m in PT.finditer(t):
        ms = [x.lower() for x in (m["m"], m["s"], m["m2"]) if x]
        r = [SEAS[x] if x in SEAS else (MON[x[:3]],) * 2 for x in ms] or [(1, 12)]
        out.append((int(m["y"]) * 12 + min(a for a, _ in r), int(m["y"]) * 12 + max(z for _, z in r)))
    if not out:
        return None
    lo, hi = min(a for a, _ in out), max(z for _, z in out)
    if re.search(r"or later|or after|and (?:later|beyond)|\bafter\b|no earlier", t, re.I):
        hi = 9 ** 9
    if re.search(r"\bbefore\b|prior to|or earlier|no later|\bby\b", t, re.I):
        lo = 0
    return lo, hi


def narrowest(opts, when):
    c = [(w[1] - w[0], o) for o in opts if (w := window(o)) and w[0] <= when <= w[1] and w[0] and w[1] < 9 ** 9]
    c.sort()
    return c[0][1] if c and (len(c) == 1 or c[0][0] < c[1][0]) else None
SEASON = re.compile(r"(?:season|term|semester|session|internship (?:dates|period)|summer|when).{0,60}(?:interest|available|availab|apply|prefer|work|intern)|(?:intern\w*|work|co-?op) (?:season|term|session)|work term|which (?:semester|term|season)", re.I)
ENROLLED = re.compile(r"^(?:are you|this role applies only to students.*are you) (?:currently |presently )?(?:(?:an? )?(?:current )?(?:(?:college|university|undergraduate) )?student|enrolled|pursuing|attending)", re.I)
BACK = re.compile(r"return\w* to (?:school|a |an |your|university|college|full|the university)|returning|remain enrolled|enrolled.{0,60}(?:fall|september|after|following|throughout|duration|during)|(?:more|additional|remaining) (?:term|semester|quarter)|at least one (?:quarter|semester|term)|final internship|enrollment status|be enrolled|continu\w+ (?:your|my) (?:education|studies)", re.I)
INTENT = re.compile(r"\b(?:intend|plan(?:ning)?)\b.{0,60}(?:return|continue|graduate (?:school|program|degree)|master|degree.seeking|enroll)", re.I)
OTHERDEG = re.compile(r"ph\.?\s?d|doctora|master|graduate (?:student|degree|program|level)|law school|\bmba\b", re.I)
PLACE = re.compile(r"(?:at|in) (?!an?\b|your|the\b)[A-Z]\w+", 0)
MIXED = re.compile(r"\band\b|available|relocat|who |graduating|will graduate|junior|sophomore|freshm|rising|senior|gpa|major", re.I)

b.base_resume = lambda category: RESUME
_cfg = b.cfg


@functools.lru_cache(maxsize=None)
def cfg(name):
    d = copy.deepcopy(_cfg(name))
    if name == "filters":
        d["internships"] = True
    return d


b.cfg = cfg
EMPLOYED = re.compile(r"^are you (?:currently |presently )?(?:employed (?:by|at) [A-Z]|(?:an?|a current) [A-Z][\w&]+ employee)")
PLAIN = [(re.compile(x, re.I), v) for x, v in (
    (r"currently authorized to work in the united states, either as a u\.s\. citizen", "Yes"),
    (r"^are you (?:currently |legally )*authorized to work in the (?:united states|u\.?s\.?)\b[^?]{0,60}without[^?]{0,30}sponsorship[^?]*\??\W*$", "Yes"),
    (r"^(?:we are unable to provide sponsorship[^.]*\. )?(?:do you (?:now|currently),? or )?will you (?:now or in the future |in the future |now, or in the future, )?require[^?]{0,60}sponsorship[^?]*\?\W*$", "No"),
    (r"will you require cpt|currently on (?:opt|cpt)|^are you currently (?:enrolled in|pursuing) an? ph\.?d[^?]{0,20}\?\W*$", "No"),
    (r"^do you have (?:any )?(?:prior|previous) internship", "Yes"),
    (rf"^i confirm my availability for an? {re.escape(IN.get('summer', 'summer').lower())}", "Yes"))] + [(EMPLOYED, "No")]
# personal history, opinions and counts the owner has not stated: never left to the model
PRIVATE = re.compile(r"government|federal|department of|\bdod\b|public (?:sector|official|service)|post-?government|hometown|where are you from|number of years|years of|how (?:many|long)|archetype|favou?rite|nationalit|valid (?:u\.s\. )?visa|type of visa|offer deadline|other offers|interviewed|non-?compete|sanction|political|investigat|litigation|\bpaid\b|\bpay\b|salar|compensat|hourly|\bwage|coursework|courses? (?:have|did) you|housing|do you understand|acknowledge|consent|work environment", re.I)
_reject = b.reject_reason


def reject_reason(job):
    """The owner asked for every internship, and is returning to school: role categories and school-return gates do not apply."""
    why = _reject(job)
    return None if why and re.match(r"no enabled category|gate: return|requires \d\+ years", why) else why


b.reject_reason = reject_reason
_plan = answers.plan


def plan(questions, profile, company, guess=None, infer=None):
    mine, rest, stop, how = {}, [], [], []
    for q in questions:
        label = re.sub(r"\s+", " ", q.get("label") or "")
        x = (q.get("fields") or [{}])[0]
        opts = [v["label"] for v in x.get("values") or [] if v.get("label")]
        yes = [o for o in opts if re.fullmatch(r"yes\W*", o, re.I)]
        pick = None
        if q.get("required") and x.get("type") != "input_file":
            no = [o for o in opts if re.fullmatch(r"no\W*", o, re.I)]
            fact = None  # plain facts: U.S. citizen, no sponsorship, a student, two internships
            if yes and no:
                for rx, v in PLAIN:
                    if rx.search(label):
                        fact = v
                        break
            if fact and not (fact == "No" and EMPLOYED.search(label) and any(e in (label + company).lower() for e in applicant.employers() + ("universit",))):
                pick = (yes if fact == "Yes" else no)[0]
            elif opts and not yes and re.search(r"\byear\b.{0,30}graduat|graduat\w*.{0,10}\byear\b", label, re.I) and not re.search(r"month", label, re.I) and not UG.search(label):
                pick = next((o for o in opts if o.strip() == str(Y2)), None) or narrowest(opts, NOW28)
            elif not opts and re.search(r"\bseason\b.{0,60}\bsummer\b", label, re.I):
                pick = IN.get("summer")
            elif yes and re.search(r"graduat", label, re.I) and window(label) and not re.search(r"high school|junior|sophomore|rising|senior|gpa|ph\.?d", label, re.I):
                w = window(label)
                in27, in28 = w[0] <= NOW27 <= w[1], w[0] <= NOW28 <= w[1]
                if UG.search(label) and not OTHERDEG.search(label):
                    pick = yes[0] if in27 else no[0] if no else None
                elif in28:
                    pick = yes[0]
                elif not in27 and no:
                    pick = no[0]
                if not pick:
                    stop.append(("unverified", label))
                    continue
            elif opts and answers.rule(label) == "graduation" and not UG.search(label) and not yes:
                pick = narrowest(opts, NOW28) if any(window(o) for o in opts) else next((o for o in opts if o.strip().lower() == "may"), None)
                if not pick:
                    late = [o for o in opts if (w := window(o)) and w[0] <= NOW28 <= w[1] and w[1] == 9 ** 9]
                    pick = late[0] if len(late) == 1 else None
                if not pick:
                    stop.append(("no matching option", label))
                    continue
            elif opts and INTENT.search(label) and yes:
                pick = yes[0]
            elif BACK.search(label):
                if yes and not re.search(r"throughout|duration|during|final internship|remain|enrollment status|summer|bachelor|undergrad|junior|sophomore|\bno longer|ph\.?d", re.sub(r"(?:an? )?undergraduate or graduate", "", label, flags=re.I), re.I):
                    pick = yes[0]
                else:
                    stop.append(("unverified", label))
                    continue
            elif yes and ENROLLED.search(label) and (not OTHERDEG.search(label) or re.search(r"bachelor|undergrad", label, re.I)) and not MIXED.search(label) and not re.search(r"enrolled (?:as a student )?at (?!an?\b|your)|attending (?!an?\b|your)", label):
                pick = yes[0]
            elif opts and SEASON.search(label) and not OTHERDEG.search(label):
                su = [o for o in opts if re.search(r"summer", o, re.I) and not re.search(r"20(?:25|26|28)|spring|fall|winter", o, re.I)]
                if len(su) == 1:
                    pick = su[0]
            elif answers.rule(label) == "salary":
                stop.append(("unverified", label))
                continue
        if pick:
            mine[x["name"]] = pick
            how.append((label, pick))
            continue
        rest.append(q)

    def guarded(label, opts):
        if OTHERDEG.search(label) or BACK.search(label) or PRIVATE.search(label):
            return None
        a = infer(label, opts)
        return None if a and opts and re.search(rf"\bmaster|\bm\.?s\.? in|graduate student|{Y2}", a, re.I) else a
    out = _plan(rest, profile, company, guess, guarded if infer and not stop else None)
    for q in rest:
        x = (q.get("fields") or [{}])[0]
        label, v = q.get("label") or "", out["answers"].get(x.get("name"))
        if x.get("values") or x.get("type") not in ("input_text", "textarea") or not v or q.get("kind") in ("Date", "Number", "Score"):
            continue
        k = answers.rule(label)
        if k == "graduation" and v in (f"{MONTH[M1 - 1]} {Y1}", str(Y1)) and not UG.search(label):  # the master's end date
            year = re.search(r"\byear\b|yyyy", label, re.I) and not re.search(r"month|mm", label, re.I)
            out["answers"][x["name"]] = f"{M2:02d}/{Y2}" if re.search(r"mm ?/ ?yyyy", label, re.I) else str(Y2) if year else f"{MONTH[M2 - 1]} {Y2}"
        elif k == "degree" and v == "Bachelor's" and MS:
            out["answers"][x["name"]] = f"{BS}; {MS}"
    out["answers"].update(mine)
    out["blocked"] = stop + out["blocked"]
    out["mapped"] += how
    return out


answers.plan = plan


def listed(nofilter=False):
    c = b.conn()
    done = set()
    for r in c.execute("SELECT company, site, title, full_description FROM jobs WHERE apply_status IS NOT NULL"):
        done |= b.matching.identity(dict(r))
    urls = {u for r in c.execute("SELECT url, application_url FROM jobs WHERE apply_status IS NOT NULL") for u in r if u}
    keys = {s.key(u) for u in urls if u.startswith("http")}
    out = []
    for j in json.loads((b.ROOT / "data" / "internships" / b.os.environ.get("INTERN_JOBS", "jobs.json")).read_text()):
        if s.key(j["url"]) in keys or b.matching.identity(j) & done:
            continue
        out.append(j)
    return out


_approve = aa.approve


def approve(job):
    c = b.conn()
    s.tables(c)
    if not c.execute("SELECT 1 FROM jobs WHERE url=?", (job["url"],)).fetchone():
        if why := b.reject_reason(job):
            if not why.startswith("posted"):
                raise b.BridgeError(f"skipped posting: {why}")
        s.store(c, b.db, job, "internship")
        c.commit()
    _approve(job)


_fill = aa.fill
PICKS = tuple(tuple(x) for x in IN.get("education", []))


def fill(page, plan, resume):
    """The engine's fill, then the education section: the master's first, the bachelor's second where a row can be added."""
    bad = _fill(page, plan, resume)

    def row(n, picks):
        for name, value, pat in picks:
            el = page.locator(f'[id="{name}--{n}"]').first
            if not el.count():
                continue
            try:
                if pat is None:
                    el.fill(value)
                else:
                    el.click()
                    el.press_sequentially(value, delay=30)
                    page.locator("[class*=select__option]").filter(has_text=re.compile(pat, re.I)).first.click(timeout=8000)
                if not re.search(pat or f"^{value}$", aa.current(el), re.I):
                    bad.append(f"{name}--{n}: {aa.current(el)[:30]}")
            except Exception as e:
                bad.append(f"{name}--{n} ({type(e).__name__})")
    if not page.locator('[id="degree--0"], [id="end-year--0"]').count():
        return bad
    row(0, PICKS[1:2] + PICKS[3:])
    more = page.get_by_role("button", name=re.compile(r"^add another", re.I))
    if not bad and more.count() == 1 and page.locator('[id="school--0"]').count() and page.locator('[id="degree--0"]').count() and not page.locator('[id="school--1"]').count():
        more.click()
        page.wait_for_timeout(400)
        if page.locator('[id="school--1"]').count():
            row(1, [tuple(x) for x in applicant.get("education", [])])
    return bad


aa.fill = fill
aa.eligible_jobs, aa.approve = listed, approve
if __name__ == "__main__":
    aa.main(sys.argv[1:])
