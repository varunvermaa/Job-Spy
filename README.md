# Job Hunter — Personal Job Aggregator & Application Tracker

A modular, preference-driven Python pipeline and dark-mode FastAPI dashboard that aggregates entry-level tech jobs from Greenhouse, Lever, Ashby, Workday, and job boards (`python-jobspy` for Indeed India & Naukri), deduplicates them in SQLite, scores them against your skills, and lets you track applications locally.

## Project Structure

```text
├── config/
│   ├── preferences.yaml      # Target roles, exclusions, locations, skills, JobSpy settings
│   └── companies.yaml        # Target companies grouped by ATS (Greenhouse, Lever, Ashby, Workday)
├── collectors/
│   ├── base.py               # Common Job dataclass, hashing, HTML cleanup, BaseCollector
│   ├── greenhouse.py         # Greenhouse Boards API collector
│   ├── lever.py              # Lever Postings API collector
│   ├── ashby.py              # Ashby Posting API collector
│   ├── workday.py            # Workday CXS JSON endpoint collector
│   └── jobspy_collector.py   # python-jobspy collector (Indeed India, Naukri, optional LinkedIn)
├── core/
│   ├── database.py           # SQLite schema, deduplication, status tracking, run_metrics
│   ├── filter_ranker.py      # Preference filtering + 0-100 skill-match scoring
│   └── notifier.py           # Optional Discord / Telegram alerts for high-score new jobs
├── web/
│   ├── app.py                # FastAPI dashboard + JSON API
│   └── templates/
│       └── index.html        # Dark-mode Tailwind + vanilla JS dashboard
├── run_pipeline.py           # CLI entry point: Extract -> Filter/Rank -> Store -> Notify
├── Dockerfile                # Containerized setup
├── .github/workflows/
│   └── daily_scan.yml        # Scheduled GitHub Actions workflow template
├── .env.example
└── requirements.txt
```

## Quick Start

1. **Create a virtual environment & install dependencies**

   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .venv\Scripts\Activate.ps1
   # Linux / macOS:
   # source .venv/bin/activate

   pip install -r requirements.txt
   ```

2. **Configure preferences & companies**
   - Edit `config/preferences.yaml` for target roles, exclusions, locations, skills, and JobSpy settings.
   - Edit `config/companies.yaml` to add or remove company boards (see inline comments for finding slugs).
   - Optionally copy `.env.example` to `.env` to add Discord/Telegram webhook credentials.

3. **Run the pipeline**

   ```bash
   python run_pipeline.py
   ```

4. **Launch the local web dashboard**

   ```bash
   uvicorn web.app:app --reload
   ```

   Open `http://127.0.0.1:8000` in your browser to filter jobs, open apply links, mark applications (`New`, `Saved`, `Applied`, `Ignored`), inspect run metrics, edit YAML configs in-browser, and trigger background scans.

## Docker

```bash
docker build -t job-hunter .
docker run -p 8000:8000 -v $(pwd)/jobs.db:/app/jobs.db job-hunter
```
