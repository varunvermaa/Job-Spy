# AGENTS.md — Job Hunter (`Job-Spy`)

## Project Overview
Personal India tech job aggregator, resume matcher, and application tracker (entry-level SDE, DevOps, DevSecOps).
- **Backend / ETL:** Python 3.11, FastAPI, Uvicorn, pure-Python `pg8000` (Neon PostgreSQL) with SQLite fallback (`jobs.db`), `pypdf`, `requests`, `python-jobspy`, Pandas 2.2.3, PyYAML.
- **Frontend:** Single-page dark-mode dashboard (`web/templates/index.html`) using Tailwind CDN + Vanilla JS.

## Repository Map (Read Only What You Need)
- `config/companies.yaml` — ATS company slugs/tenants across 5 platforms.
- `config/preferences.yaml` — target roles, hard/stretch exclusions, locations, company quality lists.
- `collectors/` — `base.py` (Job dataclass, normalizers, SHA-256 hash) + 6 collectors (`greenhouse`, `lever`, `ashby`, `smartrecruiters`, `workday`, `jobspy_collector`).
- `core/database.py` — dual Postgres (`pg8000` pooled over TLS) / SQLite persistence, schema migrations, canonical deduplication, run metrics.
- `core/filter_ranker.py` — 3-tier classifier (`primary`, `stretch`, `near_miss`, `dropped`), regex YoE extraction.
- `core/resume_matcher.py` — PDF/TXT extraction, canonical skill aliases, hybrid TF-IDF + skill scoring.
- `core/company_quality.py` — `verified_top` / `standard` / `low_signal` company tiering.
- `core/notifier.py` — Discord/Telegram webhooks.
- `web/app.py` & `web/templates/index.html` — FastAPI REST API and dashboard UI.
- `run_pipeline.py` — ETL orchestrator (`Extract -> Filter/Rank -> Store -> Notify`).
- `tests/` — offline mocked `unittest` suite (always uses SQLite, never hits live network/Neon).

## Critical Windows Environment Rules (NEVER Violate)
1. **Windows Smart App Control / Device Guard** blocks unsigned `.exe` wrappers in `.venv\Scripts\` (like `uvicorn.exe`) and native C/OpenSSL DLL wheels.
2. **Always invoke Python tools via module mode:**
   - Run dashboard: `.venv\Scripts\python.exe -m uvicorn web.app:app`
   - Dev reload (never bare `--reload`, it scans `.venv` and spikes CPU): `.venv\Scripts\python.exe -m uvicorn web.app:app --reload --reload-dir web --reload-dir core`
   - Run pipeline: `.venv\Scripts\python.exe run_pipeline.py`
   - Run tests: `.venv\Scripts\python.exe -m unittest discover -s tests -v`
   - Install packages: `.venv\Scripts\python.exe -m pip install <pkg>`
3. **Pure-Python dependencies ONLY.** Do NOT install `psycopg`, `psycopg[binary]`, `psycopg2`, `torch`, `sentence-transformers`, `pymupdf`, or upgrade `pandas` to 3.x.

## Code Quality & Enterprise Standards
- **Keep diffs small and auditable:** Avoid bloated boilerplate, unnecessary abstractions, or unrequested refactors. Target minimal, focused changes per task.
- **Modular OOP basics:** Single-responsibility classes and short, readable functions with clean separation between DB access, business logic, and API routes.
- **Cloud DB efficiency:** Neon runs in `ap-southeast-1` (~120ms RTT). Never execute N+1 queries or row-by-row `executemany()` loops against Postgres; use batched SQL (`VALUES` / `WHERE IN`), `autocommit=True` for reads, and pooled connections. Never poll DB-backed endpoints when idle.
- **Plain-English comments:** Add concise 1–2 line docstrings on new classes/methods and brief inline comments explaining *why* non-obvious logic exists.
- **Safety:** Always use parameterized SQL (`?` / `%s`). Never commit `.env` or `jobs.db`. Never drop existing user statuses (`applied`, `saved`, `ignored`) during migrations.

## Verification Checklist Before Finishing Any Task
1. Run `.venv\Scripts\python.exe -m unittest discover -s tests -v` and confirm all tests pass offline.
2. If `web/templates/index.html` was edited, verify inline JS syntax cleanly.
3. Report `git diff --stat` (exact lines added/removed per file) so changes can be audited quickly.