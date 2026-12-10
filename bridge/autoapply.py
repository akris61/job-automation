"""Greenhouse applications without a model in the browser. Screening uses the public API; Playwright fills, checks and submits.

  autoapply.py screen          the jobs whose forms saved answers cover, and every question that blocks the rest; no browser
  autoapply.py fill N          fill N, submit nothing
  autoapply.py submit N        fill, check, submit, verify
  options: llm (Flash-Lite answers unfamiliar questions from a quoted line of the owner's own material), headless

Nothing is submitted unless config/settings.yaml allow_real_submissions is true AND the job is approved in the queue. CAPTCHAs, email
codes, accounts, unapproved consents and unknown questions are skipped, never worked around.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import answers  # noqa: E402
import applicant  # noqa: E402
import forms  # noqa: E402
import bridge as b  # noqa: E402
import sources as s  # noqa: E402

SHOTS = Path(b.os.environ["APPLYPILOT_DIR"]) / "autoapply"


CACHE: dict = {}
LIMIT = 30  # seconds for one form


def screen(job: dict, client, guess=None, infer=None, page=None) -> dict:
    """Whether this job's form can be completed from saved answers. No browser."""
    a = s.ats(b.apply_url(job) or "")
    if a and a[0] in ("ashby", "lever", "workable"):
        prof = answers.load_profile(Path(b.os.environ["APPLYPILOT_DIR"]))
        try:
            if a[0] == "workable":
                r = s.fetch(client, f"https://apply.workable.com/api/v1/jobs/{a[2]}/form")
                if r.status_code != 200:
                    return {"ok": False, "why": f"HTTP {r.status_code}"}
                qs = forms.workable_questions(r.json())
                url = f"https://apply.workable.com/{a[1]}/j/{a[2]}/apply/"
            elif a[0] == "lever":
                r = s.fetch(client, f"https://jobs.lever.co/{a[1]}/{a[2]}/apply")
                if r.status_code != 200:
                    return {"ok": False, "why": f"HTTP {r.status_code}"}
                qs = forms.lever_questions(r.text)
                url = f"https://jobs.lever.co/{a[1]}/{a[2]}/apply"
            else:
                if page is None:
                    return {"ok": False, "why": "needs a browser"}
                url = f"https://jobs.ashbyhq.com/{a[1]}/{a[2]}/application"
                qs = CACHE.get(url) or forms.ashby_read(page, url)
                CACHE[url] = qs
        except Exception as e:
            return {"ok": False, "why": f"form not readable: {type(e).__name__} {str(e)[:40]}"}
        p = answers.plan(qs, prof, job["company"] or a[1], guess, infer)
        if any(q["required"] and q["kind"] in ("Date", "Score", "Multi") and q["fields"][0]["name"] in p["answers"] for q in qs):
            p["blocked"].append(("unsupported field", "date, score or multiple choice"))
        return {"ok": not p["blocked"], "why": "; ".join(f"{k}: {l[:70]}" for k, l in p["blocked"]), "ats": a[0], "form": url, "slug": a[1], "id": a[2], **p}
    if a and a[0] == "workday":  # multi-step wizard with an account per employer: bridge/workday.py, one job at a time, stops on Review
        return {"ok": False, "why": "workday: run bridge/workday.py fill URL"}
    if not a or a[0] != "greenhouse":
        return {"ok": False, "why": f"unsupported form: {a[0] if a else 'other'}"}
    r = s.fetch(client, f"https://boards-api.greenhouse.io/v1/boards/{a[1]}/jobs/{a[2]}?questions=true")
    if r.status_code != 200:
        return {"ok": False, "why": f"HTTP {r.status_code}"}
    d = r.json()
    qs = list(d.get("questions") or [])
    for x in d.get("compliance") or []:
        qs += [q for q in x.get("questions") or [] if q.get("required")]
    for x in ((d.get("demographic_questions") or {}).get("questions") or []):
        if x.get("required"):  # labelled so that it is always treated as demographic, whatever its wording
            qs.append({"label": "gender/race survey: " + (x.get("label") or ""), "required": True,
                       "fields": [{"name": str(x["id"]), "type": "select", "values": [{"label": o["label"]} for o in x.get("answer_options") or []]}]})
    if any(x.get("requires_consent") or x.get("requires_processing_consent") for x in d.get("data_compliance") or []):
        return {"ok": False, "why": "consent"}
    p = answers.plan(qs, answers.load_profile(Path(b.os.environ["APPLYPILOT_DIR"])), job["company"] or a[1], guess, infer)
    return {"ok": not p["blocked"], "why": "; ".join(f"{k}: {l[:70]}" for k, l in p["blocked"]), "slug": a[1], "id": a[2], **p}


def challenge(page) -> str | None:
    for f in page.frames:
        if re.search(r"recaptcha/(api2|enterprise)/bframe|hcaptcha\.com.*challenge|challenges\.cloudflare", f.url):
            el = f.frame_element()
            box = el.bounding_box()
            if box and box["height"] > 150 and box["width"] > 150 and el.is_visible():
                return "captcha"
    if page.locator("input[id^=security-input], input[name*=security_code]").first.is_visible():
        return "email security code"
    return None


LEFTOVERS = r"""() => {
  const out = [];
  for (const fs of document.querySelectorAll('fieldset')) {
    const boxes = [...fs.querySelectorAll('input[type=checkbox]')];
    if (!boxes.length || boxes.some(b => b.checked)) continue;
    const req = fs.querySelector('[aria-required=true], [required]') || /\*/.test((fs.querySelector('legend') || {}).innerText || '');
    if (!req) continue;
    const lab = b => ((document.querySelector(`label[for="${b.id}"]`) || {}).innerText || '').replace(/\s+/g, ' ').trim();
    out.push({q: ((fs.querySelector('legend') || {}).innerText || '').replace(/\s+/g, ' ').replace(/\*$/, '').trim(), ids: boxes.map(b => b.id), opts: boxes.map(lab)});
  }
  return out;
}"""
CONSENT = re.compile(r"consent|agree|acknowledge|i have read|privacy|personal information|data processing|terms (?:and|&) conditions|policy", re.I)


def fill_leftovers(page) -> list[str]:
    """Required checkbox lists the plan left empty (2026-12-09). A consent box is ticked; any other list goes to Gemini with the
    owner's saved context and only listed options are ticked. Gemini off or no answer: left empty, and the form is skipped."""
    bad = []
    for g in page.evaluate(LEFTOVERS):
        if len(g["opts"]) == 1 and CONSENT.search(g["q"] + " " + g["opts"][0]):
            page.locator(f'[id="{g["ids"][0]}"]').check(force=True)
            continue
        if b.os.environ.get("GEMINI_API_KEY", "unused") == "unused":
            continue
        me = applicant.load()
        ctx = {"facts": me.get("answers", {}), "employers_on_resume": me.get("resume_employers", []), "rules": me.get("ai_context", [])}
        msg = ("A job application checkbox question for one applicant. Using ONLY the context, return a JSON list of every option "
               "that is true for the applicant, copied exactly (at least one). For skills, tick the ones the applicant's background supports.\n"
               f"CONTEXT: {json.dumps(ctx)}\nQUESTION: {g['q']}\nOPTIONS: {json.dumps(g['opts'])}")
        try:
            picks = json.loads(re.search(r"\[.*\]", b.chat([{"role": "user", "content": msg}], max_tokens=300), re.S).group())
        except Exception:
            picks = []
        for v in picks:
            if v in g["opts"]:
                page.locator(f'[id="{g["ids"][g["opts"].index(v)]}"]').check(force=True)
        if not any(page.locator(f'[id="{i}"]').is_checked() for i in g["ids"]):
            bad.append(f"checkbox list: {g['q'][:60]}")
    return bad


def fill(page, plan: dict, resume: Path) -> list[str]:
    """Fill every planned field and read each one back. Returns what did not stick."""
    bad, began = [], time.time()
    eth = (applicant.get("answers") or {}).get("hispanic_ethnicity")  # only if you saved it
    if eth and page.locator("#hispanic_ethnicity").count():  # race is asked only after "No" here; declining the first removes the second
        race = plan["answers"].pop("race", None)
        plan["answers"]["hispanic_ethnicity"] = eth
        if race:
            plan["answers"]["race"] = race  # shown once the answer above is No
    for name, value in plan["answers"].items():
        if time.time() - began > 18:
            return ["30 second limit"]
        el = page.locator(f'[id="{name}"]').first
        try:
            if value == "RESUME":
                for attempt in range(3):  # a file set before the page is ready is silently lost
                    page.locator("input[type=file]#resume").set_input_files(str(resume))
                    try:
                        page.get_by_text(resume.name).first.wait_for(timeout=6000)
                        break
                    except Exception:
                        if attempt == 2:
                            raise
                continue
            ticks = page.locator(f'input[type=checkbox][id^="{name}_"], input[type=radio][id^="{name}_"]')
            if not el.count() and ticks.count() or el.count() and el.evaluate("e => e.tagName") == "FIELDSET":
                plan.setdefault("touched", []).append(name)
                for t in ticks.all():
                    if re.sub(r"\s+", " ", page.locator(f'label[for="{t.get_attribute("id")}"]').first.inner_text()).strip() == re.sub(r"\s+", " ", value).strip():
                        t.check(force=True)
                if sum(t.is_checked() for t in ticks.all()) != 1:
                    bad.append(name)
                continue
            el.wait_for(state="attached", timeout=5000)
            digits = lambda t: re.sub(r"\D", "", t)[-10:]  # noqa: E731
            have = current(el)
            if have and (have == value.strip() or (name == "phone" and digits(have) == digits(value))
                         or ("linkedin.com/in/" in value and "linkedin.com/in/" in have)):
                continue  # Simplify already has it
            plan.setdefault("touched", []).append(name)
            if el.get_attribute("role") == "combobox":
                el.click()
                el.press_sequentially(value[:40], delay=20)
                opt = page.locator("[class*=select__option]").filter(has_text=re.compile(rf"^\s*{re.escape(value.strip())}\s*$")).first
                opt.click(timeout=6000)
                got = el.locator("xpath=ancestor::*[contains(@class,'select__control')][1]").inner_text()
                if value.strip() not in got:
                    bad.append(name)
            else:
                el.fill(value)
                if digits(el.input_value()) != digits(value) if name == "phone" else el.input_value() != value:
                    bad.append(name)
        except Exception as e:
            bad.append(f"{name} ({type(e).__name__})")
    for name, value, pat in ((f"{f}--0", v, rx) for f, v, rx in applicant.get("education", [])):
        el = page.locator(f'[id="{name}"]').first
        if not el.count() or current(el):
            if el.count() and name.startswith(("school", "degree", "discipline", "end")) and value.lower() not in current(el).lower():
                bad.append(f"{name}: {current(el)[:30]}")  # e.g. the community-college row listed as a Computer Science degree
            continue
        try:
            if pat is None:
                el.fill(value)
            else:
                el.click()
                el.press_sequentially(value, delay=30)
                page.locator("[class*=select__option]").filter(has_text=re.compile(pat, re.I)).first.click(timeout=8000)
        except Exception as e:
            bad.append(f"{name} ({type(e).__name__})")
    for q in ("country", "candidate-location"):  # shown by newer forms, absent from the API
        el = page.locator(f'[id="{q}"]').first
        if el.count() and el.get_attribute("aria-required") == "true" and q not in plan["answers"] and not current(el):
            try:
                el.click()
                el.press_sequentially("United States" if q == "country" else applicant.get("city_search", ""), delay=30)
                page.locator("[class*=select__option]").filter(has_text=re.compile(re.escape("United States" if q == "country" else applicant.get("city_option", "")))).first.click(timeout=8000)
            except Exception as e:
                bad.append(f"{q} ({type(e).__name__})")
    for g in page.locator("input[type=checkbox][id^=gdpr_][aria-required=true], input[type=checkbox][id^=gdpr_][required]").all():
        if g.is_visible() and not g.is_checked():  # required consent to process the survey answers (owner: tick required consents)
            g.check(force=True)
    bad += fill_leftovers(page)
    empty = page.evaluate("""() => [...document.querySelectorAll('[aria-required=true], [required]')].filter(e => e.offsetParent && e.type !== 'file').filter(e => {
        const c = e.closest('[class*=select__control]');
        if (c) return !c.querySelector('[class*=single-value], [class*=multi-value]');
        if (e.tagName === 'FIELDSET') return !e.querySelector('input:checked');  // a checkbox question: its wrapper has no value
        return ['checkbox','radio'].includes(e.type) ? ![...document.getElementsByName(e.name)].some(x => x.checked) : !e.value;
      }).map(e => e.id || e.name)""")
    if page.evaluate("() => [...document.querySelectorAll('input[type=file]')].filter(e => e.id !== 'resume').some(e => e.files.length)") or page.locator("[aria-label='Cover Letter'] [class*=file], [class*=file-upload]").filter(has_text=re.compile("cover.?letter.*\\.(pdf|docx?)", re.I)).count():
        bad.append("a file nobody chose is attached")
    up = page.evaluate("""() => [...document.querySelectorAll('input[type=file]')].flatMap(e => [...e.files].map(f => [e.id, f.name, f.size]))""")
    if any(i != "resume" or nm != resume.name or sz != resume.stat().st_size for i, nm, sz in up):
        bad.append(f"uploads: {up}")
    return bad + [f"empty: {x}" for x in empty if x]


def tab(browser):
    """A tab to work in. In background mode (APPLY_BACKGROUND=1) reuse one tab: on macOS a new tab brings Chrome to the front."""
    pages = browser.contexts[0].pages
    if b.os.environ.get("APPLY_BACKGROUND") == "1" and pages:
        return pages[0]
    return browser.contexts[0].new_page()


def close_tab(page):
    if b.os.environ.get("APPLY_BACKGROUND") != "1":
        page.close()


def connect(p):
    """A dedicated, plain Chrome profile. Chrome launched by Playwright itself stalls on these forms (2026-11-30)."""
    port = int(b.os.environ.get("CDP_PORT", 9333))  # a second port = a second Chrome, for runs in parallel
    at = f"http://127.0.0.1:{port}"
    try:
        br = p.chromium.connect_over_cdp(at)
        if not br.contexts[0].pages:  # a window the owner closed leaves nothing to open a tab in
            br.contexts[0].new_page()
        return br
    except Exception:
        prof = Path(b.os.environ["APPLYPILOT_DIR"]).parent / ("chrome-apply" if port == 9333 else f"chrome-apply-{port}")
        prof.mkdir(mode=0o700, parents=True, exist_ok=True)
        import shutil
        chrome = b.os.environ.get("CHROME_PATH") or next((c for c in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                  shutil.which("google-chrome"), shutil.which("google-chrome-stable"), shutil.which("chromium")) if c and Path(c).exists()), None)
        if not chrome:
            raise b.BridgeError("Chrome not found: install Google Chrome or set CHROME_PATH")
        # APPLY_BACKGROUND=1: a normal Chrome window parked off to the side, never brought to the front (2026-12-09).
        # (Headless Chrome is not an option: Workday hides its Apply button from it.)
        # Chrome throttles hidden or covered windows until their pages stop running (blank Workday pages, 2026-12-09): turn that off.
        hidden = ["--window-position=3000,0", "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
                  "--disable-background-timer-throttling"] if b.os.environ.get("APPLY_BACKGROUND") == "1" else []
        args = [f"--user-data-dir={prof}", "--remote-debugging-address=127.0.0.1", *hidden,
                f"--remote-debugging-port={port}", "--no-first-run", "--no-default-browser-check", "--window-size=1400,950", "about:blank"]
        app = chrome.split(".app/")[0] + ".app" if ".app/" in chrome else None
        # macOS: `open -g -n` starts a new Chrome without activating it, so the owner's window keeps focus (2026-12-09)
        cmd = ["open", "-g", "-n", "-a", app, "--args", *args] if hidden and app and sys.platform == "darwin" else [chrome, *args]
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(30):  # a profile reopened after a crash or kill takes longer than a fresh one
            time.sleep(1)
            try:
                return p.chromium.connect_over_cdp(at)
            except Exception:
                continue
        return p.chromium.connect_over_cdp(at)


def current(el) -> str:
    if el.get_attribute("role") == "combobox":
        box = el.locator("xpath=ancestor::*[contains(@class,'select__control')][1]")
        return " ".join(box.locator("[class*=single-value], [class*=multi-value__label]").all_inner_texts()).strip()
    return el.input_value().strip()


def clear_unverified(page, plan: dict) -> list[str]:
    """Anything Simplify put in a question the plan does not answer is removed; what cannot be removed stops the application."""
    stuck = []
    for el in page.locator("form input[id^=question_], form textarea[id^=question_], form input[role=combobox]").all():
        name = el.get_attribute("id") or ""
        if el.get_attribute("type") in ("checkbox", "radio") and (not el.is_checked() or re.sub(r"_\d+$", "", name) in plan["answers"]):
            continue  # an unticked box holds nothing, whatever its value attribute says
        if name in plan["answers"] or not re.match(r"question_|\d+$", name) or el.get_attribute("type") == "file" or not current(el):
            continue
        try:
            if el.get_attribute("role") == "combobox":
                el.locator("xpath=ancestor::*[contains(@class,'select__control')][1]").locator("[aria-label='Clear selections'], [class*=clear-indicator]").first.click(timeout=3000)
            else:
                el.fill("")
            if current(el):
                stuck.append(f"unverified: {name}")
        except Exception:
            stuck.append(f"unverified: {name}")
    return stuck


def apply_one(job: dict, plan: dict, browser, submit: bool) -> dict:
    t = time.time()
    return _apply(job, plan, browser, submit) | {"seconds": round(time.time() - t)}


def left(opened: float) -> float:
    return LIMIT - (time.time() - opened)


def other(page, plan: dict, resume: Path, submit: bool, c, url: str, opened: float) -> dict:
    """Ashby and Lever. Same order as Greenhouse: fill, read back, claim, submit, confirm."""
    put = {"ashby": forms.ashby_fill, "workable": forms.workable_fill}.get(plan["ats"], forms.lever_fill)
    if plan["ats"] == "workable":  # its pages take 10-15 s to show the form (2026-12-09): 40 s more than the usual limit
        opened += 40
    page.goto(plan["form"], wait_until="commit" if plan["ats"] == "workable" else "domcontentloaded", timeout=30000)
    for n in ("Accept all", "Accept", "Accept All Cookies"):  # Workable's cookie banner covers the form
        btn = page.get_by_role("button", name=n, exact=True)
        if plan["ats"] == "workable" and btn.count() and btn.first.is_visible():
            btn.first.click()
            break
    page.locator('[data-field-path="_systemfield_name"], input[name=name], input[name="firstname"]').first.wait_for(state="attached", timeout=30000)
    page.wait_for_timeout(1200)
    bad = []
    # the resume first: both sites parse it and write over fields
    for name in sorted(plan["answers"], key=lambda k: k != "resume"):
        if left(opened) < 4:
            return {"result": "skipped", "why": "30 second limit"}
        try:
            if not put(page, name, plan["answers"][name].replace("RESUME", "") if name == "resume" else plan["answers"][name], resume):
                bad.append(name)
            if name == "resume":
                page.wait_for_timeout(3000 if plan["ats"] == "lever" else 1500)
        except Exception as e:
            bad.append(f"{name} ({type(e).__name__})")
    up = page.evaluate("() => [...document.querySelectorAll('input[type=file]')].flatMap(e => [...e.files].map(f => [e.name || e.id, f.name]))")
    if any(nm != resume.name for _, nm in up) or len(up) > 2:
        bad.append(f"uploads: {up}")
    shot = SHOTS / f"{plan['ats']}-{plan['id']}.png"
    page.screenshot(path=str(shot), full_page=True)
    if why := challenge(page):
        return {"result": "skipped", "why": why}
    if bad:
        return {"result": "skipped", "why": "fields: " + ", ".join(bad[:6])}
    if not submit:
        return {"result": "ready", "why": "filled, not submitted", "shot": str(shot)}
    if not c.execute("UPDATE jobs SET apply_status='in_progress', last_attempted_at=? WHERE url=? AND apply_status IS NULL", (b.now(), url)).rowcount:
        return {"result": "skipped", "why": "already attempted"}
    c.commit()
    page.get_by_role("button", name=re.compile(r"^submit application", re.I)).first.click()
    why = None
    while left(opened) > 0:
        page.wait_for_timeout(700)
        body = page.inner_text("body")
        if page.url.rstrip("/").endswith("/thanks") or forms.DONE.search(body):
            page.screenshot(path=str(shot.with_suffix(".after.png")))
            from applypilot.apply.launcher import mark_job
            mark_job(url, "applied")
            return {"result": "submitted", "why": page.url, "open_to_confirmed": round(time.time() - opened, 1)}
        if m := forms.REFUSED.search(body):
            why = m.group()
            break
        if why := challenge(page):
            break
    page.screenshot(path=str(shot.with_suffix(".after.png")))
    c.execute("UPDATE jobs SET apply_status='needs_human', apply_category='needs_human', needs_human_reason=?, needs_human_url=? WHERE url=?",
              ("captcha" if why == "captcha" else "unverified", page.url, url))
    c.commit()
    return {"result": "parked", "why": why or "no confirmation within 30 s"}


def _apply(job: dict, plan: dict, browser, submit: bool) -> dict:
    url = job["url"]
    SHOTS.mkdir(parents=True, exist_ok=True, mode=0o700)
    resume = SHOTS / applicant.resume_filename()
    resume.write_bytes(b.base_resume("software-engineering").read_bytes())
    c = b.conn()
    if submit:
        if b.cfg("settings").get("allow_real_submissions") is not True:
            raise b.BridgeError("allow_real_submissions is false")
        row = c.execute("SELECT status FROM review_queue WHERE url=?", (url,)).fetchone()
        if not row or row["status"] != "approved":
            raise b.BridgeError("not approved by the owner")
        b.require_usable(job)
    page = tab(browser)
    page.set_default_timeout(6000)
    out = {"url": url, "company": job["company"], "title": job["title"]}
    try:
        opened = time.time()
        if plan.get("ats"):
            return out | other(page, plan, resume, submit, c, url, opened)
        page.goto(f"https://job-boards.greenhouse.io/{plan['slug']}/jobs/{plan['id']}", wait_until="domcontentloaded", timeout=15000)
        try:
            page.locator("#first_name").wait_for(timeout=5000)
        except Exception:  # the employer redirects to its own site; this is the form that site embeds
            page.goto(f"https://job-boards.greenhouse.io/embed/job_app?for={plan['slug']}&token={plan['id']}", wait_until="domcontentloaded", timeout=10000)
            page.locator("#first_name").wait_for(timeout=7000)
        bad = clear_unverified(page, plan) + fill(page, plan, resume)
        out["filled_by_playwright"] = len(plan.get("touched", []))
        shot = SHOTS / f"{plan['slug']}-{plan['id']}.png"
        page.screenshot(path=str(shot), full_page=True)
        if why := challenge(page):
            return out | {"result": "skipped", "why": why}
        if bad:
            return out | {"result": "skipped", "why": "fields: " + ", ".join(bad[:6])}
        if not submit:
            return out | {"result": "ready", "why": "filled, not submitted", "shot": str(shot)}
        # Claimed first: whatever happens next, this job is never offered again automatically.
        if not c.execute("UPDATE jobs SET apply_status='in_progress', last_attempted_at=? WHERE url=? AND apply_status IS NULL", (b.now(), url)).rowcount:
            return out | {"result": "skipped", "why": "already attempted"}
        c.commit()
        page.get_by_role("button", name=re.compile("submit application", re.I)).click()
        confirmed = why = None
        while left(opened) > 0:
            page.wait_for_timeout(700)
            if "/confirmation" in page.url or re.search(r"thank you for applying|application (?:has been )?(?:received|submitted)", page.inner_text("body"), re.I):
                confirmed = True
                break
            if why := challenge(page):
                break
        page.screenshot(path=str(shot.with_suffix(".after.png")), full_page=True)
        if confirmed:
            from applypilot.apply.launcher import mark_job
            mark_job(url, "applied")
            return out | {"result": "submitted", "why": page.url, "open_to_confirmed": round(time.time() - opened, 1)}
        c.execute("UPDATE jobs SET apply_status='needs_human', apply_category='needs_human', needs_human_reason=?, needs_human_url=? WHERE url=?",
                  ("captcha" if why == "captcha" else "unverified", page.url, url))
        c.commit()
        return out | {"result": "parked", "why": why or "no confirmation seen"}
    except Exception as e:
        return out | {"result": "error", "why": f"{type(e).__name__}: {str(e)[:120]}"}
    finally:
        close_tab(page)


def same(j: dict) -> tuple:
    return tuple(re.sub(r"[^a-z0-9]+", " ", (j[k] or "").lower()).strip() for k in ("company", "title"))


OFF_FIELD = re.compile(r"field service|\bcanada|sales rep|account (?:exec|manag)|mechanical|manufactur|product engineer|hardware|electrical|contract student|intern\b|co-?op|phd|ph\.d|"
                       r"\bmts\b|research scientist|staff|principal|manager|\bmgr\b|director|\b(?:ii|iii|iv)\b|\bsr\b|senior|fully cleared|\blead\b|\bios\b|android|engineer [3-9]\b|\bl[4-9]\b", re.I)


def eligible_jobs(nofilter: bool = False) -> list[dict]:
    c = b.conn()
    done = set()  # anything ever attempted, confirmed or not: uncertain applications are never sent again
    for r in c.execute("SELECT company, site, title, full_description FROM jobs WHERE apply_status IS NOT NULL"):
        done |= b.matching.identity(dict(r))
    s.tables(c)
    rows = [dict(r) for r in c.execute("""SELECT j.* FROM jobs j JOIN feed_jobs f ON f.job_url=j.url WHERE f.status='eligible' AND j.apply_status IS NULL""")]
    # "nofilter" (the owner, 2026-11-30): level, years and title checks off. US location, working link and duplicates still count.
    rows = [j for j in rows if (nofilter and (not j["location"] or b.eligibility.in_us(j["location"])) and b.apply_url(j) or not nofilter and b.eligibility.entry_level(j)
            and not OFF_FIELD.search(j["title"] or "") and not b.unusable(j) and not b.eligibility.reject(j, b.cfg)) and not b.duplicate_of(j) and not b.matching.identity(j) & done]
    return sorted(rows, key=lambda j: b.matching.age_hours(j) or 1e9)


def approve(job: dict) -> None:
    """The owner told the bridge to submit eligible jobs without a per-job decision (2026-11-30)."""
    c = b.conn()
    if not c.execute("SELECT 1 FROM review_queue WHERE url=?", (job["url"],)).fetchone():
        b.require_usable(job)
        b.require_new(job)
        c.execute("INSERT INTO review_queue VALUES (?,?,?,?,?,?,?,NULL)", (job["url"], b.categorize(job["title"], job["full_description"]), "standard",
                  str(b.base_resume("software-engineering")), json.dumps({"checked": True, "passed": True, "issues": [], "standard_resume": True,
                  "summary": "Owner's batch approval 2026-11-30"}), "pending", b.now()))
        c.commit()
        b.decide(job["url"], "approved")


def main(argv):
    n = next((int(x) for x in argv if x.isdigit()), 5)
    prof = json.loads((Path(b.os.environ["APPLYPILOT_DIR"]) / "profile.json").read_text())
    qa = [f"Q: {r[0]} A: {r[1]}" for r in b.conn().execute("SELECT question_text, answer_text FROM qa_knowledge WHERE answer_source='human' AND question_text NOT LIKE 'Toyota%'")]
    prof["personal"] = {k: v for k, v in prof["personal"].items() if k in ("city", "province_state", "country")}  # the model gets no contact details
    context = b.doc_text(b.base_resume("software-engineering"))[:5000]
    context = re.sub(r"\S+@\S+|\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}", "", context) + "\n" + json.dumps({k: prof[k] for k in ("personal", "skills_boundary", "work_authorization", "availability")}) + "\n" + "\n".join(qa)
    use_llm, ai, results = "nollm" not in argv, {"calls": 0, "chars": 0}, []  # Gemini on by default (2026-12-08); "nollm" turns it off

    memo_file = SHOTS / "flash-answers.json"
    memo = json.loads(memo_file.read_text()) if memo_file.exists() else {}

    shared_file = SHOTS / "shared-answers.json"
    shared = json.loads(shared_file.read_text()) if shared_file.exists() else {}

    def counted(messages, **kw):
        h = b.hashlib.sha256(json.dumps(messages).encode()).hexdigest() if hasattr(b, "hashlib") else json.dumps(messages)
        if h in memo:  # what was checked in a fill run is what a submit run sends
            return memo[h]
        ai["calls"] += 1
        out = memo[h] = b.chat(messages, **kw)
        memo_file.write_text(json.dumps(memo))
        memo_file.chmod(0o600)
        ai["chars"] += sum(len(m["content"]) for m in messages) + len(out)
        return out
    client, seen, ready, taken = s.make_client(), {}, [], set()
    jobs = eligible_jobs("nofilter" in argv)
    if "nofilter" in argv:  # still no senior roles (2026-12-09)
        senior = re.compile(r"\b(?:senior|sr\.?|staff|principal|lead|manager|director|head|vp|architect|ii|iii|iv|[2-5])\b", re.I)
        jobs = [j for j in jobs if not senior.search(j["title"] or "")]
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    browser = connect(pw)
    look = tab(browser)
    look.set_default_timeout(8000)
    sites = next((a[4:].split(",") for a in argv if a.startswith("ats=")), ["greenhouse", "ashby", "lever", "workable"])
    skip = next((a[5:].lower().split(",") for a in argv if a.startswith("skip=")), [])
    skip += [x.lower() for x in (b.cfg("settings").get("workday_skip_companies") or [])]  # the defense skip list applies here too
    only = next((a[5:] for a in argv if a.startswith("only=")), "")
    later = []

    def go(j):
        if argv[0] == "screen":
            return
        if argv[0] == "submit":
            try:
                approve(j)
            except b.BridgeError as e:
                print("not approved", j["company"], e, flush=True)
                return
            j = b.get_job(j["url"])
        if seen[j["url"]].get("inferred"):
            print("  inferred:", seen[j["url"]]["inferred"])
        nonlocal browser
        if not browser.is_connected() or not browser.contexts:  # Chrome went away mid-run: reopen it and carry on (2026-12-09)
            browser = connect(pw)
        r = apply_one(j, seen[j["url"]], browser, argv[0] == "submit")
        print(json.dumps(r), flush=True)
        results.append(r)

    def step(j, infer=None):
        try:
            seen[j["url"]] = screen(j, client, infer=infer, page=look)
        except Exception as e:
            seen[j["url"]] = {"ok": False, "why": type(e).__name__}
        me = b.matching.identity(j)
        if seen[j["url"]]["ok"] and not me & taken:
            taken.update(me)
            ready.append(j)
            go(j)
        return seen[j["url"]]
    for j in jobs:
        a = s.ats(b.apply_url(j) or "")
        if not a or a[0] not in sites or any(x in (j["company"] or "").lower() for x in skip) or only.lower() not in (j["company"] or "").lower() or len(results) >= n:
            continue
        bl = step(j).get("blocked") or []
        if use_llm and 1 <= len(bl) <= 8 and all(k in ("unknown", "no matching option") for k, _ in bl):  # up to 8 (2026-12-09; was 2)
            later.append(j)  # model calls are rate limited: everything that needs none goes first
    for j in later:
        if len(results) < n:
            step(j, answers.make_infer(counted, context, j, shared))
            shared_file.write_text(json.dumps(shared))
            shared_file.chmod(0o600)
    close_tab(look)
    kinds = b.sources.Counter((s.ats(b.apply_url(j) or "") or ("other",))[0] for j in jobs)
    print("eligible", len(jobs), dict(kinds), "answerable", len(ready))
    why = b.sources.Counter(x.strip()[:60] for v in seen.values() if not v["ok"] for x in v["why"].split(";"))
    for w, k in why.most_common(200):
        print("  ", k, w)
    if argv[0] == "screen":
        for j in jobs:
            bl = seen.get(j["url"], {}).get("blocked") or []
            if 1 <= len(bl) <= 2:
                print("NEAR", j["company"], "|", j["title"], "|", " ;; ".join(f"{k}: {l[:230]}" for k, l in bl))
        for j in ready:
            print("READY", j["company"], "|", j["title"], "|", j["location"], "|", str(j["posted_at"])[:10])
        return
    done = sum(r["result"] in ("submitted", "ready") for r in results)
    secs = sum(r["seconds"] for r in results)
    print(f"SUMMARY {done}/{len(results)} ok, {secs}s total, {secs / max(1, len(results)):.0f}s each, {ai['calls']} Flash-Lite calls, ~{ai['chars'] // 4} tokens (estimate), 0 Claude")


if __name__ == "__main__":
    main(sys.argv[1:])
