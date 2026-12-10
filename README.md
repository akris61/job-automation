# Job Automation

Finds entry-level jobs and fills out the applications in a real Chrome window (Playwright). It can also submit them.
It works with Greenhouse, Ashby, Lever and Workday. It answers from **your saved answers**. Questions it has no saved answer for go to Gemini, using your saved facts as context.

```
1. find jobs ─► 2. pick the next eligible one ─► 3. open it in Chrome ─► 4. fill every step ─► 5. Review ─► 6. Submit ─► 7. marked "applied"
   (job feeds,      (entry level, US, not a         (Playwright drives      (saved answers →       (checks what      (only with    (never sent
    ATS boards)      duplicate, not applied)         your apply Chrome)      Gemini for the rest)   was entered)      "submit")     twice)
```

## Requirements

| What | Get it |
|---|---|
| macOS or Linux (Windows: WSL) | |
| git, curl | preinstalled on most systems |
| [uv](https://docs.astral.sh/uv/) | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| Node.js 22 | `nvm install 22` |
| Google Chrome | <https://google.com/chrome> (or set `CHROME_PATH`) |
| Gemini API key (free) | <https://aistudio.google.com/apikey> |

## Setup (once, ~10 min)

```bash
git clone https://github.com/akris61/job-automation.git
cd job-automation
scripts/setup.sh        # installs everything (Playwright + Chromium too) and asks for your Gemini key
```

Then:

1. **Add your answers** to `config/applicant.yaml`: work authorization, school, graduation, salary, gender, disability, and so on. The file explains each one.
2. **Add your resume** as `resumes/software-engineering/base.pdf`, then run:
   `ApplyPilot/.venv/bin/python bridge/bridge.py sync-resumes`
3. **Add your contact details** (name, email, phone, links):
   `APPLYPILOT_DIR=data/applypilot ApplyPilot/.venv/bin/applypilot init`
4. **Set a password** for the employer accounts that Workday sites make you create. Add it to `.env` as `SITE_LOGIN_PASSWORD=...`
5. **Turn on submitting** when you're ready: in `config/settings.yaml` set `allow_real_submissions: true`

## Daily use

Set the environment once per terminal:

```bash
set -a; . ./.env; set +a; export APPLYPILOT_DIR=$PWD/data/applypilot LLM_MODEL=$GEMINI_MODEL
PY=ApplyPilot/.venv/bin/python
```

**1. Find new jobs.** No AI is used for this.
```bash
scripts/discover.sh
```

**2. Greenhouse, Ashby and Lever.** This fills and submits the next 3 jobs your saved answers fully cover:
```bash
$PY bridge/autoapply.py submit 3          # Gemini answers unfamiliar questions; add "nollm" to turn that off
$PY bridge/autoapply.py fill 3            # same, but stops before Submit
```

**3. Workday.** This takes the next job from start to finish, with no pauses:
```bash
$PY bridge/workday.py next 1 create-account auto submit
```

| Option | What it does |
|---|---|
| `create-account` | Makes the employer's Workday account (with `SITE_LOGIN_PASSWORD`) if you don't have one |
| `auto` | Never pauses. Gemini answers questions your saved answers miss and ticks consent boxes. Name and signature fields get your real name. A job that still has an empty required field is **skipped** |
| `submit` | Clicks Submit on Review, waits for the "Application Submitted" page, and marks the job applied |
| `skip=a,b` | Never picks these companies. Defense contractors are skipped by default (`workday_skip_companies` in settings.yaml) |

Leave out `submit` to stop on the Review page and check it yourself. A Chrome window opens on port 9333 and stays signed in between runs.

**Run it in the background.** Put `APPLY_BACKGROUND=1` in front of any command. The apply Chrome then stays behind your other windows: it works in one tab and never brings itself to the front. (On a fresh start it also opens off to the side of the screen.) Headless Chrome is not an option, because Workday hides its Apply button from it.
```bash
APPLY_BACKGROUND=1 $PY bridge/workday.py next 10 create-account auto submit
```
To run Workday and Greenhouse at the same time, give one of them its own Chrome: `CDP_PORT=9334`. To run several Workday copies at once, give each its own port and a slice of the jobs: `shard=0/3`, `shard=1/3`, `shard=2/3`.

Some Workday sign-in pages still pull Chrome to the front when they load. On a Mac, also start `python3 scripts/keep_focus.py &`: whenever an apply Chrome takes focus, it hands focus straight back to the app you were using. Your own Chrome is a separate process and is left alone.

On a Mac, also turn off App Nap for Chrome once: `defaults write com.google.Chrome NSAppSleepDisabled -bool YES` (undo: `defaults delete com.google.Chrome NSAppSleepDisabled`). Without it macOS slows an off-screen Chrome so much that Workable forms take over 40 s to appear (2026-12-09).

**4. One specific Workday job:**
```bash
$PY bridge/workday.py fill "<job url>" create-account auto submit
```

## How answers are chosen

1. **Your saved answers** (`config/applicant.yaml`) are matched to each question by rules in `bridge/answers.py`.
2. A **dropdown whose options don't match your answer's wording** goes to Gemini with every option. For example, your "Bachelor's Degree" against their "Bachelor Degree", or "Mobile" against "Pers Mobile". Gemini can only pick one of the listed options.
3. A **question with no saved answer** in `auto` mode goes to Gemini, along with your facts and the `ai_context` lines in applicant.yaml. Again, only listed options are accepted.
4. **Name and signature fields** ("type your name") always get your real full name.
5. **Salary boxes that accept only a number** get the lower figure of your range.
6. **Gender, race, veteran status and disability** come from `demographics` in applicant.yaml. If one is missing there, the form's "decline to answer" option is picked.
7. **Sign-in never waits.** If creating the account or signing in fails, that job is skipped.

## Results

- `logs/`: one log per run. `STEP`, `AUTO`, `AI pick`, `SKIP` and `SUBMITTED` lines show what happened.
- `data/applypilot/autoapply/`: screenshots of every step and of the Review page.
- Each job is marked `applied` or `failed` in the database, so it is never sent twice.

## Safety switches

- Nothing is submitted unless `allow_real_submissions: true` **and** you pass `submit`, or run `autoapply.py submit`.
- CAPTCHAs and email codes are never worked around. Those jobs are skipped.
- Secrets stay in `.env`, which is gitignored. Your contact details are never sent to Gemini.

## Optional: n8n dashboard

`scripts/start.sh` starts n8n (<http://localhost:5678>), Resume Matcher (for tailored resumes) and a local bridge API.
Import `workflows/*.json` into n8n, then add a **Header Auth** credential: `Authorization: Bearer <BRIDGE_TOKEN from .env>`.
Workflow A finds and scores jobs, B is the approval queue, C submits, and D drafts recruiter emails (it never sends them).
`scripts/status.sh` shows what's running and `scripts/stop.sh` stops it all.

## Troubleshooting

| Problem | Fix |
|---|---|
| `Chrome not found` | Install Chrome or set `CHROME_PATH` |
| Workday job `skipped: sign-in failed` | The site wants an email code or the account is locked. It's skipped automatically; the next job runs |
| `skipped on Application Questions` | Add the missing fact to `ai_context` or `answers` in applicant.yaml |
| Gemini error 429 | Free-tier rate limit. The run waits and retries |
| n8n fails to start | n8n needs Node 22 (`nvm install 22`) |

## Tests

```bash
ApplyPilot/.venv/bin/pytest -q bridge -p no:cacheprovider
```

Built on [ApplyPilot](https://github.com/ibarrajo/ApplyPilot) (AGPL-3.0; our changes are in `patches/`), [Resume Matcher](https://github.com/srbhr/Resume-Matcher) and [Playwright](https://playwright.dev).
