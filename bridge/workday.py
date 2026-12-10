"""Workday applications in the visible apply Chrome (Playwright over CDP, port 9333).

  workday.py fill URL [create-account] [auto] [submit] [recheck]
  workday.py next [N] [create-account] [auto] [submit] [skip=boeing,caci]   the next N eligible Workday jobs

  create-account  make the employer's Workday account if there is none (ticks its terms box)
  auto            never pause: Gemini answers questions the saved answers miss (from config/applicant.yaml), consent
                  boxes are ticked, name/signature fields get your full name; a job that still has an empty required
                  field is skipped
  submit          click Submit on Review, wait for the confirmation, mark the job applied (needs allow_real_submissions)

Without auto, an unknown required question pauses the run in the window until you fix it. Sign-in never pauses: if it
fails, the job is skipped. The job must be approved in the review queue, not applied to, and not a duplicate.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import answers  # noqa: E402
import applicant  # noqa: E402
import autoapply  # noqa: E402
import bridge as b  # noqa: E402
import sources as s  # noqa: E402

OUT = autoapply.SHOTS
PAUSE_LIMIT = 30 * 60
MONTHS = "January February March April May June July August September October November December".split()


def log(*a):
    print(*a, flush=True)


# ---- job and owner data ------------------------------------------------------

def find_job(url: str) -> dict:
    row = b.conn().execute("SELECT * FROM jobs WHERE url=? OR application_url=?", (url, url)).fetchone()
    if not row:
        raise b.BridgeError("job not found")
    job = dict(row)
    a = s.ats(b.apply_url(job) or "")
    if not a or a[0] != "workday":
        raise b.BridgeError("not a Workday posting")
    q = b.conn().execute("SELECT status, pdf_path FROM review_queue WHERE url=?", (job["url"],)).fetchone()
    if not q or q["status"] != "approved":
        raise b.BridgeError("not approved by the owner")
    if job["apply_status"] not in (None, "manual"):
        raise b.BridgeError(f"already {job['apply_status']}")
    if other := b.duplicate_of(job):
        raise b.BridgeError(f"duplicate of {other}")
    b.require_usable(job)
    job["resume_pdf"] = q["pdf_path"]
    return job


def history() -> dict:
    """Work and education as the approved resume shows them: its employers and its school only."""
    src = Path.home() / ".job-apply/profile.json"  # optional: the Job Apply plugin's profile holds work history and education
    ap = json.loads((Path(b.os.environ["APPLYPILOT_DIR"]) / "profile.json").read_text())
    if not src.exists():
        per = ap.get("personal", {})
        return {"work": [], "edu": [], "links": {"linkedin": per.get("linkedin_url"), "github": per.get("github_url")}}
    p = json.loads(src.read_text())["profile"]
    keep = ap["resume_facts"]
    work = [w for w in p["workHistory"] if w["company"] in keep["preserved_companies"]]
    edu = [e for e in p["education"] if e["school"] == keep["preserved_school"] and e["degree"].startswith("Bachelor")]
    # Workday rejects https://linkedin.com/in/x as "Invalid LinkedIn URL"; it takes the www form (Brambles, 2026-12-02)
    li = re.search(r"linkedin\.com/in/([^/?#\s]+)", p.get("linkedInUrl") or "")
    return {"work": work, "edu": edu, "links": {"linkedin": f"https://www.linkedin.com/in/{li.group(1)}" if li else None, "github": p.get("githubUrl")}}


def password() -> str:
    """SITE_LOGIN_PASSWORD from .env, else the macOS Keychain item job-automation/site-login."""
    if b.os.environ.get("SITE_LOGIN_PASSWORD"):
        return b.os.environ["SITE_LOGIN_PASSWORD"]
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", "job-automation", "-a", "site-login", "-w"], capture_output=True, text=True, timeout=20)
    except FileNotFoundError:  # not a Mac
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


# ---- page helpers --------------------------------------------------------------

def aid(page, a: str):
    return page.locator(f'[data-automation-id="{a}"]')


def shown(loc) -> bool:
    try:
        return loc.count() > 0 and loc.first.is_visible()
    except Exception:
        return False


WAIT_SCALE = float(b.os.environ.get("WORKDAY_WAIT_SCALE", "0.6"))  # fixed waits after the spinner is gone; 1.0 = the old timing


def settle(page, ms: int = 600):
    for _ in range(40):
        if not page.locator('[data-automation-id="loadingSpinner"], [data-automation-id="wd-LoadingPanel"]').count():
            break
        page.wait_for_timeout(250)
    page.wait_for_timeout(int(ms * WAIT_SCALE))


def step(page) -> str:
    """The wizard step on screen: 'sign in', the active progress-bar label, or 'job page'."""
    if shown(aid(page, "signInContent")) or shown(aid(page, "createAccountSubmitButton")) or shown(aid(page, "signInSubmitButton")):
        return "sign in"
    el = aid(page, "progressBarActiveStep")
    if shown(el):
        for _ in range(12):  # the step name renders a moment after "current step N of M" (Northeastern, 2026-12-08)
            raw = re.sub(r"\s+", " ", el.first.inner_text()).strip()
            t = re.sub(r"^(?:current step )?\d+ of \d+\s*", "", raw, flags=re.I)
            if t:
                break
            page.wait_for_timeout(500)
        t = t or raw
        # some tenants make sign-in a wizard step ("Create Account/Sign In", Thinkbrg) and its label shows before the form
        return "sign in" if re.search(r"sign.?in|create account", t, re.I) else t
    return "job page"


def wait_human(page, why: str, done) -> bool:
    """Leave the window to the owner until done(page) holds. Prints one PAUSE line and the page it is on."""
    log(f"PAUSE: {why}. Waiting in the open Chrome window (up to {PAUSE_LIMIT // 60} min).")
    b.os.environ.get("APPLY_BACKGROUND") == "1" or page.bring_to_front()
    end = time.time() + PAUSE_LIMIT
    while time.time() < end:
        page.wait_for_timeout(2000)
        try:
            if done(page):
                log("RESUMED")
                settle(page, 1000)
                return True
        except Exception:
            pass
    return False


def errors(page) -> list[str]:
    out = []
    for sel in ('[data-automation-id="errorMessage"]', '[data-automation-id="errorHeading"]', '[data-automation-id="inputAlert"]', '[role=alert]'):
        for e in page.locator(sel).all():
            try:
                # role=alert also carries "<file> successfully uploaded" (2026-12-02): not an error
                if e.is_visible() and (t := re.sub(r"\s+", " ", e.inner_text()).strip()) and not re.search(r"successfully uploaded|page is loaded", t, re.I):
                    out.append(t[:160])
            except Exception:
                pass
    return list(dict.fromkeys(out))


# ---- opening the form and signing in ----------------------------------------------

def open_form(page, url: str):
    page.goto(url, wait_until="domcontentloaded", timeout=30000)
    settle(page, 2500)
    for a in ("adventureButton", "applyManually"):
        if shown(aid(page, a)):
            aid(page, a).first.click()
            settle(page, 2500)
    cont = page.get_by_role("button", name=re.compile(r"continue application", re.I))
    if shown(cont):
        cont.first.click()
        settle(page, 2500)


def click_through(page, a: str):
    """Workday lays a transparent click_filter over some buttons; a click on the button itself is swallowed."""
    btn = aid(page, a).first
    bb = btn.bounding_box()
    # the filter is not always the button's sibling (Thinkbrg, 2026-12-02): take whichever one covers the button
    for cf in page.locator('[data-automation-id="click_filter"]').all():
        fb = cf.bounding_box()
        if bb and fb and abs(fb["x"] - bb["x"]) < 4 and abs(fb["y"] - bb["y"]) < 4:
            # a real mouse click: GM ignores a forced element click on the filter (2026-12-08)
            cf.scroll_into_view_if_needed()
            fb = cf.bounding_box() or fb
            page.mouse.click(fb["x"] + fb["width"] / 2, fb["y"] + fb["height"] / 2)
            return
    btn.click(force=True)


def sign_in(page, email: str, create: bool) -> str | None:
    """Returns None when signed in, otherwise the reason the owner must act."""
    pw = password()
    if not pw:
        return "no site-login password (SITE_LOGIN_PASSWORD or Keychain)"
    for _ in range(10):  # social sign-in buttons first, the email form behind a button (WGU, 2026-12-08)
        if shown(aid(page, "SignInWithEmailButton")):
            aid(page, "SignInWithEmailButton").first.click()
            settle(page, 1500)
            break
        if shown(aid(page, "signInSubmitButton")) or shown(aid(page, "createAccountSubmitButton")):
            break
        page.wait_for_timeout(500)
    if create:  # the Create Account link appears a moment after the email form (NVIDIA, 2026-12-08): wait for it
        for _ in range(16):
            if shown(aid(page, "createAccountLink")) or shown(aid(page, "createAccountSubmitButton")):
                break
            page.wait_for_timeout(250)
    if create and not shown(aid(page, "createAccountSubmitButton")) and shown(aid(page, "createAccountLink")):
        aid(page, "createAccountLink").first.click()  # the email button can open sign-in, with account creation behind a link
        settle(page, 1200)
    for _ in range(20):  # the sign-in step's label can show before its form (Thinkbrg)
        if shown(aid(page, "createAccountSubmitButton")) or shown(aid(page, "signInSubmitButton")) or shown(aid(page, "signInLink")):
            break
        page.wait_for_timeout(500)
    if create and shown(aid(page, "createAccountSubmitButton")):
        aid(page, "email").first.fill(email)
        aid(page, "password").first.fill(pw)
        aid(page, "verifyPassword").first.fill(pw)
        if aid(page, "createAccountCheckbox").count():  # Brambles has a terms box; Thinkbrg has none
            box = aid(page, "createAccountCheckbox").first
            if not box.is_checked():
                box.check(force=True)
            if not box.is_checked():
                return "terms checkbox did not tick"
        click_through(page, "createAccountSubmitButton")
    else:
        if shown(aid(page, "signInLink")) and not shown(aid(page, "signInSubmitButton")):
            aid(page, "signInLink").first.click()
            settle(page, 1200)
        if not shown(aid(page, "signInSubmitButton")):
            return "no sign-in form"
        aid(page, "email").first.fill(email)
        aid(page, "password").first.fill(pw)
        click_through(page, "signInSubmitButton")
    for _ in range(30):
        page.wait_for_timeout(700)
        if step(page) != "sign in":
            return None
        if errs := errors(page):
            return "; ".join(errs)[:200].replace(pw, "[redacted]")
    body = page.inner_text("body")
    if re.search(r"verify your (?:email|account)|verification (?:code|email)|check your email", body, re.I):
        return "email verification"
    return "still on the sign-in page"


# ---- reading fields --------------------------------------------------------------------

SCAN = r"""(scope) => {
  const root = scope ? document.querySelector(`[data-wd-scope="${scope}"]`) : document;
  const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const txt = e => (e ? e.innerText : '').replace(/\s+/g, ' ').trim();
  const out = [];
  let n = 0;
  for (const w of root.querySelectorAll('[data-automation-id^="formField-"]')) {
    if (!vis(w) || w.parentElement.closest('[data-automation-id^="formField-"]')) continue;
    const id = w.getAttribute('data-wd-i') || ('f' + (Date.now() % 1e7) + '_' + (n++));  // stable across scans
    w.setAttribute('data-wd-i', id);
    const lab = w.querySelector('label, legend') || (w.getAttribute('aria-labelledby') && document.getElementById(w.getAttribute('aria-labelledby')));
    let label = txt(lab);
    if (!label) { const fs = w.closest('fieldset'); label = txt(fs && fs.querySelector('legend')); }
    const required = /\*\s*$/.test(label) || !!w.querySelector('[aria-required=true], [required]');
    label = label.replace(/\s*\*\s*$/, '');
    let widget = 'text', value = '', options = [];
    const radios = [...w.querySelectorAll('input[type=radio]')], checks = [...w.querySelectorAll('input[type=checkbox]')];
    const listbtn = w.querySelector('button[aria-haspopup=listbox]');
    if (w.querySelector('[data-automation-id=multiselectInputContainer], [data-automation-id=searchBox]')) {
      widget = 'multi'; value = [...w.querySelectorAll('[data-automation-id=selectedItem]')].map(txt).join(' | ');
    } else if (listbtn) { widget = 'list'; value = txt(listbtn); if (/^select one$/i.test(value)) value = ''; }
    else if (radios.length) {
      widget = 'radio';
      options = radios.map(r => txt(document.querySelector(`label[for="${r.id}"]`)) || r.value);
      const c = radios.find(r => r.checked); value = c ? (txt(document.querySelector(`label[for="${c.id}"]`)) || c.value) : '';
    } else if (w.querySelector('[data-automation-id=dateSectionMonth-input], [data-automation-id=dateSectionYear-input]')) {
      widget = 'date'; value = [...w.querySelectorAll('[data-automation-id^=dateSection][data-automation-id$=-input]')].map(i => i.value).join('/');
      if (!value.replace(/\D/g, '')) value = '';
    } else if (checks.length === 1 && !w.querySelector('input:not([type=checkbox]), textarea')) {
      widget = 'check'; value = checks[0].checked ? 'checked' : '';
      if (!label) label = txt(document.querySelector(`label[for="${checks[0].id}"]`)) || txt(w);
    } else if (checks.length > 1) {
      widget = 'checks'; options = checks.map(c => txt(document.querySelector(`label[for="${c.id}"]`)));
      value = checks.filter(c => c.checked).map(c => txt(document.querySelector(`label[for="${c.id}"]`))).join(' | ');
    } else if (w.querySelector('input[type=file]')) { widget = 'file'; }
    else { const i = w.querySelector('textarea, input:not([type=hidden])'); value = i ? i.value : ''; if (i && i.disabled) widget = 'readonly'; }
    out.push({id, aid: w.getAttribute('data-automation-id'), label, required, widget, value: value.trim(), options});
  }
  return out;
}"""


def scan(page, scope: str | None = None) -> list[dict]:
    return page.evaluate(SCAN, scope)


def box(page, f: dict):
    return page.locator(f'[data-wd-i="{f["id"]}"]').first


def norm(t: str) -> str:
    return re.sub(r"[^a-z0-9+]+", " ", (t or "").lower()).strip()


def pick(options: list[str], want: str) -> str | None:
    """Exact, then case/punctuation-insensitive, then a single option that starts with the wanted text."""
    if want in options:
        return want
    m = [o for o in options if norm(o) == norm(want)]
    if len(m) == 1:
        return m[0]
    m = [o for o in options if norm(o).startswith(norm(want))]
    return m[0] if len(m) == 1 else None


def list_options(page, f: dict) -> list[str]:
    btn = box(page, f).locator("button[aria-haspopup=listbox]").first
    btn.click()
    page.locator('[role=listbox] [role=option], [data-automation-id="promptOption"]').first.wait_for(timeout=5000)
    opts = [re.sub(r"\s+", " ", t).strip() for t in page.locator('[role=listbox] [role=option]').all_inner_texts()]
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)
    return [o for o in opts if o and not re.fullmatch(r"select one", o, re.I)]


# ---- writing fields ----------------------------------------------------------------------

def set_text(page, f: dict, value: str) -> bool:
    el = box(page, f).locator("textarea, input:not([type=hidden]):not([type=checkbox]):not([type=radio])").first
    el.click()
    el.fill(value)
    el.press("Tab")
    page.wait_for_timeout(150)
    return el.input_value().strip() == value.strip()


def set_list(page, f: dict, value: str) -> bool:
    btn = box(page, f).locator("button[aria-haspopup=listbox]").first
    btn.click()
    opts = page.locator('[role=listbox] [role=option]')
    opts.first.wait_for(timeout=5000)
    texts = [re.sub(r"\s+", " ", t).strip() for t in opts.all_inner_texts()]
    want = pick(texts, value)
    if not want:
        page.keyboard.press("Escape")
        return False
    opts.nth(texts.index(want)).click()
    for _ in range(10):  # the button text updates late; one early read flagged a correct "Mobile" (2026-12-02)
        page.wait_for_timeout(300)
        if norm(want) in norm(btn.inner_text()):
            return True
    try:
        from vendor import wa_widgets  # optional, local only (not published): workday-autofill's dropdown handler as the second try
    except ImportError:
        return False
    return wa_widgets.select_button_dropdown(page, f["aid"], want)[0] and norm(want) in norm(btn.inner_text())


def set_multi(page, f: dict, value: str) -> bool:
    """Typeahead: type, Enter, choose the matching leaf. 'A > B' walks a hierarchy."""
    w = box(page, f)
    levels = [x.strip() for x in value.split(">")]
    inp = w.locator('[data-automation-id="searchBox"], input').first
    inp.evaluate("e => { e.scrollIntoView({block: 'center'}); e.focus(); }")  # a click can land on a menu left open
    if len(levels) == 1:
        inp.fill(levels[0])
        inp.press("Enter")
    page.wait_for_timeout(1200)
    for lv in levels:
        opts = page.locator('[data-automation-id="promptOption"], [data-automation-id="promptLeafNode"], [data-automation-id="menuItem"]')
        texts = [re.sub(r"\s+", " ", t).strip() for t in opts.all_inner_texts()]
        want = pick(texts, lv)
        if not want:
            page.keyboard.press("Escape")
            return False
        opts.nth(texts.index(want)).click()
        page.wait_for_timeout(900)
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    got = " | ".join(w.locator('[data-automation-id="selectedItem"]').all_inner_texts())
    return norm(levels[-1])[:12] in norm(got)


def source_ai(page, f: dict) -> bool:
    """'How did you hear about us?' with employer-specific menus (HPE, Motorola, 2026-12-08): walk the menu level by level,
    Gemini picking the option closest to 'an online job board such as LinkedIn or Indeed' at each level."""
    if f["widget"] not in ("multi", "list") or b.os.environ.get("GEMINI_API_KEY", "unused") == "unused":
        log(f"  ! source menu: widget {f['widget']}")
        return False
    if f["widget"] == "list":
        return put_ai(page, f, ["Online job board (LinkedIn, Indeed, Handshake or a company careers site)"])
    w = box(page, f)
    try:
        inp = w.locator('[data-automation-id="searchBox"], input').first
        inp.evaluate("e => { e.scrollIntoView({block: 'center'}); e.focus(); }")
        inp.fill("")
        inp.press("Enter")
        page.wait_for_timeout(1200)
        for _ in range(3):
            opts = page.locator('[data-automation-id="promptOption"], [data-automation-id="promptLeafNode"], [data-automation-id="menuItem"]')
            texts = [re.sub(r"\s+", " ", t).strip() for t in opts.all_inner_texts()]
            if not texts:
                log("  ! source menu: no options listed")
                break
            choice = next((t for t in texts if re.search(r"^(?:linkedin|indeed)\b", t, re.I)), None) \
                or ai_option(f["label"], ["Online job board (LinkedIn, Indeed, Handshake or a company careers site)"], texts) \
                or next((t for t in texts if re.search(r"linkedin|indeed|job board|internet|online|website|career site", t, re.I)), None)
            if not choice:
                log(f"  ! source menu: nothing close in {texts[:12]}")
                break
            opts.nth(texts.index(choice)).click()
            page.wait_for_timeout(900)
            if w.locator('[data-automation-id="selectedItem"]').count():
                break
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
        ok = bool(w.locator('[data-automation-id="selectedItem"]').count())
        if ok:
            log(f"  AUTO source -> {' | '.join(w.locator('[data-automation-id=selectedItem]').all_inner_texts())!r}")
        return ok
    except Exception as e:
        log(f"  ! source menu: {type(e).__name__}")
        page.keyboard.press("Escape")
        return False


def set_radio(page, f: dict, value: str) -> bool:
    w = box(page, f)
    want = pick(f["options"], value)
    if not want:
        return False
    for r in w.locator("input[type=radio]").all():
        lab = page.locator(f'label[for="{r.get_attribute("id")}"]').first
        if re.sub(r"\s+", " ", lab.inner_text()).strip() == want:
            # Workday ignores some clicks on these radios (label or input, varies by load): try each way, then read it back (2026-12-02)
            for how in (lambda: r.check(force=True, timeout=2000), lambda: r.evaluate("e => e.click()"), lambda: lab.click(force=True)):
                try:
                    how()
                except Exception:
                    pass
                page.wait_for_timeout(400)
                if r.is_checked():
                    return True
            return False
    return False


def set_checks(page, f: dict, value: str) -> bool:
    """One box of a checkbox group (e.g. disability status). Workday ignores some clicks: try the input, its label, a forced click."""
    want = pick(f["options"], value)
    if not want:
        return False
    lab = box(page, f).locator("label").filter(has_text=re.compile(rf"^\s*{re.escape(want)}\s*$")).first
    c = page.locator(f'[id="{lab.get_attribute("for")}"]').first
    for how in (lambda: c.evaluate("e => e.click()"), lambda: lab.click(force=True), lambda: c.click(force=True)):
        if c.is_checked():
            break
        try:
            how()
        except Exception:
            pass
        page.wait_for_timeout(400)
    return c.is_checked()


def set_check(page, f: dict, on: bool = True) -> bool:
    c = box(page, f).locator("input[type=checkbox]").first
    lab = box(page, f).locator("label").first
    # some boxes ignore a forced click (eBay terms, 2026-12-08): try a DOM click, the label, then a real mouse click
    def mouse():
        c.scroll_into_view_if_needed()
        bb = c.bounding_box() or {}
        page.mouse.click(bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2)
    for how in (lambda: c.click(force=True), lambda: c.evaluate("e => e.click()"), lambda: lab.click(), mouse):
        if c.is_checked() == on:
            break
        try:
            how()
        except Exception:
            pass
        page.wait_for_timeout(300)
    return c.is_checked() == on


def set_date(page, f: dict, month: int | None, year: int, day: int | None = None) -> bool:
    """Spinbuttons under display overlays: a click times out. Focus the first one and type the whole date; each segment
    advances by itself, so typing segment by segment collides (Brambles self-identify, 2026-12-02; focus idea from workday-autofill)."""
    w = box(page, f)
    first = w.locator('[data-automation-id^="dateSection"][data-automation-id$="-input"]').first
    first.evaluate("e => { e.scrollIntoView({block: 'center'}); e.focus(); }")
    seq = (f"{month:02d}" if month and w.locator('[data-automation-id="dateSectionMonth-input"]').count() else "") + \
          (f"{day:02d}" if day and w.locator('[data-automation-id="dateSectionDay-input"]').count() else "") + str(year)
    page.keyboard.type(seq, delay=90)
    page.keyboard.press("Tab")
    page.wait_for_timeout(300)
    vals = w.locator('[data-automation-id^="dateSection"][data-automation-id$="-input"]').evaluate_all("els => els.map(e => e.value)")
    return str(year) in vals


def put(page, f: dict, value) -> bool:
    try:
        close_popups(page)  # an open dropdown blocks every later click (Thinkbrg GPA, 2026-12-02)
        if f["widget"] == "text":
            return set_text(page, f, value)
        if f["widget"] == "list":
            return set_list(page, f, value)
        if f["widget"] == "multi":
            return set_multi(page, f, value)
        if f["widget"] == "radio":
            return set_radio(page, f, value)
        if f["widget"] == "check":
            return set_check(page, f, value in (True, "Yes", "checked"))
        if f["widget"] == "checks":
            return set_checks(page, f, value)
        if f["widget"] == "date":
            return set_date(page, f, *value)
    except Exception as e:
        log(f"  ! {f['label'][:60]}: {type(e).__name__} {str(e)[:100]}")
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
    return False


def close_popups(page):
    """Close an open listbox or prompt so the next click lands."""
    try:
        if page.locator('[role=listbox]:visible, [data-automation-id="activeListContainer"]:visible').count():
            page.keyboard.press("Escape")
            page.wait_for_timeout(200)
    except Exception:
        pass


# ---- Gemini as the last try for dropdowns ------------------------------------------------------
# A saved answer that matches no option by text (e.g. "Bachelor's Degree" vs "BS - Bachelor of Science") goes to Gemini
# with every option the dropdown lists. Gemini only names WHICH listed option means the saved answer; a reply that is
# not exactly one of the options, or "NONE", leaves the field flagged for the owner. Fields with no saved answer never get here.
AI_PICKS: dict = {}


def all_options(page, f: dict) -> list[str]:
    if f["widget"] == "list":
        return list_options(page, f)
    if f["widget"] in ("radio", "checks"):
        return list(f["options"])
    if f["widget"] == "multi":  # an empty search lists the top level
        inp = box(page, f).locator('[data-automation-id="searchBox"], input').first
        inp.evaluate("e => { e.scrollIntoView({block: 'center'}); e.focus(); }")
        inp.fill("")
        inp.press("Enter")
        page.wait_for_timeout(1200)
        texts = page.locator('[data-automation-id="promptOption"], [data-automation-id="promptLeafNode"], [data-automation-id="menuItem"]').all_inner_texts()
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
        return [t for t in (re.sub(r"\s+", " ", x).strip() for x in texts) if t]
    return []


def ai_option(label: str, wanted: list[str], options: list[str]) -> str | None:
    if not options or len(options) > 400 or not b.os.environ.get("GEMINI_API_KEY") or b.os.environ["GEMINI_API_KEY"] == "unused":
        return None
    key = (label, tuple(wanted), tuple(options))
    if key in AI_PICKS:
        return AI_PICKS[key]
    msg = ("A job application dropdown. Pick the ONE option that means the same as the applicant's saved answer.\n"
           f"Field: {label}\nSaved answer (any of these wordings): {' | '.join(wanted)}\nOptions:\n" + "\n".join(options) +
           "\n\nReply with the option text exactly as listed, nothing else. If no option clearly means the saved answer, reply NONE.")
    try:
        out = b.chat([{"role": "user", "content": msg}], max_tokens=80).strip().strip('"').strip()
    except Exception as e:
        log(f"  ! AI pick failed: {type(e).__name__}")
        return None
    choice = next((o for o in options if o == out), None) or next((o for o in options if norm(o) == norm(out)), None)
    AI_PICKS[key] = choice
    log(f"  AI pick {label[:50]!r}: {wanted[0]!r} -> {choice!r}")
    return choice


def put_ai(page, f: dict, wanted: list) -> bool:
    if f["widget"] not in ("list", "multi", "radio"):
        return False
    try:
        options = all_options(page, f)
    except Exception:
        return False
    choice = ai_option(f["label"], [str(w) for w in wanted if isinstance(w, str)], options)
    return bool(choice) and put(page, f, choice)


# ---- auto mode: no pauses ------------------------------------------------------------------------
# "auto" (the owner, 2026-12-08): every required question the saved answers miss goes to Gemini with the owner's saved
# context (config/applicant.yaml: answers, resume_employers, ai_context). Gemini returns option text, which must match a
# listed option exactly. Name/signature fields get the profile's full name, never a model answer. Consent and
# e-signature boxes are ticked. Contact details are never sent to the model.
SIGN = re.compile(r"typ\w* (?:in )?(?:my|your) (?:full |legal )?name|signature|sign (?:your|my) name|^(?:full |legal )?name$", re.I)
CONSENT_BOX = re.compile(r"consent|electronic signature|i have read|i agree|you agree to|agree to (?:the|our) terms|accept (?:the |our )?terms|terms (?:and|&) conditions|i acknowledge|i certify|confirm the (?:statement|terms|information)|^\s*(?:i )?agree\W*$", re.I)


def auto_fill(page, full_name: str) -> list[str]:
    me = applicant.load()
    context = {"facts": me.get("answers", {}), "employers_on_resume": me.get("resume_employers", []), "rules": me.get("ai_context", [])}
    qs = []
    for f in scan(page):
        if f["value"] and f["widget"] != "check" or f["widget"] in ("file", "readonly", "date"):
            continue
        if f["widget"] == "check":
            if f["required"] and CONSENT_BOX.search(f["label"]) and put(page, f, True):
                log(f"  AUTO ticked: {f['label'][:80]}")
            continue
        if f["widget"] == "text" and SIGN.search(f["label"]):
            put(page, f, full_name) and log(f"  AUTO name: {f['label'][:60]}")
            continue
        if not f["required"]:
            continue
        try:
            opts = all_options(page, f) if f["widget"] in ("list", "multi", "radio", "checks") else []
        except Exception:
            opts = []
        qs.append((f, opts))
    if qs and b.os.environ.get("GEMINI_API_KEY", "unused") != "unused":
        prompt = ("You answer job application questions for one applicant, using ONLY the context below. For each question return the "
                  "option text exactly as listed (or short text when there are no options). Read polarity carefully: Yes only when the statement "
                  "is true for the applicant. For a question marked (tick all that apply), answer with a JSON list of every option that is true "
                  "for the applicant (at least one). Return a JSON list of {\"i\": index, \"answer\": \"...\"}.\n\nCONTEXT:\n" + json.dumps(context, indent=1) +
                  "\n\nQUESTIONS:\n" + "\n".join(f"{i}. {f['label']}{' (tick all that apply)' if f['widget'] == 'checks' else ''}\n   options: {o or 'free text'}"
                                                   for i, (f, o) in enumerate(qs)))
        try:
            out = json.loads(re.search(r"\[.*\]", b.chat([{"role": "user", "content": prompt}], max_tokens=2000), re.S).group(0))
        except Exception as e:
            log(f"  ! AUTO answers failed: {type(e).__name__}")
            out = []
        for a in out:
            try:
                f, opts = qs[int(a["i"])]
            except (KeyError, ValueError, IndexError, TypeError):
                continue
            if f["widget"] == "checks":  # checkbox list: tick every listed option Gemini picked (BCBST, 2026-12-08)
                picks = a.get("answer") if isinstance(a.get("answer"), list) else [a.get("answer")]
                for v in picks:
                    v = next((o for o in opts if norm(o) == norm(str(v or ""))), None)
                    if v and put(page, f, v):
                        log(f"  AUTO ticked {f['label'][:60]!r}: {v!r}")
                continue
            v = str(a.get("answer", "")).strip()
            if opts:
                v = next((o for o in opts if o == v), None) or next((o for o in opts if norm(o) == norm(v)), None)
                if not v:
                    continue  # not a listed option: left empty
            if v and put(page, f, v):
                log(f"  AUTO {f['label'][:80]!r} -> {v!r}")
    return [f"required and empty: {f['label']}" for f in scan(page) if f["required"] and not f["value"] and f["widget"] not in ("file", "readonly")]


def submit(page, job: dict) -> dict:
    """Click Submit on Review, wait for Workday's confirmation, mark the job applied. Needs allow_real_submissions."""
    if b.cfg("settings").get("allow_real_submissions") is not True:
        return {"result": "at Review, not submitted (allow_real_submissions is false)"}
    page.get_by_role("button", name="Submit", exact=True).first.click()
    for _ in range(40):
        page.wait_for_timeout(500)
        body = page.inner_text("body")
        if "/jobTasks/completed" in page.url or "/userHome" in page.url or re.search(r"application submitted|thank you for (?:applying|your application)|application received", body, re.I) \
                or (not page.locator('[data-automation-id="progressBar"]').count() and re.search(r"search for jobs|candidate home", body, re.I)):
            from applypilot.apply.launcher import mark_job
            mark_job(job["url"], "applied")
            log("SUBMITTED")
            return {"result": "submitted", "confirmation": page.url}
        if errs := errors(page):
            return {"result": "submit refused: " + "; ".join(errs)[:200]}
    return {"result": "submitted, no confirmation seen (check the employer's candidate home)"}


# ---- steps ----------------------------------------------------------------------------------

def my_information(page, fx: dict, company: str = "") -> list[str]:
    phone = re.sub(r"\D", "", fx["phone"])[-10:]
    rules = [  # (label pattern, value); first match wins
        (r"how did you hear|^source", "SOURCE"),
        (r"previously (?:worked|been employed)|former (?:employee|worker)|worked for .* before|current or former", "No"),
        (r"^country(?: / territory)?$|^country$", "United States of America"),
        (r"^(?:legal )?first name|given name", fx["first_name"]), (r"^(?:legal )?last name|family name", fx["last_name"]),
        (r"address line 1|^street", fx["address"]), (r"^city", fx["city"].split(",")[0]), (r"^state|province", fx["state"]),
        (r"postal code|zip", fx["zip"]), (r"^email", fx["email"]),
        (r"phone device type", "Mobile"), (r"country phone code", "United States of America (+1)"), (r"^phone number", phone),
    ]
    bad = []
    for f in scan(page):
        if f["widget"] in ("readonly", "file") or f["value"] and f["widget"] != "check":
            continue
        val = next((v for p, v in rules if re.search(p, f["label"], re.I)), None)
        if f["aid"] == "formField-candidateIsPreviousWorker":  # Workday's own "worked here before?" field, whatever its label (Thinkbrg asks for a work email)
            val = "No" if not any(e in (company or "").lower() for e in applicant.employers()) else None
        if val is None:
            if f["required"]:
                bad.append(f"no saved answer: {f['label']}")
            continue
        if val == "SOURCE":
            ok = any(put(page, f, v) for v in ("Job Board > Indeed", "Indeed", "Job Board", "Online Job Board", "Internet")) \
                or source_ai(page, f)
        else:
            ok = put(page, f, val) or put_ai(page, f, [val])
        if not ok and f["required"]:
            bad.append(f"not filled: {f['label']} = {val}")
    return bad


def section(page, name: str):
    """One My Experience section: a role=group labelled by its heading id, e.g. 'Work-Experience-section'. Employers choose which sections exist."""
    return page.locator(f'[role=group][aria-labelledby="{name.replace(" ", "-")}-section"]')


def add_entry(page, name: str) -> bool:
    btn = section(page, name).first.locator('[data-automation-id="add-button"]').last
    if not btn.count():
        return False
    btn.click()
    page.wait_for_timeout(1500)
    return True


def experience_groups(page, kind: str) -> list[str]:
    """Each Work Experience / Education entry is a role=group labelled 'Work Experience 1', ...; tag them for scoped scans."""
    return page.evaluate(r"""(kind) => {
      const out = [];
      for (const g of document.querySelectorAll('[role=group]')) {
        const id = g.getAttribute('aria-labelledby'); const h = id && document.getElementById(id);
        const t = (h ? h.innerText : '').trim();
        if (new RegExp('^' + kind + '\\s*\\d+$', 'i').test(t)) { g.setAttribute('data-wd-scope', t.replace(/\s+/g, '-')); out.push(t.replace(/\s+/g, '-')); }
      }
      return out;
    }""", kind)


def fill_entry(page, scope: str, values: list[tuple]) -> list[str]:
    bad = []
    fields = scan(page, scope)
    for pat, val in values:
        f = next((x for x in fields if re.search(pat, x["label"], re.I)), None)
        if not f:
            continue
        alts = val if isinstance(val, list) else [val]
        if f["value"] and f["widget"] not in ("date", "check"):
            if not any(norm(str(v)) in norm(f["value"]) or norm(f["value"]) in norm(str(v)) for v in alts):
                bad.append(f"{scope}: {f['label']} holds {f['value'][:40]!r}, expected {alts[0]}")
            continue
        # read back after a miss: Enter can select the one match before the option check runs (Thinkbrg field of study)
        if not any(put(page, f, v) for v in alts) and not any(norm(str(v)) == norm(x["value"]) for v in alts for x in scan(page, scope) if x["label"] == f["label"]) \
                and not put_ai(page, f, alts):
            bad.append(f"{scope}: not filled {f['label']} = {val}")
    # read every value back once the entry is done: a later click can clear an earlier field (Thinkbrg GPA, 2026-12-02)
    now = {x["label"]: x["value"] for x in scan(page, scope)}
    for pat, val in values:
        label = next((k for k in now if re.search(pat, k, re.I)), None)
        alts = val if isinstance(val, list) else [val]
        if label is None or isinstance(val, (tuple, bool)):
            continue  # dates and tick boxes are checked by their own setters
        alts = alts + [c for (lab, want, _), c in AI_PICKS.items() if c and lab == label and set(want) == {str(v) for v in alts if isinstance(v, str)}]
        if not any(norm(str(v)) and (norm(str(v)) in norm(now[label]) or norm(now[label]) and norm(now[label]) in norm(str(v))) for v in alts):
            bad.append(f"{scope}: {label} reads {now[label][:40]!r} after filling, expected {alts[0]}")
    return list(dict.fromkeys(bad))


def ym(s_: str) -> tuple:
    y, _, m = s_.partition("-")
    return (int(m) if m else None, int(y))


def my_experience(page, hist: dict, resume: Path) -> list[str]:
    bad = []
    for kind, items, rows in (
        ("Work Experience", hist["work"], lambda w: [(r"job title", w["title"]), (r"^company", w["company"]), (r"^location", w["location"]),
                                                     (r"currently work here", w["current"]), (r"^from", ym(w["startDate"])), (r"^to$", ym(w["endDate"])),
                                                     (r"role description", w["description"])]),
        ("Education", hist["edu"], lambda e: [(r"school|university", e["school"]), (r"^degree", ["Bachelor's Degree", "Bachelor of Science", "B.S.", "BS", "Bachelors", e["degree"]]),  # Thinkbrg offers only B.A/B.S/M.S/MBA/Doctorate
                                             (r"field of study", [e["field"], "Computer and Information Science"] if e["field"] == "Computer Science" else e["field"]),  # Workday's standard list (CIP) has no plain "Computer Science"
                                             (r"overall result|gpa", e["gpa"].split("/")[0] if e.get("gpa") else None),
                                             (r"^from", ym(str(e["startDate"]))), (r"^to|actual or expected", ym(e["endDate"]))]),
    ):
        if not section(page, kind).count():
            log(f"  {kind}: not on this employer's form")
            continue
        groups = experience_groups(page, kind)
        if len(groups) > len(items):
            bad.append(f"{kind}: {len(groups)} entries already on the page, {len(items)} on the resume")
        while len(groups) < len(items):
            add_entry(page, kind)
            new = experience_groups(page, kind)
            if len(new) == len(groups):
                bad.append(f"{kind}: Add did not create an entry")
                break
            groups = new
        for g, item in zip(groups, items):
            bad += fill_entry(page, g, [(p, v) for p, v in rows(item) if v not in (None, False)])
            ENTERED.extend(x for x in (item.get("title"), item.get("company"), item.get("school")) if x)
    # resume
    up = page.locator("input[type=file]").first
    if up.count():
        if not page.get_by_text(resume.name).count():
            up.set_input_files(str(resume))
            try:
                page.locator('[data-automation-id="file-upload-successful"], [data-automation-id="file-upload-item"]').first.wait_for(timeout=20000)
            except Exception:
                bad.append("resume upload not confirmed")
            settle(page, 1500)
        names = page.locator('[data-automation-id="file-upload-item"], [data-automation-id="file-upload-successful"]').all_inner_texts()
        if not any(resume.name in n for n in names) and not page.get_by_text(resume.name).count():
            bad.append(f"uploaded file not shown: {names}")
    # websites: LinkedIn field if present, otherwise one website row per link
    for f in scan(page):
        if re.search(r"linkedin", f["label"], re.I) and not f["value"]:
            if not put(page, f, hist["links"]["linkedin"]):
                bad.append("LinkedIn not filled")
    for f in scan(page):
        if f["required"] and not f["value"] and f["widget"] not in ("file", "readonly", "check"):
            bad.append(f"required and empty: {f['label']}")
    return bad


def screening(page, prof: dict, company: str, today: str) -> list[str]:
    """Application Questions, Voluntary Disclosures, Self Identify: answers.plan decides; unknown required questions are flagged."""
    fx = answers.facts(prof)
    fields = [f for f in scan(page) if f["widget"] not in ("readonly", "file")]
    qs, byname, bad = [], {}, []
    for f in fields:
        if f["value"] and f["widget"] != "check":
            continue
        # the self-identification form's own name and date lines identify the form; they are not questions
        if re.fullmatch(r"(?:your )?name", f["label"], re.I) and f["widget"] == "text":
            put(page, f, fx["full_name"]) or bad.append(f"not filled: {f['label']}")
            continue
        if re.fullmatch(r"(?:today'?s )?date", f["label"], re.I) and f["widget"] == "date":
            d = date.fromisoformat(today)
            put(page, f, (d.month, d.year, d.day)) or bad.append(f"not filled: {f['label']}")
            continue
        if f["aid"] == "formField-disabilityStatus" and "disabilit" not in f["label"].lower():
            f["label"] = "Disability status: " + f["label"]  # labelled only "Please check one of the boxes below" (Brambles)
        opts = f["options"]
        if f["widget"] == "list":
            try:
                opts = list_options(page, f)
            except Exception:
                opts = []
        if f["widget"] == "check":
            opts = ["Yes", "No"]
        kind = "select" if opts else "input_text"
        name = f["id"]
        byname[name] = f
        qs.append({"label": f["label"], "required": f["required"], "fields": [{"name": name, "type": kind, "values": [{"label": o} for o in opts]}]})
    p = answers.plan(qs, prof, company)
    for name, val in p["answers"].items():
        f = byname.get(name)
        if not f:
            continue
        if f["widget"] == "date" and isinstance(val, str):
            # a date picker for a saved text answer: the owner's exact start date (2026-12-02); anything else is left to the owner
            if fx.get("start_date") and val == fx["start_date"]:
                val = tuple(applicant.get("start_date_picker", ()))
            else:
                bad.append(f"date picker, saved answer is text: {f['label']} = {val}")
                continue
        log(f"  {f['label'][:90]!r} -> {val!r}")
        low = re.sub(r"\D", "", val.split("-")[0]) if isinstance(val, str) and answers.rule(f["label"]) == "salary" else ""
        if low and f["widget"] == "text" and not put(page, f, val):
            val = low  # a number-only box: "$85,000 - $100,000" becomes 85000100000 (WGU, 2026-12-08); the owner chose the lower figure
        if not put(page, f, val) and not (isinstance(val, str) and put_ai(page, f, [val])):
            bad.append(f"not filled: {f['label']} = {val}")
    for k, label in p["blocked"]:
        bad.append(f"no saved answer ({k}): {label}")
    for q in qs:  # required, and plan neither answered nor blocked it
        if q["required"] and q["fields"][0]["name"] not in p["answers"] and not any(label == q["label"] for _, label in p["blocked"]):
            bad.append(f"no saved answer: {q['label']}")
    return list(dict.fromkeys(bad))


def next_step(page) -> tuple[str, list[str]]:
    before = step(page)
    btn = page.locator('[data-automation-id="pageFooterNextButton"], [data-automation-id="bottom-navigation-next-button"]').first
    if re.search(r"submit", btn.inner_text(), re.I):
        raise b.BridgeError("refusing to click Submit")
    for _ in range(30):  # after Back, Workday can leave Save disabled (Thinkbrg, 2026-12-02)
        if btn.is_enabled():
            break
        page.wait_for_timeout(500)
    if not btn.is_enabled():
        return before, ["Save and Continue stays disabled"]
    btn.click()
    for _ in range(40):
        page.wait_for_timeout(500)
        if step(page) != before:
            settle(page, 800)
            return step(page), []
        if errs := errors(page):
            return before, errs
    return step(page), errors(page) or ["the step did not change"]


def back_step(page) -> str:
    before = step(page)
    page.locator('[data-automation-id="pageFooterBackButton"], [data-automation-id="bottom-navigation-back-button"]').first.click()
    for _ in range(40):  # read nothing until the previous step is really on screen (a too-early read compared the wrong page)
        page.wait_for_timeout(500)
        if step(page) != before:
            break
    settle(page, 1500)
    for _ in range(20):
        if scan(page):
            break
        page.wait_for_timeout(500)
    return step(page)


def snapshot(page) -> dict:
    return {f["label"]: f["value"] for f in scan(page) if f["widget"] not in ("file",)}


US_STATES = dict(zip("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split(),
    "Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|District of Columbia|Florida|Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|New York|North Carolina|North Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming".split("|")))
ABBR = {v: k for k, v in US_STATES.items()}
ENTERED: list[str] = []  # work and education entries this run filled (employers choose which sections exist)


def review_check(page, resume: Path, typed: dict) -> list[str]:
    """Everything entered, read back from the Review page text. Review reformats some values (IL for Illinois, +1 and
    punctuation in phone numbers, ticked boxes as Yes), so those are compared loosely: phone by digits, state by either form."""
    body, prev = "", None
    for _ in range(30):  # Review fills in after the step label changes; a first read missed most values (Thinkbrg, 2026-12-02)
        body = re.sub(r"\s+", " ", page.inner_text("body"))
        if resume.name in body and body == prev:
            break
        prev = body
        page.wait_for_timeout(700)
    digits = re.sub(r"\D", "", body)
    out = []
    for w in dict.fromkeys(ENTERED + [resume.name] + [v for v in typed.values() if isinstance(v, str) and 2 < len(v) < 80 and v != "checked"]):
        if norm(w) in norm(body) or (len(d := re.sub(r"\D", "", w)) >= 7 and d in digits) or (w in ABBR and f", {ABBR[w]} " in body):
            continue
        out.append(f"not on Review: {w}")
    return out


# ---- run -----------------------------------------------------------------------------------

_PW = None


def playwright():
    """One Playwright for the whole process: a second sync_playwright().start() fails inside the first one's loop (2026-12-08)."""
    global _PW
    if _PW is None:
        from playwright.sync_api import sync_playwright
        _PW = sync_playwright().start()
    return _PW


def run(url: str, create: bool, recheck: bool, auto: bool = False, send: bool = False) -> dict:
    job = find_job(url)
    resume = OUT / applicant.resume_filename()
    OUT.mkdir(parents=True, exist_ok=True, mode=0o700)
    resume.write_bytes(Path(job["resume_pdf"]).read_bytes())
    prof = answers.load_profile(Path(b.os.environ["APPLYPILOT_DIR"]))
    fx, hist = answers.facts(prof), history()
    report = {"job": job["url"], "company": job["company"], "title": job["title"], "resume": job["resume_pdf"], "steps": [], "flags": [], "pauses": []}
    shot = OUT / f"workday-{re.sub(r'[^A-Za-z0-9_-]', '', s.key(b.apply_url(job)))}"

    pw = playwright()
    br = autoapply.connect(pw)
    page = next((pg for pg in br.contexts[0].pages if "myworkdayjobs.com" in pg.url), None) or autoapply.tab(br)
    page.set_default_timeout(10000)
    b.os.environ.get("APPLY_BACKGROUND") == "1" or page.bring_to_front()
    open_form(page, b.apply_url(job))
    today = date.today().isoformat()
    typed: dict = {}
    rechecked: set = set()
    for _ in range(14):
        st = step(page)
        log(f"STEP {st}")
        if st == "sign in":
            why = sign_in(page, fx["email"], create)
            if why and create and "create" not in why:
                first = why
                why = sign_in(page, fx["email"], False)  # the account may exist already: try signing in once
                if why:
                    why = f"create: {first[:80]} / sign in: {why[:80]}"
            if why:  # never wait on a sign-in screen (the owner, 2026-12-08): give up on this job and move on
                remember_bad_host(b.apply_url(job), why)
                report["pauses"].append(f"sign in: {why}")
                report["result"] = f"skipped: sign-in failed ({why})"
                log(f"SKIP sign-in failed: {why}")
                break
            settle(page, 1500)
            continue
        if st == "job page":
            open_form(page, b.apply_url(job))
            if step(page) == "job page":
                if page.get_by_role("button", name=re.compile(r"view application", re.I)).count() or \
                        page.get_by_role("link", name=re.compile(r"view application", re.I)).count():
                    from applypilot.apply.launcher import mark_job
                    mark_job(job["url"], "applied")  # Workday shows "View Application" only after a submission
                    report["result"] = "already applied"
                else:
                    report["result"] = "could not open the application"
                break
            continue
        if re.search(r"review", st, re.I):
            report["review_issues"] = review_check(page, resume, typed)
            page.screenshot(path=str(shot) + "-review.png", full_page=True)
            report["result"] = "at Review, not submitted"
            if send:
                report.update(submit(page, job))
            break
        # the progress bar renders before the form: an early scan sees nothing and nothing gets filled (2026-12-02)
        for _ in range(30):
            if scan(page):
                break
            page.wait_for_timeout(500)
        settle(page, 800)
        if re.search(r"my information", st, re.I):
            bad = my_information(page, fx, job["company"])
        elif re.search(r"experience", st, re.I):
            bad = my_experience(page, hist, resume)
        else:
            bad = screening(page, prof, job["company"], today)
        bad += [f"required and empty: {f['label']}" for f in scan(page)
                if f["required"] and not f["value"] and f["widget"] not in ("file", "readonly") and f"required and empty: {f['label']}" not in bad]
        snap = snapshot(page)
        typed.update({k: v for k, v in snap.items() if v})
        page.screenshot(path=f"{shot}-{norm(st).replace(' ', '-')}.png", full_page=True)
        report["steps"].append({"step": st, "issues": bad})
        for x in bad:
            log("  FLAG", x)
        if bad and auto:
            still = auto_fill(page, fx["full_name"])
            report["steps"][-1]["auto"] = still
            bad = still
            if bad:  # auto never waits: this job is skipped
                report["flags"] += [f"{st}: {x}" for x in bad]
                report["result"] = f"skipped on {st}: " + "; ".join(bad)[:300]
                log(f"SKIP {st}: " + "; ".join(bad)[:300])
                break
        if bad:
            report["flags"] += [f"{st}: {x}" for x in bad]
            if not wait_human(page, f"'{st}' needs you: " + "; ".join(bad)[:400] + ". Fix it and click Save and Continue",
                              lambda p, st=st: step(p) != st):
                report["result"] = f"stopped on {st}"
                break
            continue
        new, errs = next_step(page)
        if errs:
            report["flags"] += [f"{st}: page error: {e}" for e in errs]
            for e in errs:
                log("  ERROR", e)
            if auto:
                report["result"] = f"skipped on {st}: " + "; ".join(errs)[:300]
                log(f"SKIP {st}: " + "; ".join(errs)[:300])
                break
            if not wait_human(page, f"'{st}' shows errors: " + "; ".join(errs)[:400] + ". Fix and click Save and Continue",
                              lambda p, st=st: step(p) != st):
                report["result"] = f"stopped on {st}"
                break
            continue
        if recheck and re.search(r"experience|question", st, re.I) and st not in rechecked:
            rechecked.add(st)
            # back to the step just saved, read every value again, and forward
            back = back_step(page)
            again = snapshot(page)
            lost = {k: (v, again.get(k)) for k, v in snap.items() if v and norm(again.get(k) or "") != norm(v)}
            report["steps"][-1]["recheck"] = {"step": back, "lost": lost}
            log(f"  RECHECK {back}: {'all values kept' if not lost else lost}")
            if lost:
                report["flags"] += [f"{back}: lost after Save: {k}" for k in lost]
            if next_step(page)[1]:  # Save stuck after Back: reload; the draft resumes and the loop carries on from that step
                log("  Save disabled after Back: reloading the draft")
                page.reload(wait_until="domcontentloaded")
                settle(page, 3000)
    report.setdefault("result", "page limit")
    (Path(str(shot) + ".json")).write_text(json.dumps(report, indent=1))
    log("RESULT", json.dumps(report))
    return report


BAD_HOSTS = Path(b.os.environ.get("APPLYPILOT_DIR", ".")) / "workday-bad-hosts.json"


def remember_bad_host(url: str, why: str) -> None:
    """A Workday site whose sign-in failed (email code, locked, rejected) is not tried again by `next`."""
    from urllib.parse import urlparse
    d = json.loads(BAD_HOSTS.read_text()) if BAD_HOSTS.exists() else {}
    d[urlparse(url).netloc] = why[:120]
    BAD_HOSTS.write_text(json.dumps(d, indent=1))


def bad_hosts() -> set:
    return set(json.loads(BAD_HOSTS.read_text())) if BAD_HOSTS.exists() else set()


def run_next(argv: list[str]) -> list[dict]:
    """Complete N Workday applications, newest jobs first: approve each with the standard resume and run it. A job that fails
    (sign-in, closed posting, unanswerable question) is skipped and the next one is tried, up to 5*N attempts."""
    n = next((int(x) for x in argv if x.isdigit()), 1)
    skip = [x.lower() for a in argv if a.startswith("skip=") for x in a[5:].split(",")]
    skip += [x.lower() for x in (b.cfg("settings").get("workday_skip_companies") or [])]
    # shard=i/n: run n copies side by side (each with its own CDP_PORT Chrome); copy i takes the employers whose site hashes
    # to i, so two copies never work on the same employer's site at once (2026-12-09)
    shard = next(((int(a[6:].split("/")[0]), int(a[6:].split("/")[1])) for a in argv if a.startswith("shard=")), (0, 1))
    import zlib
    from urllib.parse import urlparse
    mine = lambda u: zlib.crc32(urlparse(u).netloc.encode()) % shard[1] == shard[0]
    done = []
    sent = lambda: sum(str(r.get("result", "")).startswith("submitted") or "Review" in str(r.get("result", "")) for r in done)
    senior = re.compile(r"\b(?:senior|sr\.?|staff|principal|lead|manager|director|head|vp|architect|ii|iii|iv|[2-5])\b", re.I)
    for j in autoapply.eligible_jobs("nofilter" in argv):
        if "nofilter" in argv and senior.search(j["title"] or ""):  # wider filter, still no senior roles (2026-12-09)
            continue
        if sent() >= n or len(done) >= max(10, 5 * n):  # N = applications completed; skipped jobs do not count
            break
        from urllib.parse import urlparse
        if (s.ats(b.apply_url(j) or "") or ("",))[0] != "workday" or any(x in (j["company"] or "").lower() for x in skip) \
                or urlparse(b.apply_url(j)).netloc in bad_hosts() or not mine(b.apply_url(j)):
            continue
        try:
            autoapply.approve(j)
        except b.BridgeError as e:
            log(f"not approved {j['company']}: {e}")
            continue
        log(f"=== {j['company']} | {j['title']} | {j['location']}")
        try:
            r = run(j["url"], "create-account" in argv, "recheck" in argv, auto="auto" in argv, send="submit" in argv)
        except Exception as e:
            r = {"company": j["company"], "result": f"error: {type(e).__name__} {str(e)[:120]}"}
            if b.conn().execute("SELECT apply_status FROM jobs WHERE url=?", (j["url"],)).fetchone()[0] is None:
                from applypilot.apply.launcher import mark_job
                mark_job(j["url"], "failed", r["result"][:200])  # never offered again
        done.append(r)
        if not str(r.get("result", "")).startswith(("submitted", "already applied")) and "Review" not in str(r.get("result", "")):
            from applypilot.apply.launcher import mark_job
            mark_job(j["url"], "failed", str(r.get("result"))[:200])  # skipped jobs are not offered again
    for r in done:
        log(f"DONE {r.get('company')}: {r.get('result')}")
    return done


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "next":
        run_next(sys.argv[2:])
    elif len(sys.argv) >= 3 and sys.argv[1] == "fill":
        run(sys.argv[2], "create-account" in sys.argv, "recheck" in sys.argv, auto="auto" in sys.argv, send="submit" in sys.argv)
    else:
        sys.exit(__doc__)
