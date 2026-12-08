# Job Automation

A local, human-in-the-loop job application pipeline. It finds entry-level jobs, filters and scores them against your resume, tailors the resume for each job, and puts each one in a queue. **Nothing is submitted or emailed until you approve it.**

```
 Job boards & feeds ──► Filter (free) ──► Score (Gemini) ──► Tailor resume ──► Approval queue
  (Indeed, LinkedIn,     (title, age,       (100-point         (Resume Matcher,     (you approve or
   Greenhouse, Lever,     location, grad     match vs. your      one page, facts      reject in n8n)
   Ashby, new-grad        year, years of     resume)             checked)                  │
   lists)                 experience)                                                      ▼
                                                     Recruiter email drafts ◄── Apply (you, or ApplyPilot
                                                     (Hunter + Exa, Gmail        once you turn it on)
                                                      drafts only, never sent)
```

Everything runs on your own computer. The only required API is Gemini, and its free tier is usually enough. Claude is optional: only ApplyPilot's AI browser agent (workflow C) uses it. The scoring model is `gemini-3.1-flash-lite`, and free filters run before any model call.

Built on [ApplyPilot](https://github.com/ibarrajo/ApplyPilot), [Resume Matcher](https://github.com/srbhr/Resume-Matcher) and [n8n](https://n8n.io).

---

## Requirements

| Tool | Version | Install |
|---|---|---|
| macOS or Linux | — | Windows: use WSL2 |
| git, curl | any | usually preinstalled |
| [uv](https://docs.astral.sh/uv/) (Python manager) | latest | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| [Node.js](https://nodejs.org) | **22** | `nvm install 22` or the nodejs.org installer |
| Google Chrome | latest | only needed for automated form filling |
| Gemini API key | free | <https://aistudio.google.com/apikey> |
| pdflatex *(optional)* | — | only for LaTeX resume templates: `brew install --cask basictex` |
| Hunter.io / Exa / Gmail *(optional)* | — | only for recruiter outreach drafts |
| [Claude Code](https://claude.ai/code) CLI *(optional)* | — | only for workflow C (ApplyPilot's AI browser agent fills and submits forms). Not needed for anything else |

You don't need to install Python yourself: uv installs Python 3.12.

## Quick start (about 10 minutes)

```bash
git clone https://github.com/akris61/job-automation.git
cd job-automation
scripts/setup.sh          # installs everything and asks for your Gemini key
```

Then do these four things:

**1. Your details.** Setup creates these files from the examples. They are gitignored, so they stay on your machine.

| File | What to put in it |
|---|---|
| `config/applicant.yaml` | Answers to common application questions: work authorization, school, graduation, salary, and so on |
| `config/candidate.yaml` | A short summary of your degree and graduation date, used for scoring |
| `config/settings.yaml` | Safety switches and job sources. Leave the switches `false` to begin with |
| `config/categories.yaml` | The job titles you want. Set `enabled: true/false` for each category |

**2. Your resume.** Save it as `resumes/software-engineering/base.pdf`, then run:
```bash
ApplyPilot/.venv/bin/python bridge/bridge.py sync-resumes
```

**3. Your contact profile** (name, email, phone and links, used to fill forms):
```bash
APPLYPILOT_DIR=data/applypilot ApplyPilot/.venv/bin/applypilot init
```

**4. Start it:**
```bash
scripts/start.sh      # n8n, Resume Matcher, and the bridge. The first run builds the web app (~3 min)
scripts/status.sh     # shows each service as up or DOWN
```

## Set up n8n (one time)

1. Open <http://localhost:5678> and create the local owner account.
2. **Credentials → Add credential → Header Auth**
   - Name: `Header Auth account`
   - Header name: `Authorization`, Value: `Bearer <BRIDGE_TOKEN>`. Copy the token from your `.env`.
3. Add a second **Header Auth** credential for the "application submitted" webhook:
   - Name: `Header Auth account 2`
   - Header name: `X-ApplyPilot-Token`, Value: the `APPLYPILOT_WEBHOOK_TOKEN` from `.env`
4. **Workflows → Import from file**, then import each file in `workflows/`:

| Workflow | What it does |
|---|---|
| `A_intake.json` | Discover, enrich, score and tailor new jobs. Click **Execute** to run it |
| `B_approval.json` | Shows the queue and a form to approve or reject each job |
| `C_submit.json` | Submits an approved job with ApplyPilot's AI browser agent, which needs the Claude Code CLI. The bridge refuses while `allow_real_submissions` is false |
| `D_outreach.json` | *(optional)* Finds recruiters with Hunter and Exa and saves **Gmail drafts**. It never sends |

5. In each imported workflow, open the nodes that show a warning and pick the credential you just made. For D, also add Hunter, Exa and Gmail credentials.

## Daily use

1. Run workflow **A**, or run discovery by hand:
   ```bash
   scripts/discover.sh
   ```
2. Open workflow **B** and read each tailored PDF. **Read every resume before you approve it**: the model sometimes adds phrases you did not write. Approve or reject each one.
3. Apply to the approved jobs:
   - **By hand (recommended):** `scripts/apply_next.py` opens the next approved job in your own Chrome with the right resume. A browser extension such as Simplify can fill the form, and you click Submit.
   - **Automatic Greenhouse forms:** `ApplyPilot/.venv/bin/python bridge/autoapply.py screen` shows which forms your saved answers cover. Then use `fill N` to fill without submitting, or `submit N`. `submit` needs `allow_real_submissions: true`.
   - **Workday:** `ApplyPilot/.venv/bin/python bridge/workday.py fill <job-url>` fills every step and stops on the Review page. It never clicks Submit.

## Safety

- `allow_real_submissions` and `allow_email_send` in `config/settings.yaml` start as **false**. Nothing is submitted or sent until you change them.
- Only jobs you approve in the queue can be submitted. Each job is submitted at most once, and duplicates are blocked.
- A question with no saved answer is never guessed. That job is skipped and left to you. CAPTCHAs, email codes and account sign-ups are never worked around.
- Outreach only creates Gmail **drafts**.
- All services listen on `127.0.0.1` only. Secrets live in `.env` (mode 600, gitignored). On a Mac they can also live in the Keychain under the service `job-automation`.
- Never run ApplyPilot's own `tailor` stage or `run all` on `data/applypilot`. Never use `apply --dry-run` there either: a dry run marks jobs as applied.

## Configuration reference

| File | Purpose |
|---|---|
| `config/categories.yaml` | Job categories: title keywords and search queries |
| `config/filters.yaml` | Free filters: age, location, seniority words, years required, regex gates |
| `config/scoring.yaml` | Score weights and cutoffs |
| `config/industries.yaml` | Industries to include or exclude |
| `config/sources.yaml` | Job feeds and ATS boards, and your graduation date for eligibility checks |
| `config/resumes.yaml` | Which base resume each category uses, plus optional LaTeX templates |
| `config/settings.yaml` | Model options, page limits and the safety switches |
| `config/applicant.yaml` | Your answers to application questions |

Each file is read on every call, so you don't need to restart after editing.

## Troubleshooting

| Problem | Fix |
|---|---|
| `scripts/status.sh` shows a service DOWN | Read the matching file in `logs/` |
| n8n fails with a sqlite or `node:sqlite` error | n8n needs Node 22: `nvm install 22`, then run `scripts/start.sh` again |
| Port 8001 is in use | `RESUME_MATCHER_PORT=8011 scripts/start.sh`, and change `resume_matcher_url` in settings.yaml to match |
| Gemini error 429 (rate limit) | The bridge waits and retries (15, 30, 60 s). On the free tier, lower `max_scored_per_run` in `filters.yaml` |
| PDF not generated | The Resume Matcher web app on port 3000 must be running; see `logs/resume-matcher-web.log` |
| `Missing GEMINI_API_KEY` | Run `scripts/setup.sh` again, or add the key to `.env` |

Stop everything with `scripts/stop.sh`.

## Tests

```bash
ApplyPilot/.venv/bin/pytest -q bridge -p no:cacheprovider     # bridge (uses config/applicant.example.yaml)
cd ApplyPilot && .venv/bin/pytest -q                           # ApplyPilot with this project's patch
```

## Layout

```
bridge/        localhost API that n8n calls (Bearer BRIDGE_TOKEN), plus the form fillers
config/        YAML settings; *.example.yaml are the templates
patches/       changes to ApplyPilot (webhook, approval gate, neutral scoring), applied by setup.sh
scripts/       setup, start, stop, status, discover, apply_next
workflows/     n8n workflows to import
ApplyPilot/, Resume-Matcher/   cloned by setup.sh at pinned commits (not in this repo)
data/, logs/, resumes/         your data (gitignored)
```

## License

`patches/applypilot.patch` modifies ApplyPilot and is under ApplyPilot's AGPL-3.0 license. Resume Matcher is Apache-2.0. Use this tool responsibly, and follow each job site's terms of service.
