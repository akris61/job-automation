"""Ashby and Lever forms in the shape Greenhouse's API gives: [{label, required, fields: [{name, type, values}]}]. Reading, filling, confirming."""
from __future__ import annotations

import re

import applicant

TEXT = ("String", "Email", "Phone", "Url", "LongText", "Number")


def _clean(t: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t or "")).replace("\u2731", "").strip()


def _exact(value: str):
    return re.compile(rf"^\s*{re.escape(value)}\s*$")


def _digits(t: str) -> str:
    """A phone number's last ten digits; empty for anything shorter."""
    d = re.sub(r"\D", "", t)
    return d[-10:] if len(d) >= 10 else ""


def ashby_read(page, url: str) -> list[dict]:
    """The form definition the posting page itself loads."""
    with page.expect_response(lambda r: "op=ApiJobPosting" in r.url and r.request.method == "POST", timeout=8000) as got:
        page.goto(url, wait_until="domcontentloaded", timeout=15000)
    post = (got.value.json().get("data") or {}).get("jobPosting")
    if not post:
        raise ValueError("posting closed")
    return ashby_questions(post)


def ashby_questions(post: dict) -> list[dict]:
    out = []
    forms = [post.get("applicationForm") or {}] + [(f.get("form") or f) for f in post.get("surveyForms") or []]
    for form in forms:
        for sec in form.get("sections") or []:
            for e in sec.get("fieldEntries") or []:
                f = e.get("field") or {}
                if e.get("isHidden") or f.get("isDeactivated"):
                    continue
                t = f.get("type")
                vals = [{"label": v.get("label") or v.get("value")} for v in f.get("selectableValues") or []]
                if t == "Boolean":
                    vals = [{"label": "Yes"}, {"label": "No"}]
                kind = "input_file" if t in ("File", "MultiFile") else "input_text" if t in TEXT else "select" if vals else t
                name = "resume" if f.get("path") == "_systemfield_resume" else f["path"]
                label = {"_systemfield_name": "Full name", "_systemfield_email": "Email", "_systemfield_location": "Current location"}.get(f["path"]) or _clean(f.get("title"))
                label = (label + " " + _clean(e.get("descriptionHtml"))).strip() if e.get("isRequired") else label
                out.append({"label": label, "required": bool(e.get("isRequired")), "kind": t, "fields": [{"name": name, "type": kind, "values": vals}]})
    return out


def workable_questions(form: list) -> list[dict]:
    """apply.workable.com/api/v1/jobs/<shortcode>/form, in the Greenhouse shape answers.plan reads (2026-12-09)."""
    out = []
    for sec in form or []:
        for f in sec.get("fields") or []:
            t, fid = f.get("type"), f.get("id")
            if t in ("group",) or not fid:
                continue
            vals = [{"label": "Yes"}, {"label": "No"}] if t == "boolean" else [{"label": c.get("body") or c.get("name") or str(c.get("id"))} for c in f.get("choices") or []]
            kind = "input_file" if t == "file" else "select" if vals else "input_text" if t in ("text", "email", "phone", "paragraph", "date", "number") else t
            name = "resume" if fid == "resume" else fid
            label = {"firstname": "First name", "lastname": "Last name", "email": "Email", "phone": "Phone", "address": "Address"}.get(fid) or _clean(f.get("label"))
            out.append({"label": label, "required": bool(f.get("required")), "kind": {"date": "Date", "multiple": "Multi"}.get(t, t),
                        "fields": [{"name": name, "type": kind, "values": vals, "multi": t == "multiple"}]})
    return out


def workable_fill(page, name: str, value: str, resume) -> bool:
    if name == "resume":
        page.locator('[data-ui="resume"] input[type=file], input[type=file][data-ui="resume"]').first.set_input_files(str(resume))
        page.get_by_text(resume.name).first.wait_for(timeout=10000)
        return True
    box = page.locator(f'[data-ui="{name}"]').first
    if not box.count():
        box = page.locator(f'[name="{name}"]').first
    opts = page.locator(f'[data-ui="{name}"] [role=radio], [data-ui="{name}"] [role=checkbox]')
    if opts.count():  # Workable's own radio buttons: the text is in a span, the input value is true/false
        hit = [x for x in opts.all() if x.inner_text().strip().lower() == value.strip().lower()]
        if not hit:
            return False
        hit[0].click()
        return hit[0].get_attribute("aria-checked") == "true"
    radios = page.locator(f'input[type=radio][name="{name}"], input[type=checkbox][name="{name}"]')
    if radios.count():
        want = {"Yes": "YES", "No": "NO"}.get(value, value)
        for r in radios.all():
            lab = (r.get_attribute("value") or "") + " " + (page.locator(f'label[for="{r.get_attribute("id")}"]').first.inner_text() if r.get_attribute("id") and page.locator(f'label[for="{r.get_attribute("id")}"]').count() else "")
            if want.lower() in [x.strip().lower() for x in lab.split()] or lab.strip().lower() == value.lower() or value.lower() in lab.lower():
                r.check(force=True)
                break
        return any(r.is_checked() for r in radios.all())
    el = box if box.evaluate("e => ['INPUT','TEXTAREA','SELECT'].includes(e.tagName)") else box.locator("input, textarea, select").first
    if el.evaluate("e => e.tagName") == "SELECT":
        el.select_option(label=value)
        return True
    if el.get_attribute("role") == "combobox" or box.locator("[role=combobox]").count():
        el = box.locator("[role=combobox]").first if box.locator("[role=combobox]").count() else el
        el.click()
        el.press_sequentially(value[:30], delay=15)
        page.locator("[role=option]").filter(has_text=re.compile(re.escape(value[:30]), re.I)).first.click(timeout=5000)
        return True
    if el.get_attribute("type") == "tel":
        el.fill(_digits(value)[-10:])
        return _digits(el.input_value()).endswith(_digits(value)[-10:])
    el.fill(value)
    return el.input_value().strip() == value.strip() or _digits(el.input_value()) == _digits(value) != ""


def ashby_fill(page, name: str, value: str, resume) -> bool:
    box = page.locator(f'[data-field-path="{"_systemfield_resume" if name == "resume" else name}"]').first
    if name == "resume":
        box.locator("input[type=file]").set_input_files(str(resume))
        box.get_by_text(resume.name).first.wait_for(timeout=8000)
        return True
    el = box.locator("input:not([type=file]):not([type=radio]):not([type=checkbox]), textarea").first
    tel = box.locator("input[type=tel]").first
    if tel.count():  # its box may also hold the text-message consent radios, which stay untouched
        tel.fill(value)
        return _digits(tel.input_value()) == _digits(value) != ""
    if box.locator("button").filter(has_text=re.compile(rf"^{re.escape(value)}$")).count():
        btn = box.locator("button").filter(has_text=re.compile(rf"^{re.escape(value)}$")).first
        btn.click()
        return "active" in (btn.get_attribute("class") or "") or btn.get_attribute("aria-pressed") == "true"
    if box.locator("input[type=radio], input[type=checkbox]").count() and value in ("Yes", "No") and box.locator("label").filter(has_text=_exact(value)).count() == 0:
        c = box.locator("input[type=checkbox]").first  # a single tick box
        if value == "Yes":
            c.check(force=True)
        return c.is_checked() is (value == "Yes")
    if box.locator("input[type=radio], input[type=checkbox]").count():
        lab = box.locator("label").filter(has_text=_exact(value)).first
        lab.click()
        return box.locator("input:checked").count() == 1
    if el.get_attribute("role") == "combobox" or box.locator("[role=combobox]").count():
        el = box.locator("[role=combobox]").first
        el.click()
        el.press_sequentially(value.split(",")[0][:30], delay=15)
        opt = page.locator("[role=option]").filter(has_text=re.compile(re.escape(value.split(",")[0]), re.I)).first
        opt.click(timeout=5000)
        return value.split(",")[0].lower() in el.input_value().lower()
    el.fill(value)
    return el.input_value().strip() == value.strip() or _digits(el.input_value()) == _digits(value) != ""


def lever_questions(html: str) -> list[dict]:
    from bs4 import BeautifulSoup
    out = []
    soup = BeautifulSoup(html, "html.parser")
    if not soup.select_one("#btn-submit, button.postings-btn"):
        raise ValueError("posting closed")
    for q in soup.select(".application-question"):
        els = [i for i in q.select("input, select, textarea") if i.get("type") != "hidden" and i.get("name")]
        if not els:
            continue
        i = els[0]
        lab = q.select_one(".application-label, .text")
        raw = lab.get_text(" ", strip=True) if lab else q.get_text(" ", strip=True)
        req = "\u2731" in raw or any(e.has_attr("required") for e in els)
        t = i.get("type") if i.name == "input" else i.name
        vals = [{"label": e.get("value")} for e in els] if t in ("radio", "checkbox") else [{"label": o.get_text(strip=True)} for o in i.select("option") if o.get("value")]
        name = i["name"]
        label = {"name": "Full name", "email": "Email", "phone": "Phone", "location": "Current location", "urls[LinkedIn]": "LinkedIn", "urls[GitHub]": "GitHub"}.get(name) or _clean(raw)
        if name == "resume":
            req = True
        out.append({"label": label, "required": req, "kind": t, "fields": [{"name": name, "type": "input_file" if t == "file" else "select" if vals else "input_text", "values": vals}]})
    return out


def lever_fill(page, name: str, value: str, resume) -> bool:
    q = name.replace('"', "")
    if name == "resume":
        page.locator("input[type=file][name=resume]").set_input_files(str(resume))
        page.locator(".resume-upload-success, .filename").filter(has_text=re.compile(re.escape(resume.name) + "|Success", re.I)).first.wait_for(timeout=10000)
        return True
    el = page.locator(f'[name="{q}"]').first
    t = el.get_attribute("type")
    if t in ("radio", "checkbox"):
        for c in page.locator(f'[name="{q}"]').all():
            if c.get_attribute("value") == value:
                c.check(force=True)
                return c.is_checked()
        return False
    if el.evaluate("e => e.tagName") == "SELECT":
        el.select_option(label=value)
        return True
    if name == "location":
        el.click()
        el.fill("")
        city = applicant.get("city_search", "")
        el.press_sequentially(city, delay=25)
        page.locator(".dropdown-location").first.click(timeout=6000)
        return bool(city) and city in el.input_value()
    el.fill(value)
    return el.input_value().strip() == value.strip()


DONE = re.compile(r"successfully submitted|thank you for applying|application (?:has been |was )?(?:received|submitted)|thanks for applying|application submitted", re.I)
REFUSED = re.compile(r"flagged as (?:possible )?spam|couldn.t submit|could not submit|unable to submit|already applied|try again later", re.I)
