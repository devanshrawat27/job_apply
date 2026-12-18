# JobPilot

An AI agent that finds fresh jobs across **X, LinkedIn, Naukri and Indeed**, filters
them against your profile, writes a post-specific reply/DM or routes an apply link,
and applies on Naukri/Indeed when you approve.

Multi-user: every account has its own profile, resumes, sessions, jobs and
outreach history.

## What it does

- Scans the X home feed and keyword searches, LinkedIn jobs and hiring posts,
  Naukri, and Indeed India.
- Drops duplicates, job-seeker posts, fakes, non-tech roles, senior roles and
  roles that need more experience than you have.
- Ranks matches with deterministic scoring plus LLM-assisted fit checks.
- Parses your resume (PDF/DOCX/TXT/MD), enriches it with public GitHub projects,
  and uses both in the outreach.
- Writes a reply and a DM for X posts, sends email applications when an address
  is available, and routes LinkedIn/Naukri/Indeed company-site jobs to **Apply
  links**.
- Runs Naukri and Indeed Quick Apply through a real Chrome session with a review
  popup, questionnaire handling and resume refresh. Anything unsure waits for
  one click.
- Tracks keyword performance by real replies and keeps the winners; dead
  keywords are retired.
- Background scheduler with per-source freshness windows, daily caps, cool-downs
  and human approval gates.

External apply-link jobs never get a reply or DM - they go to the **Apply links**
tab so you can apply yourself.

## Stack

- Backend: FastAPI, SQLAlchemy, Pydantic, JWT auth, encrypted credential storage.
- Agents: OpenAI-compatible LLM JSON calls (Gemini/OpenAI), browser ChatGPT
  fallback.
- Automation: Playwright, installed Chrome, CDP and persistent/session profiles.
- Frontend: Next.js, React, TypeScript, Tailwind CSS.
- Tests: 236 offline pytest tests.

## Setup

### Backend

```powershell
cd job_apply/backend
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Put the generated key in `.env` as `CREDENTIALS_ENCRYPTION_KEY`, set
`JWT_SECRET_KEY`, then start:

```powershell
uvicorn app.main:app --reload --port 8000
```

A model API key is optional. Add any OpenAI-compatible provider to `.env`:

```env
LLM_API_KEYS=key1,key2
LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
LLM_MODEL=gemini-flash-lite-latest
```

No key? Connect ChatGPT in Settings and the agent uses that browser session for
analysis and draft fallback.

### Executor

```powershell
cd job_apply/backend/executor
npm install
npx playwright install chromium
```

### Frontend

```powershell
cd job_apply/frontend
npm install
npm run dev
```

Open <http://localhost:3000>. Set `NEXT_PUBLIC_API_URL` if the API is not on
`http://localhost:8000`.

## First run

1. Sign up and upload a resume (PDF/DOCX/TXT). Fields stay editable.
2. Pick target roles and seniority.
3. Connect X, LinkedIn, Naukri and Indeed in the browser windows that open.
   Cookies are stored encrypted; passwords are never saved.
4. Press **Scan now** or leave the agent on its schedule.

Add a GitHub link on the profile and the agent pulls public repos, languages and
top projects automatically. Those details are used in messages but are not
shown in the UI.

## Tests

```powershell
cd job_apply/backend
.\.venv\Scripts\python.exe -m pytest tests -q
```

The suite is fully offline: no X, no job boards, no model provider.

## Notes

- Run a single Uvicorn worker. The scheduler uses a file lock so only one
  process scans and sends.
- The agent uses logged-in browser sessions, not the official job-board APIs.
  Keep volumes low.
- `.env`, the database, resumes and browser profiles are not committed.
