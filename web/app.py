"""FastAPI local web dashboard and JSON API for Job Hunter."""

from __future__ import annotations

from contextlib import asynccontextmanager
from functools import lru_cache
import logging
from pathlib import Path
import threading
from time import perf_counter
from typing import Annotated, Any, Literal

from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, StringConstraints
import yaml

from collectors.base import utc_now_iso
from core.company_quality import CompanyQuality
from core.database import VALID_STATUSES, Database
from core.resume_matcher import ResumeProfile, parse_resume
from run_pipeline import (
    DEFAULT_COMPANIES_PATH,
    DEFAULT_PREFERENCES_PATH,
    run_pipeline,
)

logger = logging.getLogger("job_hunter.web")

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES = Jinja2Templates(directory=str(WEB_DIR / "templates"))
MAX_RESUME_BYTES = 5 * 1024 * 1024


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Load workspace settings and initialize the database before serving requests."""
    load_dotenv(WEB_DIR.parent / ".env")
    db = _get_db()
    try:
        db.refresh_company_quality(CompanyQuality.from_config())
        yield
    finally:
        db.close()
        _get_db.cache_clear()


app = FastAPI(title="Personal Job Aggregator & Tracker", version="1.0.0", lifespan=lifespan)

_scan_lock = threading.Lock()
_scan_state: dict[str, Any] = {
    "is_running": False,
    "started_at": None,
    "finished_at": None,
    "last_error": None,
    "last_summary": None,
}


class StatusUpdateRequest(BaseModel):
    status: str = Field(..., description="One of: new, saved, applied, ignored")


class PreferencesUpdateRequest(BaseModel):
    preferences_yaml: str
    companies_yaml: str


class ResumeSkillsRequest(BaseModel):
    skills: list[Annotated[str, StringConstraints(max_length=80)]] = Field(max_length=512)


@lru_cache(maxsize=1)
def _get_db() -> Database:
    """Reuse the configured database handle across web requests."""
    return Database()


def _background_scan() -> None:
    """Run a dashboard-triggered scan and publish its status."""
    try:
        summary = run_pipeline(
            preferences_path=DEFAULT_PREFERENCES_PATH,
            companies_path=DEFAULT_COMPANIES_PATH,
            database=_get_db(),
        )
        with _scan_lock:
            _scan_state["last_summary"] = summary
            _scan_state["last_error"] = None
    except Exception as exc:
        logger.exception("Background pipeline scan failed")
        with _scan_lock:
            _scan_state["last_error"] = str(exc)
    finally:
        with _scan_lock:
            _scan_state["is_running"] = False
            _scan_state["finished_at"] = utc_now_iso()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(request, "index.html", {})


@app.get("/api/jobs")
def list_jobs(
    response: Response,
    tier: str = "primary",
    status: str = "all",
    source: str = "all",
    min_score: int = 0,
    search: str = "",
    limit: int = 500,
    top_companies_only: bool = False,
    sort: Literal["resume_score", "match_score", "newest"] | None = None,
    exp_bucket: Literal["all", "0-1", "1-2", "2-4", "unspecified"] = "all",
    location: str = "all",
) -> dict[str, Any]:
    """Return the requested jobs with counts and available filter options."""
    started = perf_counter()
    results = _get_db().get_job_feed(
        tier=tier,
        status=status,
        source=source,
        min_score=min_score,
        search=search,
        limit=limit,
        top_companies_only=top_companies_only,
        sort=sort,
        exp_bucket=exp_bucket,
        location=location,
    )
    response.headers["Server-Timing"] = f"db;dur={(perf_counter() - started) * 1000:.1f}"
    return results


def _resume_response(profile: ResumeProfile) -> dict[str, Any]:
    return {
        "filename": profile.filename,
        "uploaded_at": profile.uploaded_at,
        "extracted_skills": profile.extracted_skills,
        "role_tracks": profile.role_tracks,
        "estimated_yoe": profile.estimated_yoe,
    }


@app.post("/api/resume/upload")
def upload_resume(file: Annotated[UploadFile, File()]) -> dict[str, Any]:
    data = file.file.read(MAX_RESUME_BYTES + 1)
    if len(data) > MAX_RESUME_BYTES:
        raise HTTPException(status_code=413, detail="Resume files must be 5 MB or smaller.")
    filename = Path((file.filename or "").replace("\\", "/")).name
    try:
        profile = parse_resume(filename, data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    jobs_scored, preview = _get_db().save_resume_profile(profile)
    return {**_resume_response(profile), "jobs_scored": jobs_scored, "top_matches_preview": preview}


@app.get("/api/resume")
def get_resume() -> dict[str, Any] | None:
    profile = _get_db().get_active_resume_profile()
    return _resume_response(profile) if profile else None


@app.patch("/api/resume/skills")
def update_resume_skills(body: ResumeSkillsRequest, response: Response) -> dict[str, Any]:
    """Save the edited skills and report how long rescoring took."""
    started = perf_counter()
    result = _get_db().update_resume_skills(body.skills)
    if result is None:
        raise HTTPException(status_code=404, detail="Upload a resume before editing skills.")
    profile, jobs_scored, preview = result
    response.headers["Server-Timing"] = f"rescore;dur={(perf_counter() - started) * 1000:.1f}"
    return {**_resume_response(profile), "jobs_scored": jobs_scored, "top_matches_preview": preview}


@app.delete("/api/resume")
def clear_resume() -> dict[str, bool]:
    _get_db().clear_resume()
    return {"cleared": True}


@app.patch("/api/jobs/{job_hash}/status")
@app.post("/api/jobs/{job_hash}/status")
def update_job_status(job_hash: str, body: StatusUpdateRequest) -> dict[str, Any]:
    clean_status = body.status.strip().lower()
    if clean_status not in VALID_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status '{body.status}'. Must be one of {sorted(VALID_STATUSES)}.",
        )
    db = _get_db()
    updated = db.update_status(job_hash, clean_status)
    if not updated:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "ok": True,
        "job_hash": job_hash,
        "status": clean_status,
        "counts": db.get_status_counts(),
        "tier_counts": db.get_tier_counts(),
    }


@app.post("/api/jobs/{job_hash}/rescue")
def rescue_job(job_hash: str) -> dict[str, Any]:
    db = _get_db()
    rescued = db.rescue_job(job_hash)
    if not rescued:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "ok": True,
        "job_hash": job_hash,
        "status": "saved",
        "match_tier": "primary",
        "counts": db.get_status_counts(),
        "tier_counts": db.get_tier_counts(),
    }


@app.get("/api/metrics")
def get_metrics(response: Response) -> dict[str, Any]:
    """Return recent runs and the active scan state with a database timing."""
    started = perf_counter()
    metrics = _get_db().get_latest_run_summary()
    response.headers["Server-Timing"] = f"db;dur={(perf_counter() - started) * 1000:.1f}"
    with _scan_lock:
        scan_copy = dict(_scan_state)
    return {
        "scan": scan_copy,
        "latest_run": metrics["latest_run"],
        "recent_metrics": metrics["recent_metrics"],
    }


@app.get("/api/scan/status")
async def get_scan_status(response: Response) -> dict[str, Any]:
    """Read the latest scan state from RAM without querying Neon."""
    response.headers["Cache-Control"] = "no-store"
    with _scan_lock:
        return {key: _scan_state[key] for key in ("is_running", "started_at", "finished_at", "last_error")}


@app.post("/api/scan")
def trigger_scan() -> dict[str, Any]:
    """Start one background scan at a time and return its initial state."""
    with _scan_lock:
        if _scan_state["is_running"]:
            return {
                "started": False,
                "message": "A scan is already in progress.",
                "scan": dict(_scan_state),
            }
        _scan_state["is_running"] = True
        _scan_state["started_at"] = utc_now_iso()
        _scan_state["finished_at"] = None
        _scan_state["last_error"] = None
        scan = dict(_scan_state)

    thread = threading.Thread(target=_background_scan, daemon=True)
    thread.start()
    return {
        "started": True,
        "message": "Background scan started.",
        "scan": scan,
    }


@app.get("/api/preferences")
def get_preferences() -> dict[str, str]:
    prefs_text = DEFAULT_PREFERENCES_PATH.read_text(encoding="utf-8")
    companies_text = DEFAULT_COMPANIES_PATH.read_text(encoding="utf-8")
    return {
        "preferences_yaml": prefs_text,
        "companies_yaml": companies_text,
    }


@app.post("/api/preferences")
def save_preferences(body: PreferencesUpdateRequest) -> dict[str, Any]:
    try:
        parsed_prefs = yaml.safe_load(body.preferences_yaml)
        if not isinstance(parsed_prefs, dict):
            raise ValueError("preferences.yaml must parse to a YAML mapping.")
    except Exception as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid preferences.yaml: {exc}"
        ) from exc

    try:
        parsed_companies = yaml.safe_load(body.companies_yaml)
        if not isinstance(parsed_companies, dict):
            raise ValueError("companies.yaml must parse to a YAML mapping.")
    except Exception as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid companies.yaml: {exc}"
        ) from exc

    try:
        quality = CompanyQuality(parsed_prefs, parsed_companies)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (TypeError, AttributeError) as exc:
        raise HTTPException(status_code=400, detail="Check the company names and company lists in the configuration.") from exc
    DEFAULT_PREFERENCES_PATH.write_text(body.preferences_yaml, encoding="utf-8")
    DEFAULT_COMPANIES_PATH.write_text(body.companies_yaml, encoding="utf-8")
    _get_db().refresh_company_quality(quality)
    return {"saved": True, "message": "Configuration saved to disk."}
