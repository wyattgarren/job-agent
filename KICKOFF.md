# Job Agent: Kickoff Prompt for Claude Code

Paste this into Claude Code in Cursor's terminal, or save it in an empty project folder and tell Claude Code: "Read KICKOFF.md and follow it."

---

You're my senior engineer and pair programmer. We're building **job-agent**, a local app that finds jobs, tailors my resume to each one, fills out applications, and submits them **only after I approve**. I want to start it, go play a game, and come back to a queue of ready-to-approve applications.

## About me (use for defaults, don't hardcode)
- Wyatt Garren, BBA in MIS at Georgia College, graduating Dec 2026, available January 2027.
- Target roles: IT Technician, Network Admin, AI automation.
- This is a portfolio piece for GitHub, so the code, README, and commit history should be clean.
- **No paid API billing.** Don't use the Anthropic or OpenAI API. For LLM work, call Claude Code in headless mode (`claude -p "<prompt>" --output-format json`) as a subprocess, which runs on my existing subscription. Put it behind an `LLMClient` interface so I can swap in Ollama later.

## Hard rules (never break these)
1. **Never fabricate.** The tailored resume can only reorder, reword, or emphasize content from `data/master_resume.yaml`. No new skills, certs, titles, dates, or numbers. After every tailoring run, a validator compares the output with the master; if anything new shows up, reject it and retry once, then flag it for me.
2. **Nothing gets submitted without my approval.** Every application stops at a `PENDING_APPROVAL` state. Submitting requires me to click Approve, and the final submit click happens in a visible (headed) browser.
3. **No CAPTCHA solving or bot-detection workarounds.** If a page shows a CAPTCHA, login wall, or anything unexpected, mark the job `NEEDS_HUMAN` and move on.
4. **No LinkedIn or Indeed automation** (their terms ban it and my account could be banned). Start with public ATS boards: Greenhouse, Lever, and Ashby. They have public job JSON endpoints and simple forms.
5. Never store passwords in code. Secrets go in `.env`, and `.env` goes in `.gitignore` from the first commit.
6. Be polite to sites: rate-limit requests and set a real User-Agent.

## Stack
- Python 3.11+, FastAPI, SQLite (SQLModel), Playwright (Python), Jinja2 + HTMX for a simple dashboard, and WeasyPrint or docx templates for resume PDFs.
- APScheduler for the background loop.
- pytest for tests.
- Optional: ntfy.sh push notifications to my phone when items are ready for approval.

## Pipeline (each stage is its own module)
1. **Discover**: pull jobs from a list of Greenhouse/Lever/Ashby company boards in `config/sources.yaml`, filtered by keywords, location/remote, and entry-level. Dedupe by URL.
2. **Score**: have the LLM rate fit from 0 to 100 against my master resume, with a short reason. Skip anything below the threshold set in config.
3. **Tailor**: produce a tailored resume (PDF) and a short cover letter, run the no-fabrication validator, and save both to `output/<job_id>/`.
4. **Prefill**: Playwright opens the application, fills in the fields from my profile, uploads the files, takes screenshots, and **stops before submit**. Save the answers to any screening questions so I can review them.
5. **Approve**: the dashboard lists pending jobs with the score, a diff of the resume against the master, the cover letter, screenshots, and the screening answers. Buttons: Approve / Edit / Reject.
6. **Submit**: on approval, reopen the browser in headed mode, refill, and submit. Save a confirmation screenshot and mark the job `APPLIED`.

Job states: `DISCOVERED → SCORED → TAILORED → PENDING_APPROVAL → APPROVED → APPLIED`, plus `REJECTED`, `NEEDS_HUMAN`, and `FAILED`. Log every transition.

## Autonomous mode
`python -m job_agent run --hours 3` runs discover → score → tailor → prefill in a loop with backoff, resumes safely after a crash (state lives in SQLite), and ends with a summary: "X ready for approval, Y need you, Z failed."

## How we work
- **Start with a plan.** Before writing code, show me the folder structure, the data model, and a milestone list, then wait for my OK.
- Milestones in this order, each ending with passing tests and a git commit:
  - M1: scaffold, config, DB models, master resume YAML template
  - M2: discovery from a single Greenhouse board
  - M3: LLM client and scoring
  - M4: tailoring and the no-fabrication validator, with tests
  - M5: dashboard and approval queue
  - M6: Playwright prefill on one real Greenhouse form, stopping before submit
  - M7: approved submit flow
  - M8: autonomous run loop and notifications
  - M9: README with screenshots and a demo GIF for my portfolio
- Explain decisions briefly in plain language. I'm learning, so short "why" notes help.
- Ask me before installing anything big or doing anything that touches a real site.

Begin with the plan.
