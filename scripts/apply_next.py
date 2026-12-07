#!/usr/bin/env python3
"""Open approved jobs one at a time in your own Chrome, where Simplify fills the form and you submit.

  scripts/apply_next.py              next approved, unsubmitted job, then the one after it
  scripts/apply_next.py visa         only jobs whose company or URL contains "visa"
  scripts/apply_next.py --list       show what is waiting
  scripts/apply_next.py --resend URL send the submitted event again (n8n was down)

No model and no browser automation. Outreach runs only after you confirm the employer's confirmation page.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

VENV = Path(__file__).resolve().parents[1] / "ApplyPilot" / ".venv" / "bin" / "python"
if VENV.exists() and Path(sys.prefix).resolve() != VENV.parents[1].resolve():
    os.execv(str(VENV), [str(VENV), *sys.argv])  # always run in ApplyPilot's environment

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
import bridge as b  # noqa: E402

READY = Path(os.environ["APPLYPILOT_DIR"]) / "apply-now"
# Stopped before anything was sent. Any other status (applied, in_progress, failed, unverified) is never offered.
OPEN = ("captcha", "screening_questions", "login_required", "sms_verification", "blocked")


def blocker(job: dict) -> str | None:
    """Why this job must not be applied to, or None."""
    c = b.conn()
    row = c.execute("SELECT status FROM review_queue WHERE url=?", (job["url"],)).fetchone()
    if not row or row["status"] != "approved":
        return "not approved"
    if job["applied_at"] or c.execute("SELECT 1 FROM submissions WHERE url=?", (job["url"],)).fetchone():
        return "already submitted"
    status = job["apply_status"]
    if status not in (None, "manual") and not (status == "needs_human" and job["needs_human_reason"] in OPEN):
        return f"status is {status}"
    applied = [dict(r) for r in c.execute("SELECT * FROM jobs WHERE applied_at IS NOT NULL")]
    if other := b.matching.find_duplicates(applied + [job]).get(job["url"]):
        return f"duplicate of submitted job {other}"
    if not job["tailored_resume_path"] or not Path(job["tailored_resume_path"]).is_file():
        return "tailored resume is missing"
    try:
        b.require_usable(job)
    except b.BridgeError as e:
        return str(e)
    return None


def waiting(match: str = "") -> list[dict]:
    rows = b.conn().execute("""SELECT j.* FROM review_queue q JOIN jobs j USING (url) WHERE q.status='approved'
        AND j.applied_at IS NULL ORDER BY j.apply_status IS 'needs_human', q.decided_at""").fetchall()
    jobs = [dict(r) for r in rows if match.lower() in f"{r['company']} {r['url']} {r['application_url']}".lower()]
    return [j for j in jobs if not blocker(j)]


def prepare(job: dict) -> Path:
    """Put this job's files, and only this job's, in one folder; show it and copy the resume's path."""
    shutil.rmtree(READY, ignore_errors=True)
    READY.mkdir(mode=0o700, parents=True)
    name = b.ap_config.load_profile()["personal"]["full_name"].replace(" ", "_")
    resume = READY / f"{name}_Resume.pdf"
    shutil.copy(job["tailored_resume_path"], resume)
    letter = Path(job["cover_letter_path"] or "")
    if letter.is_file():
        shutil.copy(letter, READY / f"{name}_Cover_Letter{letter.suffix}")
    subprocess.run(["pbcopy"], input=str(resume), text=True, check=False)
    subprocess.run(["open", "-R", str(resume)], check=False)
    subprocess.run(["open", "-na", "Google Chrome", "--args", "--profile-directory=Default", b.apply_url(job)], check=False)
    return resume


def notify(job: dict) -> bool:
    from applypilot.apply.webhook import notify_applied
    os.environ.setdefault("APPLYPILOT_WEBHOOK_URL", "http://127.0.0.1:5678/webhook/applypilot-submitted")
    if not os.environ.get("APPLYPILOT_WEBHOOK_TOKEN"):
        os.environ["APPLYPILOT_WEBHOOK_TOKEN"] = subprocess.run(
            ["security", "find-generic-password", "-s", "job-automation", "-a", "APPLYPILOT_WEBHOOK_TOKEN", "-w"],
            capture_output=True, text=True).stdout.strip()
    return notify_applied({**job, "_submission_confirmed": True})


def mark(url: str, result: str, note: str = "") -> str:
    job = b.get_job(url)
    if why := blocker(job):  # it may have changed while the form was open
        return f"not changed: {why}"
    if result == "submitted":
        subprocess.run([sys.executable, "-m", "applypilot", "apply", "--mark-applied", url], check=True, capture_output=True)
        sent = notify(b.get_job(url))
        return "submitted" + ("; outreach started" if sent else f"; n8n was not reached, later run: scripts/apply_next.py --resend '{url}'")
    if result == "skipped":  # attempts are used up, so no agent retries it
        subprocess.run([sys.executable, "-m", "applypilot", "apply", "--mark-failed", url, "--fail-reason",
                        f"owner_skipped {note}".strip()], check=True, capture_output=True)
        return "skipped"
    c = b.conn()
    c.execute("""UPDATE jobs SET apply_status='needs_human', apply_category='needs_human', needs_human_reason='blocked',
        needs_human_url=?, needs_human_instructions=? WHERE url=?""", (b.apply_url(job), note, url))
    b.db.transition_state(c, url, "needs_human", reason=f"owner: blocked {note}".strip(), force=True)
    c.commit()
    return "blocked (offered again after the others)"


def resend(url: str) -> str:
    job = b.get_job(url)
    if not job["applied_at"]:
        return "not submitted"
    return "sent" if notify(job) else "n8n was not reached"


def ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        return "q"


def main(args: list[str]) -> None:
    if args[:1] == ["--resend"]:
        return print(resend(args[1]))
    jobs = waiting(args[0] if args and args[0] != "--list" else "")
    if args == ["--list"] or not jobs:
        for j in jobs:
            print(f"{j['company']} - {j['title']}" + (f"  [{j['needs_human_reason']}]" if j["needs_human_reason"] else ""))
        return print(f"{len(jobs)} waiting")
    for i, j in enumerate(jobs, 1):
        if why := blocker(b.get_job(j["url"])):
            print(f"{j['company']}: {why}")
            continue
        print(f"\n[{i}/{len(jobs)}] {j['company']} - {j['title']}\n{b.apply_url(j)}")
        print(f"Resume (path copied; Finder is open): {prepare(j)}")
        if j["needs_human_instructions"]:
            print(f"Note: {j['needs_human_instructions'][:400]}")
        while (a := ask("[s]ubmitted  s[k]ip  [b]locked  [q]uit: ").lower()) not in ("s", "k", "b", "q"):
            pass
        if a == "q":
            return print("Left unchanged.")
        if a == "s" and ask("Type yes if you saw the employer's confirmation page: ").lower() != "yes":
            print("Left unchanged.")
            continue
        note = ask("Reason (optional): ") if a != "s" else ""
        print(mark(j["url"], {"s": "submitted", "k": "skipped", "b": "blocked"}[a], "" if note == "q" else note))


if __name__ == "__main__":
    main(sys.argv[1:])
