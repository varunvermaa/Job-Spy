"""FastAPI local web dashboard and JSON API for Job Hunter."""

from __future__ import annotations

import logging
from pathlib import Path
import threading
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
import yaml

from collectors.base import utc_now_iso
from core.database import DEFAULT_DB_PATH, VALID_STATUSES, Database
from run_pipeline import (
    DEFAULT_COMPANIES_PATH,
    DEFAULT_PREFERENCES_PATH,
    run_pipeline,
)

logger = logging.getLogger("job_hunter.web")

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES = Jinja2Templates(directory=str(WEB_DIR / "templates"))

app = FastAPI(title="Personal Job Aggregator & Tracker", version="1.0.0")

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


def _get_db() -> Database:
    return Database(DEFAULT_DB_PATH)


def _background_scan() -> None:
    try:
        summary = run_pipeline(
            preferences_path=DEFAULT_PREFERENCES_PATH,
            companies_path=DEFAULT_COMPANIES_PATH,
            db_path=DEFAULT_DB_PATH,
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
    tier: str = "primary",
    status: str = "all",
    source: str = "all",
    min_score: int = 0,
    search: str = "",
    limit: int = 500,
) -> dict[str, Any]:
    db = _get_db()
    jobs = db.query_jobs(
        tier=tier,
        status=status,
        source=source,
        min_score=min_score,
        search=search,
        limit=limit,
    )
    return {
        "jobs": jobs,
        "counts": db.get_status_counts(tier=tier),
        "tier_counts": db.get_tier_counts(),
        "sources": db.get_distinct_sources(),
    }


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
def get_metrics() -> dict[str, Any]:
    db = _get_db()
    metrics = db.get_latest_run_summary()
    with _scan_lock:
        scan_copy = dict(_scan_state)
    return {
        "scan": scan_copy,
        "latest_run": metrics["latest_run"],
        "recent_metrics": metrics["recent_metrics"],
    }


@app.post("/api/scan")
def trigger_scan() -> dict[str, Any]:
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

    thread = threading.Thread(target=_background_scan, daemon=True)
    thread.start()
    return {
        "started": True,
        "message": "Background scan started.",
        "scan": dict(_scan_state),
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

    DEFAULT_PREFERENCES_PATH.write_text(body.preferences_yaml, encoding="utf-8")
    DEFAULT_COMPANIES_PATH.write_text(body.companies_yaml, encoding="utf-8")
    return {"saved": True, "message": "Configuration saved to disk."}
