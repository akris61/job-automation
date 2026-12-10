"""Free job feeds and public ATS boards -> verified rows in ApplyPilot's jobs table.

Order: fetch feed (data only) -> canonical key and dedupe -> free title/location/age filters -> check the link on the
employer's own ATS -> graduation, degree and experience -> store. No LLM and no browser here.
"""
from __future__ import annotations

import csv
import functools
import html
import io
import ipaddress
import json
import re
import socket
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlparse

import httpx

import eligibility
import matching

WORKDAY, WORKDAY_PAUSE = threading.Lock(), 1.5
UA = {"User-Agent": "job-feed-reader/1.0", "Accept": "application/json, text/html;q=0.8"}
CLOSED = re.compile(r"no longer (?:available|exists?|accepting|open)|position (?:has been|is) (?:filled|closed)|job (?:has )?expired|page not found", re.I)
MAX_BYTES = 30_000_000
TRACKING = re.compile(r"^(utm_\w+|gh_src|source|src|ref|lever-source|lever-origin|jobsite|iis|iisn|jr_id|mode|lang|fbclid|gclid|oga|sid|trackid|__\w+)$", re.I)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---- safe HTTP ---------------------------------------------------------------

class Unsafe(Exception):
    pass


def _public(url: str) -> None:
    """Feeds are untrusted: never let one point the bridge at this machine or the local network."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.port not in (None, 80, 443):
        raise Unsafe(url)
    try:
        addrs = socket.getaddrinfo(p.hostname, None)
    except (socket.gaierror, UnicodeError) as e:
        raise httpx.ConnectError(f"DNS: {p.hostname}") from e
    if any(not ipaddress.ip_address(a[4][0].split("%")[0]).is_global for a in addrs):
        raise Unsafe(url)


def make_client() -> httpx.Client:
    return httpx.Client(headers=UA, timeout=20, follow_redirects=False, limits=httpx.Limits(max_connections=16))


def fetch(client, url: str, method: str = "GET", hops: int = 6, **kw) -> httpx.Response:
    for _ in range(hops):
        _public(url)
        with client.stream(method, url, **kw) as r:
            if r.is_redirect and r.headers.get("location"):
                url, method = urljoin(url, r.headers["location"]), "GET"
                kw = {}
                continue
            body = b""
            for chunk in r.iter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise httpx.HTTPError("response too large")
            # iter_bytes already decompressed the body
            h = {k: v for k, v in r.headers.items() if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")}
            return httpx.Response(r.status_code, headers=h, content=body, request=httpx.Request("GET", url))
    raise httpx.TooManyRedirects("too many redirects")


# ---- canonical identity --------------------------------------------------------

def ats(url: str) -> tuple | None:
    """(ats, parts...) for URLs whose posting can be read from a public API."""
    p = urlparse(url)
    h, path = (p.hostname or "").lower(), [x for x in p.path.split("/") if x]
    q = parse_qs(p.query)
    if h.endswith("greenhouse.io"):
        if "jobs" in path and path.index("jobs") and path.index("jobs") + 1 < len(path) and path[-1].isdigit():
            return "greenhouse", path[path.index("jobs") - 1].lower(), path[path.index("jobs") + 1]
        if q.get("for") and (q.get("token") or q.get("gh_jid")):
            return "greenhouse", q["for"][0].lower(), (q.get("token") or q["gh_jid"])[0]
    if h in ("jobs.lever.co", "jobs.eu.lever.co") and len(path) >= 2:
        return ("lever" if h == "jobs.lever.co" else "levereu"), path[0].lower(), path[1].lower()
    if h == "jobs.ashbyhq.com" and len(path) >= 2:
        return "ashby", path[0].lower(), path[1].lower()
    if h == "jobs.smartrecruiters.com" and len(path) >= 2 and (m := re.match(r"\d{9,}", path[1])):
        return "smartrecruiters", path[0], m.group()
    if h == "apply.workable.com" and "j" in path and path.index("j") + 1 < len(path):
        i = path.index("j")
        return "workable", (path[i - 1].lower() if i else ""), path[i + 1].upper()
    if re.fullmatch(r"[\w-]+\.wd\d+\.myworkdayjobs\.com", h) and "job" in path:
        i = path.index("job")
        if i >= 1 and i + 1 < len(path):
            tail = path[i + 1:]
            tail = tail[:-1] if tail[-1].lower() == "apply" else tail
            return "workday", h, path[i - 1], "/".join(tail)
    return None


def greenhouse_link(client, url: str) -> str | None:
    """The Greenhouse posting behind an employer page's gh_jid, if a board named like the site has that job."""
    p = urlparse(url)
    jid = (parse_qs(p.query).get("gh_jid") or [""])[0]
    parts = (p.hostname or "").lower().split(".")
    if ats(url) or not jid.isdigit() or len(parts) < 2:
        return None
    for slug in dict.fromkeys((parts[-2], re.sub(r"careers$", "", parts[-2]))):
        if slug and fetch(client, f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{jid}").status_code == 200:
            return f"https://job-boards.greenhouse.io/{slug}/jobs/{jid}"
    return None


def key(url: str) -> str:
    """Same posting, same key, whatever tracking or host spelling the source used."""
    a = ats(url)
    if a and a[0] == "greenhouse":
        return f"gh:{a[2]}"
    if a and a[0] == "workday":
        m = re.search(r"_([A-Za-z]*-?\d[\w-]*?)(?:-\d)?$", a[3])
        return f"wd:{a[1].split('.')[0]}:{(m.group(1) if m else a[3]).lower()}"
    if a:
        return ":".join((a[0], *a[2:])).lower()
    p = urlparse(url)
    q = parse_qs(p.query)
    if q.get("gh_jid") and q["gh_jid"][0].isdigit():
        return f"gh:{q['gh_jid'][0]}"
    keep = sorted((k, v) for k, v in parse_qsl(p.query) if not TRACKING.match(k))
    return f"u:{(p.hostname or '').lower().removeprefix('www.')}{p.path.rstrip('/').lower()}{'?' + urlencode(keep) if keep else ''}"


def is_aggregator(url: str, cfg) -> bool:
    h = (urlparse(url).hostname or "").lower()
    return any(h == a or h.endswith("." + a) for a in cfg("sources")["aggregators"])


# ---- feeds -----------------------------------------------------------------------

def _iso(v) -> str | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        v = v / 1000 if v > 1e11 else v
        return datetime.fromtimestamp(v, timezone.utc).isoformat()
    try:
        datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return str(v)
    except ValueError:
        return None


def _row(source, url, title, company, location, posted):
    return {"source": source, "url": (url or "").strip(), "title": (title or "").strip()[:200], "company": (company or "").strip()[:120],
            "location": (location or "").strip()[:200], "posted_at": _iso(posted)}


def parse_agnikulu(text):
    return [_row("agnikulu", u, j.get("title"), j.get("company"), j.get("location"), j.get("posted_date") or j.get("first_seen"))
            for u, j in json.loads(text).items() if not j.get("is_closed") and j.get("is_us", True)]


def parse_applyguy(text):
    return [_row("applyguy", j.get("listingUrl") or j.get("url"), j.get("title"), j.get("company"), j.get("location"), j.get("posted"))
            for j in json.loads(text)["jobs"]]


def parse_mehek(text):
    return [_row("mehek", j.get("Link"), j.get("Role"), j.get("Company"), j.get("Location"), j.get("Posted"))
            for j in csv.DictReader(io.StringIO(text))]


def parse_tarive(text):
    return [_row("tarive", j.get("apply_url") or j.get("url"), j.get("title"), j.get("company"),
                 "; ".join(j.get("locations") or []), j.get("date_posted") or j.get("first_seen"))
            for j in json.loads(text) if j.get("active") and j.get("is_usa")]


def parse_riteshrana(text):
    return [_row("riteshrana", j.get("url"), j.get("title"), j.get("company"), j.get("location"), j.get("posted_at") or j.get("first_seen"))
            for j in json.loads(text)["jobs"] if not j.get("is_closed")]


def parse_openjobs(text):
    d = json.loads(text)
    rows = d if isinstance(d, list) else next(v for v in d.values() if isinstance(v, list))
    return [_row("openjobs", j.get("applyUrl"), j.get("title"), j.get("company"), "; ".join(j.get("locations") or []), j.get("postedAt") or j.get("scrapedAt")) for j in rows]


def parse_jobright(text):
    """README tables. Every link is jobright.ai's own, so these count only where another source has the employer's link."""
    return [_row("jobright", m[2], m[1], m[0], m[3], None)
            for m in re.findall(r"^\| \*\*\[?([^\]|*]+).*?\| \*\*\[([^\]]+)\]\((https://jobright\.ai[^)]+)\)\*\* \| ([^|]+) \|", text, re.M)]


def parse_jobright_full(text):
    """jobright-ai README tables: | **[Company](site)** | **[Title](jobright link)** | Location | Work model | Date |.
    '↳' repeats the company above. Returns rows with the jobright link and the company's site, for resolve_jobright."""
    out, company, site = [], "", ""
    year = datetime.now(timezone.utc).year
    for line in text.splitlines():
        cells = [x.strip() for x in line.strip().strip("|").split("|")]
        if len(cells) < 5 or "jobright.ai/jobs/info" not in cells[1]:
            continue
        m = re.search(r"\[([^\]]+)\]\(([^)]+)\)", cells[0])
        if m:
            company, site = m[1].strip(), m[2].strip()
        elif cells[0].strip("* ") not in ("↳", ""):
            company, site = cells[0].strip("* "), ""
        t = re.search(r"\[([^\]]+)\]\((https://jobright\.ai[^)]+)\)", cells[1])
        if not t or not company:
            continue
        try:
            posted = datetime.strptime(f"{cells[-1].strip()} {year}", "%b %d %Y").replace(tzinfo=timezone.utc).isoformat()
        except ValueError:
            posted = None
        out.append({**_row("jobright", t[2], t[1], company, cells[2], posted), "site": site})
    return out


def _slugs(company: str, site: str) -> list[str]:
    host = re.sub(r"^(?:www|careers|jobs)\.", "", re.sub(r"^https?://", "", site or "").split("/")[0].lower())
    name = re.sub(r"\b(?:inc|llc|ltd|corp|corporation|co|company|group|holdings|technologies|technology)\b\.?", "", company.lower())
    out = [host.split(".")[0] if host else "", re.sub(r"[^a-z0-9]", "", name), re.sub(r"[^a-z0-9]+", "-", name).strip("-")]
    return [x for i, x in enumerate(out) if x and x not in out[:i]]


def workday_sites(c) -> dict:
    """company (lower case) -> (host, site) of its Workday career site, from postings already in the database."""
    out = {}
    for comp, u in c.execute("SELECT company, COALESCE(application_url, url) FROM jobs WHERE url LIKE '%myworkdayjobs.com%' OR application_url LIKE '%myworkdayjobs.com%'"):
        m = re.match(r"https://([\w.-]+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?([\w-]+)", u or "")
        if m and comp:
            out.setdefault(comp.lower(), (m[1], m[2]))
    return out


def workday_search(client, host: str, site: str, title: str) -> list[dict]:
    """Workday career sites' own public search (the JSON the site's search box uses)."""
    tenant = host.split(".")[0]
    try:
        r = fetch(client, f"https://{host}/wday/cxs/{tenant}/{site}/jobs", method="POST",
                  json={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": title})
        posts = r.json().get("jobPostings", []) if r.status_code == 200 else []
    except (httpx.HTTPError, Unsafe, ValueError):
        return []
    return [_row("jobright", f"https://{host}/{site}{p['externalPath']}", p.get("title"), tenant, p.get("locationsText"), None)
            for p in posts if p.get("externalPath")]


def workday_recent(client, c, cfg, terms: list[str], days: int = 7) -> list[dict]:
    """New postings on the Workday sites the database already knows (each site's own public search), for each search term.
    Skip-listed employers are left out; only postings Workday says are at most `days` old are kept."""
    skip = [x.lower() for x in cfg("settings").get("workday_skip_companies") or []]
    sites = {v: k for k, v in workday_sites(c).items() if not any(x in k for x in skip)}

    def one(site_term):
        (host, site), term = site_term
        tenant = host.split(".")[0]
        try:
            r = fetch(client, f"https://{host}/wday/cxs/{tenant}/{site}/jobs", method="POST",
                      json={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": term})
            posts = r.json().get("jobPostings", []) if r.status_code == 200 else []
        except (httpx.HTTPError, Unsafe, ValueError):
            return []
        out = []
        for p in posts:
            m = re.search(r"Posted (Today|Yesterday|(\d+)\+? Days Ago)", p.get("postedOn") or "")
            age = 0 if m and m[1] == "Today" else 1 if m and m[1] == "Yesterday" else int(m[2]) if m and m[2] else 99
            if p.get("externalPath") and age <= days:
                when = (datetime.now(timezone.utc) - timedelta(days=age)).isoformat()
                out.append(_row("workday_known", f"https://{host}/{site}{p['externalPath']}", p.get("title"), sites[(host, site)].title(),
                                p.get("locationsText"), when))
        return out
    senior = re.compile(r"\b(?:senior|sr\.?|lead|principal|staff|manager|director|head|vp|architect|ii|iii|iv|2|3)\b", re.I)
    with ThreadPoolExecutor(8) as ex:
        rows = [x for rows in ex.map(one, [(hs, t) for hs in sites for t in terms]) for x in rows if not senior.search(x["title"])]
    return list({x["url"]: x for x in rows}.values())


def resolve_jobright(client, rows: list[dict], boards: dict | None = None, workday: dict | None = None) -> list[dict]:
    """jobright links lead to jobright, not the employer. Find each posting on the employer's own public Greenhouse, Ashby or
    Lever board (guessed from the company's site and name) by matching the title; postings not found there are dropped."""
    boards = {} if boards is None else boards
    norm = lambda t: re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()  # noqa: E731
    out = []
    for r in rows:
        ck = r["company"].lower()
        if ck not in boards:
            boards[ck] = []
            for slug in _slugs(r["company"], r.get("site", "")):
                for kind in ("greenhouse", "ashby", "lever"):
                    try:
                        code, jobs = poll_board(client, kind, slug)
                    except (httpx.HTTPError, Unsafe, ValueError, KeyError, TypeError, AttributeError):
                        continue
                    if code == 200 and jobs:
                        boards[ck] = jobs
                        break
                if boards[ck]:
                    break
        if not boards[ck] and workday and ck in workday:  # the employer's Workday site, known from earlier postings
            boards[ck] = workday_search(client, *workday[ck], r["title"])
        want = norm(r["title"])
        hit = next((j for j in boards[ck] if norm(j["title"]) == want), None) or \
            next((j for j in boards[ck] if want and (want in norm(j["title"]) or norm(j["title"]) in want)), None)
        city = norm((r["location"] or "").split(",")[0])
        if hit and "myworkdayjobs" in hit["url"] and city and city not in norm(hit["location"]) and city not in norm(hit["url"]):
            hit = next((j for j in boards[ck] if norm(j["title"]) == want and (city in norm(j["location"]) or city in norm(j["url"]))), None)
        if hit:
            out.append(_row("jobright", hit["url"], r["title"], r["company"], r["location"] or hit["location"], r["posted_at"] or hit["posted_at"]))
    return out


def _strip(t):
    import html
    return html.unescape(re.sub(r"<[^>]+>", "", t or "")).strip()


def _places(v):
    return v if isinstance(v, str) else "; ".join(map(str, v or []))


def parse_simplify(text):
    return [_row("simplify", j["url"], j["title"], j["company_name"], _places(j["locations"]), j["date_posted"]) for j in json.loads(text) if j["active"] and j["is_visible"]]


def parse_headcount(text):
    return [_row("headcount", j["apply_url"], j["title"], j["company"], j["locations"], j["posted"]) for j in csv.DictReader(io.StringIO(text))]


def parse_aprameyak(text):
    return [_row("aprameyak", j["url"], j["role"], j["company"], j["location"], j["date_added"]) for j in json.loads(text) if j["type"] == "newgrad"]


def parse_wonofakind(text):
    d = json.loads(text)
    rows = d if isinstance(d, list) else next(v for v in d.values() if isinstance(v, list) and v and isinstance(v[0], dict))
    return [_row("wonofakind", j["url"], j["title"], j["company"], j["location"], j["date_seen"]) for j in rows if j["role_type"] == "New Grad"]


def parse_speedyapply(text):
    out = []
    for line in text.splitlines():
        c = [x.strip() for x in line.strip().strip("|").split("|")]
        if len(c) >= 4 and 'alt="Apply"' in line:
            out.append(_row("speedyapply", re.findall(r'href="([^"]+)"', line)[-1], _strip(c[1]), _strip(c[0]), c[2], None))
    return out


def parse_earlycareerradar(text):
    """The list the public page embeds. Its /api/ is closed to robots and is not used."""
    t, out = text.replace(chr(92) + '"', '"').replace(chr(92) + "u0026", "&"), []
    for x in re.split(r'(?=\{"id":"job_)', t)[1:]:
        def g(k):
            m = re.search(rf'"{k}":"([^"]*)"', x)
            return m[1] if m else ""
        years = re.search(r'"studentYears":\[([^\]]*)', x)
        if '"closed":false' in x and years and "New grad" in years[1]:
            out.append(_row("earlycareerradar", g("applyUrl"), g("title"), g("company"), g("location"), g("postedAt")))
    return out


PARSERS = {"simplify": parse_simplify, "headcount": parse_headcount, "aprameyak": parse_aprameyak, "wonofakind": parse_wonofakind, "speedyapply": parse_speedyapply,
           "earlycareerradar": parse_earlycareerradar, "riteshrana": parse_riteshrana, "openjobs": parse_openjobs, "jobright_swe": parse_jobright, "jobright_da": parse_jobright, "agnikulu": parse_agnikulu, "applyguy": parse_applyguy, "mehek": parse_mehek, "tarive": parse_tarive}


def poll_board(client, kind: str, slug: str) -> tuple[int, list[dict]]:
    if kind == "greenhouse":
        r = fetch(client, f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
        jobs = r.json().get("jobs", []) if r.status_code == 200 else []
        return r.status_code, [_row("forager", f"https://job-boards.greenhouse.io/{slug}/jobs/{j['id']}", j.get("title"), j.get("company_name") or slug,
                                    (j.get("location") or {}).get("name"), j.get("first_published") or j.get("updated_at")) for j in jobs]
    if kind == "lever":
        r = fetch(client, f"https://api.lever.co/v0/postings/{slug}?mode=json")
        jobs = r.json() if r.status_code == 200 else []
        return r.status_code, [_row("forager", j.get("hostedUrl"), j.get("text"), slug, (j.get("categories") or {}).get("location"), j.get("createdAt"))
                               for j in jobs]
    r = fetch(client, f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    jobs = r.json().get("jobs", []) if r.status_code == 200 else []
    return r.status_code, [_row("forager", j.get("jobUrl"), j.get("title"), slug, j.get("location"), j.get("publishedAt"))
                           for j in jobs if j.get("isListed", True)]


# ---- link verification -----------------------------------------------------------

def text_of(markup: str | None) -> str:
    from bs4 import BeautifulSoup
    s = html.unescape(markup or "")
    soup = BeautifulSoup(s, "html.parser")
    for t in soup(["script", "style"]):
        t.decompose()
    for li in soup.find_all("li"):
        li.insert(0, "- ")
    return re.sub(r"\n\s*\n+", "\n", soup.get_text("\n")).replace("- \n", "- ").strip()[:20000]


def _live(title, desc, loc=None, posted=None, company=None, url=None):
    return {"status": "live", "title": title, "description": desc, "location": loc, "posted_at": _iso(posted), "company": company, "url": url}


def verify(client, url: str, boards: dict | None = None) -> dict:
    """{'status': live | dead | error | no_description, ...}. A live result carries the posting's own text."""
    boards = {} if boards is None else boards
    try:
        a = ats(url)
        if a and a[0] == "greenhouse":
            r = fetch(client, f"https://boards-api.greenhouse.io/v1/boards/{a[1]}/jobs/{a[2]}")
            if r.status_code == 200:
                j = r.json()
                return _live(j.get("title"), text_of(j.get("content")), (j.get("location") or {}).get("name"),
                             j.get("first_published") or j.get("updated_at"), j.get("company_name"), f"https://job-boards.greenhouse.io/{a[1]}/jobs/{a[2]}")
        elif a and a[0] in ("lever", "levereu"):
            r = fetch(client, f"https://api.{'eu.' if a[0] == 'levereu' else ''}lever.co/v0/postings/{a[1]}/{a[2]}")
            if r.status_code == 200:
                j = r.json()
                desc = "\n".join([j.get("descriptionPlain") or ""] + [f"{x.get('text')}\n{text_of(x.get('content'))}" for x in j.get("lists") or []]
                                 + [j.get("additionalPlain") or ""])
                return _live(j.get("text"), desc, (j.get("categories") or {}).get("location"), j.get("createdAt"), None, j.get("hostedUrl") or url)
        elif a and a[0] == "ashby":
            if a[1] not in boards:
                r = fetch(client, f"https://api.ashbyhq.com/posting-api/job-board/{a[1]}")
                boards[a[1]] = (r.status_code, {x["id"].lower(): x for x in r.json().get("jobs", [])} if r.status_code == 200 else {})
            code, jobs = boards[a[1]]
            if code == 200:
                j = jobs.get(a[2])
                if not j:
                    return {"status": "dead", "why": "not on the employer's board"}
                return _live(j.get("title"), j.get("descriptionPlain") or text_of(j.get("descriptionHtml")), j.get("location"),
                             j.get("publishedAt"), None, j.get("jobUrl") or url)
            r = httpx.Response(code)
        elif a and a[0] == "smartrecruiters":
            r = fetch(client, f"https://api.smartrecruiters.com/v1/companies/{a[1]}/postings/{a[2]}")
            if r.status_code == 200:
                j = r.json()
                if j.get("active") is False:
                    return {"status": "dead", "why": "inactive"}
                secs = ((j.get("jobAd") or {}).get("sections") or {}).values()
                loc = j.get("location") or {}
                return _live(j.get("name"), "\n".join(f"{s.get('title', '')}\n{text_of(s.get('text'))}" for s in secs if isinstance(s, dict)),
                             ", ".join(str(loc[k]) for k in ("city", "region", "country") if loc.get(k)), j.get("releasedDate"),
                             (j.get("company") or {}).get("name"), url)
        elif a and a[0] == "workable" and a[1]:
            r = fetch(client, f"https://apply.workable.com/api/v2/accounts/{a[1]}/jobs/{a[2]}")
            if r.status_code == 200:
                j = r.json()
                loc = j.get("location") or {}
                return _live(j.get("title"), "\n".join(text_of(j.get(k)) for k in ("description", "requirements", "benefits")),
                             ", ".join(str(loc[k]) for k in ("city", "region", "country") if loc.get(k)), j.get("published"), None, url)
        elif a and a[0] == "workday":
            with WORKDAY:
                if boards.get("_workday_429", 0) >= 3:
                    return {"status": "new", "why": "Workday rate limit, next run"}
                time.sleep(WORKDAY_PAUSE)
                r = fetch(client, f"https://{a[1]}/wday/cxs/{a[1].split('.')[0]}/{a[2]}/job/{a[3]}")
            if r.status_code == 429:
                boards["_workday_429"] = boards.get("_workday_429", 0) + 1
            if r.status_code == 200:
                j = r.json().get("jobPostingInfo") or {}
                if not j or j.get("canApply") is False:
                    return {"status": "dead", "why": "closed"}
                return _live(j.get("title"), text_of(j.get("jobDescription")), j.get("location"), j.get("startDate"),
                             None, j.get("externalUrl") or url)
        elif urlparse(url).hostname == "www.amazon.jobs" and (m := re.search(r"/jobs/(\d+)", url)):
            r = fetch(client, f"https://www.amazon.jobs/en/search.json?job_id_icims[]={m.group(1)}")
            if r.status_code == 200:
                j = next((x for x in r.json().get("jobs", []) if str(x.get("id_icims")) == m.group(1)), None)
                if not j:
                    return {"status": "dead", "why": "not in the employer's search"}
                return _live(j.get("title"), "\n".join([text_of(j.get("description")), "Basic qualifications", text_of(j.get("basic_qualifications")),
                             "Preferred qualifications", text_of(j.get("preferred_qualifications"))]), j.get("normalized_location") or j.get("location"),
                             datetime.strptime(j["posted_date"], "%B %d, %Y").date().isoformat() if j.get("posted_date") else None, j.get("company_name"), url)
        else:
            if gh := greenhouse_link(client, url):
                return verify(client, gh, boards)
            r = fetch(client, url, headers={"User-Agent": "Mozilla/5.0 (compatible; job-feed-reader/1.0)"})
            final = str(r.request.url)
            if r.status_code == 200 and final != url and ats(final) and ats(final) != a:
                return verify(client, final, boards)  # short links and employer pages that forward to an ATS
            if r.status_code == 200:
                d = json_ld(r.text)
                if d and d.get("expired"):
                    return {"status": "dead", "why": "past validThrough"}
                if d:
                    return _live(d["title"], d["description"], d["location"], d["posted_at"], d["company"], final)
                if m := re.search(r"(?:greenhouse\.io/(?:embed/job_board(?:/js)?\?for=|v1/boards/))([\w-]+)", r.text):
                    if jid := parse_qs(urlparse(final).query).get("gh_jid"):
                        return verify(client, f"https://job-boards.greenhouse.io/{m.group(1)}/jobs/{jid[0]}")
                if CLOSED.search(text_of(r.text)[:3000]):
                    return {"status": "dead", "why": "page says closed"}
                return {"status": "no_description", "why": "page has no readable posting", "url": final}
        if r.status_code in (404, 410):
            return {"status": "dead", "why": f"HTTP {r.status_code}"}
        if r.status_code == 429:
            return {"status": "new", "why": "rate limited, next run"}
        return {"status": "error", "why": f"HTTP {r.status_code}"}
    except Unsafe:
        return {"status": "dead", "why": "unsafe URL"}
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as e:
        return {"status": "error", "why": type(e).__name__}


def json_ld(page: str) -> dict | None:
    from bs4 import BeautifulSoup
    for tag in BeautifulSoup(page, "html.parser").find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "", strict=False)
        except ValueError:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for d in items:
            if not (isinstance(d, dict) and "JobPosting" in str(d.get("@type")) and d.get("title") and d.get("description")):
                continue
            org, loc = d.get("hiringOrganization"), d.get("jobLocation") or {}
            locs = loc if isinstance(loc, list) else [loc]
            addr = [x.get("address") for x in locs if isinstance(x, dict) and isinstance(x.get("address"), dict)]
            where = "; ".join(", ".join(str(x[k]) for k in ("addressLocality", "addressRegion", "addressCountry") if isinstance(x.get(k), str)) for x in addr[:5])
            end = _iso(d.get("validThrough"))
            expired = False
            if end:
                e = datetime.fromisoformat(end.replace("Z", "+00:00"))
                expired = (e if e.tzinfo else e.replace(tzinfo=timezone.utc)) < datetime.now(timezone.utc) - timedelta(days=1)
            return {"title": str(d["title"]), "description": text_of(str(d["description"])), "location": where or None, "posted_at": _iso(d.get("datePosted")),
                    "company": org.get("name") if isinstance(org, dict) else None, "expired": expired}
    return None


# ---- tables ------------------------------------------------------------------------

def tables(c) -> None:
    c.execute("""CREATE TABLE IF NOT EXISTS feed_jobs (key TEXT PRIMARY KEY, url TEXT, title TEXT, company TEXT, location TEXT, posted_at TEXT,
        status TEXT, reason TEXT, direct INTEGER, job_url TEXT, checks INTEGER DEFAULT 0, graduation TEXT, first_seen TEXT, checked_at TEXT)""")
    c.execute("CREATE TABLE IF NOT EXISTS feed_seen (source TEXT, key TEXT, first_seen TEXT, last_seen TEXT, PRIMARY KEY (source, key))")
    c.execute("CREATE TABLE IF NOT EXISTS feed_boards (kind TEXT, slug TEXT, polled_at TEXT, code INTEGER, jobs INTEGER, PRIMARY KEY (kind, slug))")
    c.execute("CREATE TABLE IF NOT EXISTS feed_runs (at TEXT, source TEXT, listed INTEGER, new INTEGER, error TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS feed_state (source TEXT PRIMARY KEY, etag TEXT)")
    c.commit()


def prior_applications(path) -> list[dict]:
    """Applications recorded outside ApplyPilot (the job-apply plugin's log). Only company and role are used."""
    out = []
    try:
        for line in path.read_text().splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("company") and e.get("role"):
                out.append({"url": f"prior:{e['company']}:{e['role']}", "company": e["company"], "title": e["role"], "location": "", "strategy": "prior"})
    except OSError:
        pass
    return out


# ---- run -----------------------------------------------------------------------------

def collect(c, cfg, client) -> dict:
    """Read every source, remember which source listed which posting."""
    sc, out = cfg("sources"), {}
    batches: dict[str, list[dict]] = {}
    for name, f in (sc.get("feeds") or {}).items():
        if not f.get("enabled"):
            continue
        err = None
        rows: list[dict] = []
        try:
            old = c.execute("SELECT etag FROM feed_state WHERE source=?", (name,)).fetchone()
            r = fetch(client, f["url"], headers={**UA, **({"If-None-Match": old[0]} if old and old[0] else {})})
            if r.status_code == 304:
                err = "unchanged"
            elif r.status_code != 200:
                err = f"HTTP {r.status_code}"
            else:
                if f.get("resolve") == "jobright":  # newest rows first; each matched to the employer's own posting or dropped
                    rows = resolve_jobright(client, parse_jobright_full(r.text)[:f.get("newest", 300)], workday=workday_sites(c))
                else:
                    rows = [x for x in PARSERS[name](r.text) if x["url"].startswith("http") and x["title"]]
                c.execute("INSERT OR REPLACE INTO feed_state VALUES (?,?)", (name, r.headers.get("etag")))
        except (httpx.HTTPError, Unsafe, ValueError, KeyError, TypeError, AttributeError) as e:
            err = type(e).__name__
        batches[name] = rows
        out[name] = {"listed": len(rows), "error": err}
    wk = sc.get("workday_known") or {}
    if wk.get("enabled"):
        try:
            batches["workday_known"] = workday_recent(client, c, cfg, wk.get("terms") or ["software engineer"], wk.get("days", 7))
            out["workday_known"] = {"listed": len(batches["workday_known"]), "error": None}
        except Exception as e:  # noqa: BLE001
            batches["workday_known"], out["workday_known"] = [], {"listed": 0, "error": type(e).__name__}
    for name, f in (sc.get("boards") or {}).items():
        if not f.get("enabled"):
            continue
        rows, codes = [], Counter()
        for kind, u in f["lists"].items():
            if c.execute("SELECT COUNT(*) FROM feed_boards WHERE kind=?", (kind,)).fetchone()[0]:
                continue
            try:
                r = fetch(client, u)
                slugs = [s for s in r.json() if isinstance(s, str) and re.fullmatch(r"[\w.-]{1,80}", s)]
                c.executemany("INSERT OR IGNORE INTO feed_boards VALUES (?,?,NULL,NULL,NULL)", [(kind, s) for s in slugs])
            except (httpx.HTTPError, Unsafe, ValueError) as e:
                codes[type(e).__name__] += 1
        if "greenhouse" in f["lists"]:  # companies a feed linked to that the published list lacks
            found = {a[1] for (u,) in c.execute("SELECT url FROM feed_jobs WHERE url LIKE '%greenhouse.io/%'") if (a := ats(u)) and a[0] == "greenhouse"}
            c.executemany("INSERT OR IGNORE INTO feed_boards VALUES ('greenhouse',?,NULL,NULL,NULL)", [(x,) for x in sorted(found) if re.fullmatch(r"[\w.-]{1,80}", x)])
        month = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        todo = c.execute("""SELECT kind, slug FROM feed_boards WHERE NOT (COALESCE(code,0)=404 AND polled_at > ?)
            ORDER BY polled_at IS NOT NULL, polled_at, random() LIMIT ?""", (month, f["per_run"])).fetchall()

        def one(t):
            try:
                return (*t, *poll_board(client, *t))
            except (httpx.HTTPError, Unsafe, ValueError, KeyError, TypeError, AttributeError):
                return (*t, 0, [])
        with ThreadPoolExecutor(8) as ex:
            for kind, slug, code, jobs in ex.map(one, [tuple(t) for t in todo]):
                codes[code] += 1
                c.execute("UPDATE feed_boards SET polled_at=?, code=?, jobs=? WHERE kind=? AND slug=?", (now(), code, len(jobs), kind, slug))
                rows += [x for x in jobs if x["url"].startswith("http") and x["title"]]
        batches[name] = rows
        out[name] = {"listed": len(rows), "boards": dict(codes), "error": None}
    for name, rows in batches.items():
        new = 0
        for x in rows:
            k = key(x["url"])
            new += c.execute("INSERT OR IGNORE INTO feed_seen VALUES (?,?,?,?)", (name, k, now(), now())).rowcount
            c.execute("UPDATE feed_seen SET last_seen=? WHERE source=? AND key=?", (now(), name, k))
            c.execute("INSERT OR IGNORE INTO feed_jobs (key,url,title,company,location,posted_at,status,first_seen) VALUES (?,?,?,?,?,?,'new',?)",
                      (k, x["url"], x["title"], x["company"], x["location"], x["posted_at"], now()))
            # A source that has the employer's own link beats one that only has a middleman's.
            old = c.execute("SELECT url, status FROM feed_jobs WHERE key=?", (k,)).fetchone()
            if old["status"] == "new" and is_aggregator(old["url"], cfg) and not is_aggregator(x["url"], cfg):
                c.execute("UPDATE feed_jobs SET url=? WHERE key=?", (x["url"], k))
        out[name]["new"] = new
        c.execute("INSERT INTO feed_runs VALUES (?,?,?,?,?)", (now(), name, out[name]["listed"], new, out[name]["error"]))
    c.commit()
    return out


def prefilter(job: dict, cfg) -> str | None:
    """Filters that need no description. Vague new-grad titles wait for one."""
    why = matching.reject_reason(job, cfg)
    if why == "no enabled category" and any(matching.has_any(job["title"], (x.get("ambiguous_titles") or {}).get("titles"))
                                            for x in cfg("categories")["categories"].values() if x.get("enabled")):
        why = None
    return why or eligibility.reject(job, cfg)


def run(c, db, cfg, prior_log, client=None) -> dict:
    tables(c)
    cfg = functools.lru_cache(maxsize=None)(cfg)  # the YAML is read once per run, not once per posting
    client = client or make_client()
    started = time.time()
    out = {"sources": collect(c, cfg, client), "results": Counter()}
    sc = cfg("sources")

    def done(k, status, reason="", **kw):
        out["results"][status] += 1
        sets = {"status": status, "reason": reason, "checked_at": now(), **kw}
        c.execute(f"UPDATE feed_jobs SET {', '.join(f'{x}=?' for x in sets)} WHERE key=?", (*sets.values(), k))

    todo = []
    for r in c.execute("SELECT * FROM feed_jobs WHERE status='new' OR (status='error' AND checks < ?)", (sc["max_failed_checks"],)).fetchall():
        j = dict(r)
        if why := prefilter({**j, "full_description": ""}, cfg):
            done(j["key"], "filtered", why)
        else:
            todo.append(j)
    c.commit()
    todo.sort(key=lambda j: matching.age_hours({"posted_at": j["posted_at"]}) if j["posted_at"] else 1e9)

    # Applied, queued and known jobs, by canonical link and by company+title+city.
    known = [dict(r) for r in c.execute("SELECT * FROM jobs")]
    keys = {key(u) for j in known for u in (j["url"], j["application_url"]) if u and str(u).startswith("http")}
    sigs = {matching.dedupe_key(j) for j in known}
    prior = {tuple(matching.dedupe_key(p).split("|")[:2]) for p in prior_applications(prior_log)}
    todo, rest = todo[:sc["verify_per_run"]], todo[sc["verify_per_run"]:]
    out["waiting"] = len(rest)

    def dup(j):
        k = matching.dedupe_key(j)
        return j["key"] in keys or k in sigs or tuple(k.split("|")[:2]) in prior
    checks = []
    for j in todo:
        if dup(j):
            done(j["key"], "duplicate", "already known or applied")
        else:
            checks.append(j)
    c.commit()
    boards: dict = {}
    with ThreadPoolExecutor(8) as ex:
        for j, v in zip(checks, ex.map(lambda j: verify(client, j["url"], boards), checks)):
            k = j["key"]
            n = {"checks": (j["checks"] or 0) + 1}
            final = v.get("url") or j["url"]
            direct = 0 if is_aggregator(final, cfg) else 1
            if v["status"] == "new":
                out["results"]["deferred"] += 1
                continue
            if v["status"] != "live":
                done(k, v["status"], v.get("why", ""), direct=direct if v["status"] == "no_description" else 0, **n)
                continue
            if len(v["description"] or "") < 200:
                done(k, "no_description", "empty description", direct=direct, **n)
                continue
            full = {"key": k, "url": final, "title": v["title"] or j["title"], "company": v["company"] or j["company"],
                    "location": v["location"] or j["location"], "posted_at": v["posted_at"] or j["posted_at"],
                    "full_description": v["description"], "application_url": final, "strategy": "feed"}
            grad = eligibility.graduation(full["title"], full["full_description"],
                                          tuple(map(int, str(sc["eligibility"]["graduation"]).split("-"))))[0]
            why = matching.reject_reason(full, cfg) or eligibility.reject(full, cfg)
            info = {"title": full["title"], "company": full["company"], "location": full["location"], "posted_at": full["posted_at"],
                    "direct": direct, "graduation": grad, **n}
            if why:
                done(k, "ineligible" if why.split(":")[0] in ("graduation", "degree", "experience") or why.startswith("requires") else "filtered", why, **info)
                continue
            if not direct:
                done(k, "not_direct", "link is a middleman's, not the employer's", **info)
                continue
            fk = key(final)
            sig = matching.dedupe_key(full)
            if dup(full) or fk in keys:
                c.execute("INSERT OR IGNORE INTO feed_seen SELECT source, ?, first_seen, last_seen FROM feed_seen WHERE key=?", (fk, k))
                done(k, "duplicate", "already known or applied", **info)
                continue
            keys.update({k, fk})
            sigs.add(sig)
            stored = store(c, db, full, j["key"])
            done(k, "eligible", "", job_url=stored, **info)
    c.commit()
    out["results"] = dict(out["results"])
    out["seconds"] = round(time.time() - started)
    return out


def store(c, db, j: dict, k: str) -> str:
    from applypilot.discovery.url_normalize import canonicalize_application_url
    sources = "+".join(r[0] for r in c.execute("SELECT source FROM feed_seen WHERE key=? ORDER BY source", (k,)))
    url = canonicalize_application_url(j["url"])
    db.store_jobs(c, [{"url": url, "title": j["title"], "location": j["location"]}], sources or "feed", "feed")
    c.execute("""UPDATE jobs SET company=?, full_description=?, application_url=?, posted_at=?, detail_scraped_at=?
        WHERE url=? AND full_description IS NULL""", (j["company"], j["full_description"], j["application_url"], j["posted_at"], now(), url))
    if c.execute("SELECT state FROM jobs WHERE url=?", (url,)).fetchone()[0] in (None, "discovered"):
        c.commit()
        db.transition_state(c, url, "enriched", reason=f"feed: {sources}", force=True)
    return url


def check_jobspy(c, cfg, client=None) -> dict:
    """Same link and eligibility checks for JobSpy's postings that have not been looked at yet."""
    tables(c)
    client = client or make_client()
    out, boards = Counter(), {}
    rows = [dict(r) for r in c.execute("""SELECT * FROM jobs WHERE strategy='jobspy' AND full_description IS NOT NULL
        AND apply_status IS NULL AND url NOT IN (SELECT job_url FROM feed_jobs WHERE job_url IS NOT NULL AND status != 'error')""")]
    todo = [j for j in rows if str(j["application_url"] or "").startswith("http") and not is_aggregator(j["application_url"], cfg)]

    def put(j, status, reason, direct):
        k = key(j["application_url"]) if direct else key(j["url"])
        out[status] += 1
        c.execute("INSERT OR IGNORE INTO feed_seen VALUES ('jobspy',?,?,?)", (k, now(), now()))
        c.execute("""INSERT INTO feed_jobs (key,url,title,company,location,posted_at,status,reason,direct,job_url,checks,first_seen,checked_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?) ON CONFLICT(key) DO UPDATE SET checks=checks+1, job_url=COALESCE(job_url, excluded.job_url),
            status=CASE WHEN feed_jobs.status IN ('new','error') THEN excluded.status ELSE feed_jobs.status END""",
                  (k, j["application_url"] or j["url"], j["title"], j["company"], j["location"], j["posted_at"], status, reason, int(direct), j["url"], now(), now()))
    linked = {j["url"] for j in todo}
    for j in rows:
        if j["url"] not in linked:
            put(j, "not_direct", "no employer link", False)
    with ThreadPoolExecutor(6) as ex:
        for j, v in zip(todo, ex.map(lambda j: verify(client, j["application_url"], boards), todo)):
            why = matching.reject_reason(j, cfg) or eligibility.reject(j, cfg)
            if v["status"] == "new":
                continue
            if v["status"] in ("dead", "error"):
                put(j, v["status"], v.get("why", ""), True)
            elif why:
                put(j, "ineligible" if why.split(":")[0] in ("graduation", "degree", "experience") or why.startswith("requires") else "filtered", why, True)
            else:
                # JobSpy already has the posting's text, so a page without readable text still counts as a working link.
                put(j, "eligible", "", not is_aggregator(v.get("url") or j["application_url"], cfg))
    c.commit()
    return dict(out)


def dead_links(c) -> set[str]:
    tables(c)
    return {r[0] for r in c.execute("SELECT job_url FROM feed_jobs WHERE status='dead' AND job_url IS NOT NULL")}


def report(c) -> dict:
    """Per source: what it listed, how its links fared, and what only it contributed."""
    tables(c)
    out = {}
    for (s,) in c.execute("SELECT DISTINCT source FROM feed_seen").fetchall():
        rows = c.execute("SELECT f.*, (SELECT COUNT(*) FROM feed_seen x WHERE x.key=f.key) AS n FROM feed_seen s JOIN feed_jobs f USING (key) WHERE s.source=?", (s,)).fetchall()
        st = Counter(r["status"] for r in rows)
        checked = [r for r in rows if r["checks"]]
        failed = sum(r["status"] in ("dead", "error") for r in checked)
        out[s] = {"listed": len(rows), "checked": len(checked), "failed": failed,
                  "failure_rate": round(failed / len(checked), 3) if checked else None,
                  "valid_direct_links": sum(r["direct"] == 1 and r["status"] not in ("dead", "error") for r in checked),
                  "eligible": st["eligible"], "unique_eligible": sum(r["status"] == "eligible" and r["n"] == 1 for r in rows),
                  "explicit_2027": sum(r["status"] == "eligible" and r["graduation"] == "eligible" for r in rows), "status": dict(st)}
    return out
