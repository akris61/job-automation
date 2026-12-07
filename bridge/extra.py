"""Full-time extras (the owner, 2026-12-01: 300 more, whatever can be found, qualified or not) on the unchanged engine.

Standard resume and the verified profile. Stops at 300 submissions. Forms with unknown answers are skipped."""
import json
import re
import sys

import answers
import autoapply as aa
import bridge as b
import sources as s

b.reject_reason = lambda job: None
# personal history, opinions and counts the owner has not stated: never left to the model (same as interns.py)
PRIVATE = re.compile(r"government|federal|department of|\bdod\b|public (?:sector|official|service)|post-?government|hometown|where are you from|number of years|years of|how (?:many|long)|archetype|favou?rite|nationalit|valid (?:u\.s\. )?visa|type of visa|offer deadline|other offers|interviewed|non-?compete|sanction|political|investigat|litigation|\bpaid\b|\bpay\b|salar|compensat|hourly|\bwage|coursework|courses? (?:have|did) you|housing|do you understand|acknowledge|consent|work environment", re.I)
_plan = answers.plan
answers.plan = lambda qs, prof, co, guess=None, infer=None: _plan(qs, prof, co, guess, (lambda label, opts: None if PRIVATE.search(label) else infer(label, opts)) if infer else None)
_approve, _apply_one, sent = aa.approve, aa.apply_one, [0]


def listed(nofilter=False):
    c, done = b.conn(), set()
    for r in c.execute("SELECT company, site, title, full_description FROM jobs WHERE apply_status IS NOT NULL"):
        done |= b.matching.identity(dict(r))
    return [j for j in json.loads((b.ROOT / "data" / "internships" / "extra.json").read_text()) if not b.matching.identity(j) & done]


def approve(job):
    c = b.conn()
    s.tables(c)
    if not c.execute("SELECT 1 FROM jobs WHERE url=?", (job["url"],)).fetchone():
        s.store(c, b.db, job, "extra")
        c.commit()
    _approve(job)


def apply_one(*a):
    if sent[0] >= 300:
        print("LIMIT 300 submitted", flush=True)
        sys.exit()
    r = _apply_one(*a)
    sent[0] += r["result"] == "submitted"
    return r


aa.eligible_jobs, aa.approve, aa.apply_one = listed, approve, apply_one
if __name__ == "__main__":
    aa.main(sys.argv[1:])
