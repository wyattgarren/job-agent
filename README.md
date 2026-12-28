# job-agent

A local app that discovers entry-level IT jobs (plus separate tracks for entry-level AI and automation jobs and tech sales jobs) from public Greenhouse, Lever, Ashby, Workday, iCIMS, SAP SuccessFactors, Paylocity, JazzHR and USAJobs job boards, plus University System of Georgia schools on OneUSG Careers and, if you turn remote jobs on, many employers' remote jobs through the Himalayas API (SmartRecruiters and RSS news feeds are supported too, but no such sources are configured right now),
scores them against your resume, shows which skills and certifications employers keep asking for that
you don't have yet, and tailors a one-page resume and cover letter per job. You review each job in the
dashboard, approve the ones worth it, and apply on the real posting yourself.
**job-agent never fills in or submits an application form.**

![Dashboard demo](docs/demo.gif)

*(Demo uses seeded sample data — see [Generating the demo assets](#generating-the-demo-assets).)*

## Why this exists

Job hunting after graduation means repeating the same steps for every posting: find it, decide if
it's worth it, tailor a resume to it, apply. Finding, filtering and tailoring are mechanical and
eat most of the time; deciding is not. job-agent does the finding, scoring and tailoring, and
turns everything it rejects into insight (what to learn or earn next). The application itself is
yours: an earlier version tried to prefill forms with a browser, but every board's form is
different, many sit behind CAPTCHAs or account logins, and it never got reliable, so it was
removed in favor of a better job board.

## The hard rules

These are enforced in code, not just in a prompt, and they don't have an override flag:

| Rule | Where it's enforced |
|---|---|
| **Never fabricate.** Tailoring may only reorder, reword, or emphasize content already in `data/master_resume.yaml`. No new skills, certs, titles, dates, or numbers. | [`tailor/validator.py`](job_agent/tailor/validator.py) — a deterministic checker, not an LLM judging another LLM. Flags any new number or capitalized term not traceable to the master resume; retries once with the LLM, then routes to `NEEDS_HUMAN` if it still fails. |
| **Never applies for you.** No application form is opened, filled, or submitted by job-agent. | There is no browser automation in the package at all (Playwright is only a dev extra, for `scripts/capture_demo.py`). Approve only moves a job to *Ready to apply*; you apply on the posting and press **Mark applied**. |
| **No CAPTCHA/bot-detection workarounds, no logins.** | Discovery only reads public job-board APIs and public posting pages. It never logs in, creates an account, or touches a CAPTCHA. Workday, iCIMS, SuccessFactors, USAJobs and OneUSG need an account to apply, and the tailored job's history says so. |
| **No LinkedIn/Indeed automation.** | Greenhouse, Lever, Ashby, SmartRecruiters, Workday, iCIMS, and USAJobs are implemented (no SmartRecruiters boards are configured right now), all through the same `SourceFetcher` interface, using each ATS's public job-board API. iCIMS has no public API, so its fetcher reads the portal's public `sitemap.xml` and the keyword-matching posting pages (their schema.org JobPosting JSON-LD), paced 1s apart, only on paths robots.txt allows: each portal's robots.txt is read at run time (cached a few hours) and a disallowed path is never requested. SuccessFactors career sites (Aflac, Fulton County Schools) are read the same way as iCIMS: the public `sitemap.xml`, then the keyword-matching posting pages (schema.org microdata), only on robots.txt-allowed paths. Paylocity boards (small Georgia employers) are read from the public board page, which carries its own job list, then only the postings that match by title and location, paced 1s apart. JazzHR career pages (McKenney's) are read the same way: the public list of openings, then only the matching postings, on robots.txt-allowed paths. OneUSG Careers (Oracle PeopleSoft, shared by all USG schools) has no robots.txt and no API, so its fetcher replays the public, no-login job search a browser makes (open the school's search page, "View All Jobs", then "more" until every row is loaded), paced 1s apart. Himalayas, a remote-job site, is read through its free public API (no key), paced 1s apart; per its terms each job keeps its Himalayas apply link, the job page credits Himalayas, and closed jobs are removed. An RSS fetcher for employers that only announce openings on a news feed is also available. LinkedIn connections come only from a Connections.csv you export yourself (see [Who you know](#who-you-know-linkedin-connections)); nothing ever talks to LinkedIn. |
| **No secrets in code.** | `.env` is gitignored from the very first commit. |
| **Be polite to sites.** | Rate-limited requests with a real User-Agent; per-source exponential backoff on repeated failures. |

## Pipeline

```
DISCOVER  →  SCORE  →  TAILOR  →  (you: APPROVE / EDIT / REJECT)  →  (you apply on the posting)  →  MARK APPLIED
   │           │          ╲
   │           │           ╲→  NEEDS_HUMAN  (tailoring failed validation or returned nothing: retry or apply anyway)
   │           ╰→  rejected as out of reach  →  SKILL GAPS report, SCREENED OUT page
   ╰→  ghost / scam / stale postings dropped
```

| Stage | Module | What it does |
|---|---|---|
| Discover | `discover/` | Pulls jobs from each board in `config/sources.yaml`, filters by keyword/location/seniority, dedupes by URL, then drops ghost postings: older than 60 days, reposted copies, scam phrases, and whole boards whose newest posting is over 90 days old (`discover/ghost.py`, no LLM calls). Softer warning signs get a CHECK POSTING badge. |
| Score | `score.py` | LLM rates fit 0–100 against the master resume with a one-line reason; below-threshold jobs are auto-rejected, and what they asked for feeds the Skill gaps report. |
| Tailor | `tailor/` | LLM produces a tailored resume + cover letter, the no-fabrication validator checks it (retry once, then flag), WeasyPrint renders both to PDF. The resume is always one page: if it runs over, the layout tightens, then the lowest-priority items (last bullets, extra project bullets, skills past 12, and so on) are cut until it fits. A resume that still can't fit goes to `NEEDS_HUMAN`. Skills are grouped under your own categories, and the LLM picks and orders the projects that fit the job but must copy their bullets word for word (the validator checks both). Projects come before Experience for IT and AI jobs, and after it for sales jobs. Trimming never adds or rewords anything, and contact, education (with GPA and honors) and certifications are never cut. Every resume, on every track, keeps the master summary's own opening word for word, even when trimming (the text before "seeking", or `summary_opening` if set; the validator flags a rewrite), and Education always comes right after the summary. Once your `grad_date` month arrives, the prompt says you've graduated and the validator flags a summary or cover letter that says you're still finishing the degree. The saved tailored content (the job page diff and Edit form) matches the PDF, and the job page lists anything cut. No extra LLM call. |
| Review | dashboard | Every tailored job lands in the review queue. You see the score and reason, badges (stretch, ghost check, pay structure, grade), a master-vs-tailored diff and the cover letter, then Approve / Edit / Reject. |
| Apply | you | Approved jobs wait under **Ready to apply** with the posting link and both PDFs. Apply on the posting, then press **Mark applied** (it works from any state, so you can also apply straight from the review queue). The Applications page keeps the log and tracks what happened next. |

Every transition between states (`DISCOVERED → SCORED → TAILORED → APPROVED → APPLIED`, plus `REJECTED` /
`NEEDS_HUMAN` / `FAILED` / `EXPIRED`; `PENDING_APPROVAL` is the old post-prefill state, and jobs
left there still show in the review queue) is logged to `StateTransition` in SQLite — that
log is also what makes the autonomous loop crash-safe: there's no separate checkpoint file, a
restart just picks each job up from whatever state it's already in.

## No paid API billing

All LLM calls shell out to the local `claude` CLI in headless mode (`claude -p ... --output-format
json --json-schema ...`), running on your existing Claude subscription rather than a billed API key.
That's behind an `LLMClient` interface ([`llm/base.py`](job_agent/llm/base.py)) so a local model
(Ollama) can be swapped in later without touching `score.py` or `tailor.py`.

## Setup (macOS)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# WeasyPrint needs native libs for PDF rendering (macOS):
brew install pango cairo gdk-pixbuf libffi

cp .env.example .env   # optional: NTFY_TOPIC for push notifications; USAJOBS_API_KEY/USAJOBS_EMAIL
                       # (https://developer.usajobs.gov/APIRequest/Index) required for the USAJobs source
cp data/master_resume.example.yaml data/master_resume.yaml   # gitignored -- fill in your own resume

python -m job_agent init-db
```

`data/master_resume.yaml` holds the resume content every tailored output is validated against — it's
gitignored, so replace the example content with your own real experience before running
`score`/`tailor` for real. Each skill there is a `name` plus a `category` (Systems, Support, ...), and
you need at least 4 categories, 5 at most on any one resume: a tailored resume prints skills as 4–5
labeled lines, using only your own categories. If any skill has no category, tailoring stops with one
clear flag instead of guessing; see `data/master_resume.example.yaml` for the format. Edit `config/sources.yaml` with the Greenhouse boards you want to watch,
and `config/settings.yaml` for the score threshold, rate limit, and location filters.

Right now it looks for hybrid and in-person jobs only: `filters.location.accept_remote_us` is `false`.
Fully remote jobs are dropped (a job that says hybrid, or lists a Georgia office as well, stays), ones
already waiting in the queue are rejected on the next run unless you approved them, and the
remote-only Himalayas source isn't fetched. The Screened out page hides remote jobs too. Set it to `true` to include remote US jobs again.

## Usage

```bash
python -m job_agent discover          # pull new jobs from configured boards
python -m job_agent score             # rate fit against the master resume
python -m job_agent tailor            # tailored resume + cover letter PDFs
python -m job_agent dashboard         # review queue at http://127.0.0.1:8000
python -m job_agent gaps              # most-requested certs/skills you're missing (no LLM calls)
python -m job_agent retire-source "Kelly"  # expire unapplied jobs from a board you removed
python -m job_agent sources           # per-board health: fetched/matched/new, errors, dead boards
python -m job_agent network import Connections.csv [--owner "Dad"]  # who you know (see below)
python -m job_agent update            # git pull + restart the dashboard (see "Updating" below)

python -m job_agent run --hours 3     # the whole loop, on a schedule, for N hours
```

`run --hours N` loops discover → score → tailor with per-source backoff on repeated
failures, and ends with a summary: *"X to review, Y need you, Z failed."* — printed and,
if `NTFY_TOPIC` is set, pushed to your phone via [ntfy.sh](https://ntfy.sh).

### Updating

After a PR merges, `python -m job_agent update` pulls the latest code and restarts the always-on
dashboard so it serves it:

1. `git pull --ff-only` in the repo folder. If you have local commits or uncommitted changes that
   conflict, it stops with git's message and changes nothing (it never makes a merge commit).
2. Prints the new commits, or "Already up to date".
3. `launchctl kickstart -k` on the dashboard LaunchAgent. If the agent isn't installed it tells you
   to run `schedule install-dashboard`.

If `pyproject.toml` changed, it skips the restart and tells you to run `pip install -e ".[dev]"`
first, then `update` again. The scheduled run starts a fresh process each time, so it needs no
restart. Exits non-zero on any failure.

To make it one word from any folder, add an alias to `~/.zshrc` (then `source ~/.zshrc`). It
calls the venv's Python directly, so the venv doesn't need to be active:

```bash
alias jobupdate='~/Cursor/Projects/Ongoing/job-agent/.venv/bin/python -m job_agent update'
```

`-m job_agent` finds the package from any folder because it's installed into the venv with
`pip install -e`, and `update` always pulls the repo the package lives in.

## Three tracks: IT support, AI & automation, and sales (plus a controls and networks trial)

Every job belongs to one track, decided at discovery by which keyword list its title matched:

- **IT support** (the original track): `keywords` in `config/sources.yaml`. Unchanged by the other tracks.
- **AI & automation**: entry-level AI, automation and AI-assisted engineering roles, like Accenture's
  "AI Native Analyst". A title matches on one of the `ai_keywords` phrases ("AI Automation", "AI
  Operations", ...), or on an AI word plus an entry-level word ("Associate AI Engineer", "Forward
  Deployed Engineer, New Grad"). A bare "AI Engineer" or "AI Consultant" doesn't match, because those
  are mostly mid-level and every match costs a scoring call. Every board except USAJobs and the
  controls and networks trial's own five lists `ai_keywords`; Accenture and Deepgram are searched for this track only.
- **Sales**: `sales_keywords` (SDR, BDR, Account Executive, Inside Sales, ...), matched against the
  title only, as whole words, so it adds few scoring calls. Only sources that list `sales_keywords`
  can produce sales jobs: tech companies yes; hospitals, schools, government and staffing boards no.
  The goal is IT/tech sales, with high-upside commission roles elsewhere as a fallback.

**Controls and networks trial** (started 2026-12-27): building controls, SCADA and OT security jobs, plus
(since 2026-12-28) hands-on network jobs like fiber, cabling, low voltage and data center technician, to count
how many fit before building a full track. `ot_keywords` are matched against the title only, as whole
words, on nine boards: Johnson Controls, Trane, Carrier (Automated Logic), Convergint, QTS Data Centers, McKenney's, State of
Georgia, Georgia Tech and Kennesaw State. Teaching, sales and upper-grade titles are dropped (`ot_title_exclude` in
`config.py`). These jobs still take **one** scoring call, with a controls rubric: a posting that accepts a
computing background ("computer science or equivalent"), or says it takes people with no trade experience, can score
as a reach (STRETCH), while one that requires electrical, HVAC, PLC or controls experience scores low. Hands-on network titles get a second rubric,
which asks whether the posting is open to someone new to field work. Tailoring adds a note not to
imply electrical, PLC, building-automation, fiber or data center experience, and on every track the validator flags
those claims unless your master resume uses the word. Saying you're new to that work passes. The queue's **Controls & networks (trial)** view shows how
many were found, scored worth a look and screened out. Delete the `ot_keywords` lines to end the trial.

What's different for AI jobs:

| Stage | AI-track behavior |
|---|---|
| Discover | Title only, as whole words. `filters.ai_title_exclude` drops marketing, factory, lab, building and test automation, research, faculty and student posts, and AI sales. Seniority words still apply. |
| Score | Still **one** LLM call per job, with an AI rubric: hands-on AI tools, scripting, APIs, Git and cloud count, including from projects; an information systems degree meets "computer science or a related field"; roles that require paid engineering or data science experience score low. |
| Tailor | An emphasis note puts programming, automation and AI-tool skills and real projects first, and says not to imply paid engineering experience or name tools that only the posting mentions. The same validator checks the result. |
| Skill gaps | Included, and the toggle narrows the report to AI jobs. |

What's different for sales jobs:

| Stage | Sales-track behavior |
|---|---|
| Discover | `filters.sales_title_exclude` drops retail-floor and enterprise/strategic AE titles, and a posting tied to another state's territory ("Remote - Ohio, USA") is dropped. Seniority words still apply. |
| Ghost filter | Pay-to-join, starter kits, MLM / "network marketing", and commission-only pay pitched with "be your own boss"-style lines are dropped. Commission-only, 1099 and similar get a CHECK POSTING badge. Real base + commission or uncapped OTE roles pass with no flag. |
| Score | Still **one** LLM call per job, with a sales rubric: customer-facing work, communication and your IT background count, tech sales scores highest, and non-tech sales loses about 15 points. An SDR, BDR or sales development job selling technology is kept as STRETCH below the usual cutoff when its only gap is one year of sales experience ("1-2 years" counts as one); two or more years, or another gap such as a language, still follows the score (`sales_stretch` in `settings.yaml`). The same call reports the pay structure (shown as a badge) and whether it's tech sales. |
| Tailor | A short emphasis note puts real customer-facing and communication content first. Jobs you mark `always_include_for: [sales]` in `master_resume.yaml` (say, an early customer service job) are on every sales resume: if the LLM leaves one out it's added with your own bullets, and trimming never drops it. (The key works for `it` and `ai` too.) The validator also flags sales-experience words (quota, pipeline, closed deals, revenue, book of business, cold calling) in any tailored resume or cover letter unless your master resume already uses them, so a sales claim can't be invented. |
| Skill gaps | Not tracked: the report covers IT support and AI jobs only. |

The dashboard has an **All / IT support / AI & automation / Sales / Controls & networks (trial)** toggle under the nav (remembered in a cookie). It
filters the queue, Needs-you list and applications. The queue page also shows a small per-track
table: to score, to review, to apply, needs you, and applied. Skill gaps never cover
sales jobs, so the Skill gaps link is hidden under Sales. The per-company cap
(`application_cap`) is shared across all tracks. A source that is really many employers can have its own
limit in `max_per_company_overrides`: State of Georgia, where every agency posts, gets 6 instead of 2.

## Skill gaps: what to learn or earn next

Every IT support or AI job rejected as out of reach (a hard blocker, or a score below `stretch_threshold`) says
something about what employers want. The dashboard's **Skill gaps** page (`/gaps`) and
`python -m job_agent gaps [--days 30] [--limit 15]` rank the certifications, skills, and years of
experience those jobs asked for that your master resume doesn't show, with how many jobs named
each one and links to them. Sales-track jobs are never counted, and jobs from the controls and networks trial only show under their own toggle. Only technology requirements are ranked: non-technology ones
(licenses, clearances, degrees, soft skills and the like) are left out and listed under "Left out"
instead, and adding a word to `tech_terms` in `config/skill_aliases.yaml` brings one back.

It costs nothing extra to run. The scoring call already extracts required certifications,
required years, and (as part of the same call) the required skills your resume is missing; that
output is saved per job in the `ScoreDetail` table and reused here, with no LLM call. Jobs scored
before that table existed fall back to their blocker text plus a keyword scan of the saved
description, and are flagged *scan* on the page since a scan can't tell "required" from
"preferred". Near-duplicates ("AWS cert", "AWS Certified Cloud Practitioner") are folded together
through [`config/skill_aliases.yaml`](config/skill_aliases.yaml), and anything you already hold
(earned certs, resume skills and bullets) is left out, as is anything on that file's `ignore` list
(GPA and academic honors by default).

## Screened out: good jobs the rules missed

The **Screened out** page (`/screened-out`) shows what never reached your queue, and why:

- **Rejected by scoring**: each job with its score, the rule that stopped it (low score, a
  requirement such as years of experience, or the company limit) and the scorer's own sentence. Jobs
  you rejected by hand aren't listed. **Bring back** keeps the score and tailors a resume in the next
  run, with no new scoring call. The company limit then leaves that job alone.
- **Near misses, never scored**: open postings that exactly one filter rule dropped (title keywords,
  location, or a title word like "Developer"), when the title or place looks relevant
  (`discover/near_miss.py`). They come from listings each run already downloads, so they cost no LLM
  calls or extra requests. **Bring back** gives the posting one scoring call in the next run and skips
  the title, location, age and repost rules for it, but never the scam check. A posting leaves the
  list when it closes, and each board keeps at most 60. Himalayas has none, since each run only sees a
  sample of its jobs.

The top of the page counts what you've brought back by rule, which shows what to loosen in
`config/sources.yaml` or `config/settings.yaml`.

## Applications you made elsewhere

Applied on LinkedIn, a company's own site or through a referral? On the **Applications** page, open
**+ Add an application you made elsewhere** and enter the company, job title and date applied (today by
default), plus the posting link and location if you have them. It joins the same list and counts
toward the same totals, follow-up badges, outcomes and funnel, marked *Added by hand*.

To keep the count right, nothing is added twice: a link job-agent already has marks that job applied
(or says it's already on your list), and the same title at the same company asks whether it's the
same job first. It works the other way too: discovery skips a posting with the same company and title
as one you added in the last 90 days, so it isn't scored and queued as new. A mistake can be taken off with **Remove from list** on its details page. The link is
only stored, never opened, and there are no LLM calls: these jobs aren't scored or tailored.

## After you apply: outcomes and follow-ups

On the **Applications** page (and on an applied job's own page) each application has an Outcome
column: record **Interview**, **Offer**, **Rejected by employer**, **No response** or **Followed up**
as replies come in, with **Undo** for a misclick. It's all by hand: job-agent doesn't read your
email or check employer sites, and there are no LLM calls.

- An application with no outcome gets a **Follow up?** badge after `applications.follow_up_days`
  (10 by default, in `config/settings.yaml`). Recording **Followed up** restarts that count, and
  "Show only these" lists just the ones due.
- **What happened next** shows a funnel by company (and by track, when both have applications):
  applied, interviews, offers, rejections, no response, still waiting, and the interview rate, so
  you can see which boards actually lead to interviews. An application that reached an interview
  still counts as one if it was rejected afterwards.

Each outcome is a row in the `applicationevent` table (a log, not one status column), so nothing
about the job's own state changes: it stays `APPLIED`.

## Who you know: LinkedIn connections

Jobs at a company where you know someone get a **KNOW N HERE** badge in the queue (hover it for
names), and the job page lists each person, their position, and whose network they came from. The
queue's *Only jobs where you know someone* link filters to just those; the fit score and the order
never change.

The **Network** page (`/network`) starts with who could help:

- **People to talk to** lists connections at companies you applied to, then at companies with open
  jobs, then anyone whose title is IT, recruiting or sales (plain keyword rules in `network.py`).
- **Companies you applied to** shows who you know at each one. Where you know nobody, **Find
  someone** opens a LinkedIn people search for that company plus your school (`network.school` in
  `config/settings.yaml`) in a new tab. It's only a link: job-agent never requests LinkedIn.
- **Your outreach** tracks the people you reach out to. Press **Track** next to anyone on this page
  or a job page, then set To contact, Messaged, Replied, Referred me or No reply, with a note and a
  follow-up date. Messaged sets a reminder `network.follow_up_days` (7) out, and due ones move to the
  top. You send every message yourself. Notes are kept when you re-import your connections, and stay
  until you press **Remove**, even after `network remove`.
- Below that are the companies with open jobs, and the ones that aren't a job source yet, as ideas
  for new boards.

LinkedIn's API doesn't give personal apps your connection list, and scraping or automating
LinkedIn is against its terms (and the hard rules above). So this uses the copy of your data
LinkedIn gives every member:

1. On LinkedIn: **Settings → Data privacy → Get a copy of your data**, pick **Connections**, and
   request the archive. LinkedIn emails a download link, usually within about 10 minutes.
2. `python -m job_agent network import Connections.csv` (the owner defaults to "Me").
3. Someone else, like a parent, can export their own and send it to you if they choose:
   `python -m job_agent network import dads-Connections.csv --owner "Dad"`. Jobs then say "via Dad".

Re-importing replaces that owner's earlier import; `network list` and `network remove --owner Dad`
manage them. Only names, companies, positions, profile URLs and connect dates are kept, in the local
SQLite database; email addresses are dropped, and `*Connections*.csv` is gitignored. Companies match
after ignoring case, punctuation, "The" and endings like Inc/LLC/Corp; when the names really differ
(TSYS and Global Payments), add a group to [`config/company_aliases.yaml`](config/company_aliases.yaml).
No network or LLM calls.

## Scheduling (macOS, optional)

Two [launchd](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/Introduction.html)
LaunchAgents, instead of leaving a terminal running:

```bash
python -m job_agent schedule install              # twice-daily discover -> score -> tailor
python -m job_agent schedule run-now              # fire it once right now to test the install
python -m job_agent schedule status               # loaded? last exit code? paths still match?
python -m job_agent schedule uninstall

python -m job_agent schedule install-dashboard     # dashboard always reachable at :8000
python -m job_agent schedule uninstall-dashboard
```

Run these from the repo with the `.venv` active. `install` is safe to run again. If you move the repo
folder, both agents keep pointing at the old path and stop working, so re-run `install` and
`install-dashboard` from the new location; `schedule status` flags this as a path mismatch.

The scheduled run (times set in `config/settings.yaml`'s `schedule:` block, 7:30 AM / 6:00 PM by
default) does **discover → score → tailor**. Jobs that reach `TAILORED` wait for you in the
dashboard's review queue. It waits for internet on startup (retrying for up to
`internet_wait_minutes`) and skips cleanly — no job states touched — if it's still offline, or if a
manual `run --hours` is already in progress (both share one lock file, so they can never overlap).
It then sends one tiny prompt through the `claude` CLI as a health check (one retry after 15s, since
`claude` can be slow to start right after the Mac wakes) — if that still fails, it alerts via ntfy
("scheduled run failed: claude CLI not working (check login)") and stops before touching anything.
Logs to `logs/scheduled.log`; the dashboard agent logs to `logs/dashboard.log` (both rotated,
gitignored). Installing either writes a plist to `~/Library/LaunchAgents/` with this machine's
resolved `.venv` and `claude` CLI paths baked in — nothing machine-specific is committed to the repo.

Every scheduled run is recorded in the `scheduledrun` table (success, finished with errors, skipped,
or failed, plus discovered/scored/tailored counts), including runs that skipped or failed before
doing any work. Every dashboard page shows a small card in the bottom-right corner with the latest
result, and it turns red if a run failed, never finished, or a scheduled slot was missed (nothing
started within `internet_wait_minutes` + 60 minutes of it). Dismissing the card hides it until there
is a new result. The **Runs** page lists the full history.

To run right away without waiting for the next slot, press **Run now** on the Runs page (or on the
status card). It starts the same scheduled run through launchd, exactly like `schedule run-now`, or
starts `scheduled-run` directly if the agent isn't installed. It uses the same lock, so it never
overlaps another run: while one is going the button is disabled and the Runs page refreshes itself
every 15 seconds until it finishes.

### Source health

Every discover run also records one `sourcerun` row per board: jobs fetched, matched by the filters,
new, and any fetch error (or "stale" / "backing off"). The **Source health** page (`/sources`, linked
from Runs) and `python -m job_agent sources` list every board in `sources.yaml`, worst first. A board
is **dead** after 3 runs in a row that failed or fetched 0 jobs (USAJobs' keyword search and
Paylocity's small employers are exempt from the 0-jobs rule); one bad run is a warning. Workday, iCIMS, SuccessFactors, OneUSG, Paylocity and JazzHR count their full listing, not just title
matches, and the RSS feed counts every item, news included. Rows older than 60 days are pruned. No LLM calls.

## Tests

```bash
pytest
```

1293 tests, with no live network or LLM calls in the suite. External interactions (the Greenhouse,
Lever, Workday, and USAJobs APIs, the iCIMS and SuccessFactors sitemaps and posting pages, the OneUSG job search, the Paylocity board and posting pages, the McKenney's JazzHR pages, the GCSU RSS feed, the `claude` CLI) were
verified by hand during development and are then exercised in tests against saved fixtures or
mocks. The Ashby and SmartRecruiters fixtures are built from each vendor's published API docs and
still need a first live run to confirm, as do the Emory and Northside iCIMS portals (added before they could be checked by hand). See `tests/fixtures/` for the saved API responses.

## Generating the demo assets

The GIF above (and the stills in `docs/screenshots/`) are recorded from the real dashboard running on
made-up data, not a real job search:

```bash
playwright install chromium       # once; Playwright comes with the dev extra
python scripts/capture_demo.py    # seeds, serves and records; writes docs/demo.gif
```

To click around in the demo yourself, run `python scripts/demo_dashboard.py` and open
<http://127.0.0.1:8732>. Both start from a fresh database under `output/demo/` (gitignored, seeded by
`scripts/dev_seed.py`) and the example resume, so they never open your own `job_agent.db` or
`master_resume.yaml`. In the demo, **Run now** adds one made-up job after a few seconds instead of
starting a real run.

## Architecture

```
job_agent/
├── discover/   Greenhouse, Lever, Ashby, SmartRecruiters, Workday, iCIMS, SuccessFactors, OneUSG, Paylocity, JazzHR, USAJobs, Himalayas, RSS; same adapter interface — fetch, filter, dedupe, upsert
├── llm/        LLMClient interface + Claude Code CLI subprocess implementation
├── score.py    0-100 fit rating against the master resume
├── gaps.py     ranks certs/skills missing from out-of-reach rejections (no LLM calls)
├── network.py  imports LinkedIn Connections.csv exports, matches people to job companies
├── outreach.py who you've messaged, replies, referrals and follow-up dates
├── outside.py  applications made without job-agent, added by hand
├── outcomes.py what happened after applying: outcomes, follow-up nudges, the funnel
├── tailor/     tailored content, the no-fabrication validator, PDF rendering
├── dashboard/  FastAPI + Jinja2 approval queue, applications log, skill gaps, network, runs, source health
├── runner/     the autonomous discover->score->tailor loop
└── notify/     optional ntfy.sh push notifications
```

Full milestone-by-milestone history is in the commit log — each milestone (scaffold through this
README) landed as its own commit with passing tests.
