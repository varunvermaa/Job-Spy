"""SmartRecruiters public Posting API collector."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import re
import time
from typing import Any

import requests

from collectors.base import (
    DEFAULT_HEADERS,
    DEFAULT_TIMEOUT,
    BaseCollector,
    CollectorResult,
    Job,
    clean_html_to_text,
    make_snippet,
    normalize_url,
)
from core.filter_ranker import (
    has_broad_tech_stem,
    is_location_eligible,
    is_non_tech_role,
    matches_exclude,
    matches_roles_include,
)

logger = logging.getLogger(__name__)

_EXEC_TOKENS = ("director", "vp", "avp", "principal", "architect", "head of", "head")
_REQUEST_DELAY_SECONDS = 0.3
_SR_ID_RE = re.compile(r"jobs\.smartrecruiters\.com/[^/]+/(\d+)", re.IGNORECASE)


def _format_location(loc_obj: dict[str, Any] | None) -> str:
    """Format SmartRecruiters location object into a clean human-readable string."""
    if not isinstance(loc_obj, dict):
        return "Unspecified"
    parts: list[str] = []
    full_loc = (loc_obj.get("fullLocation") or "").strip()
    if full_loc:
        parts = [p.strip() for p in full_loc.split(",") if p.strip()]
    else:
        for key in ("city", "region", "country"):
            val = str(loc_obj.get(key) or "").strip()
            if val:
                parts.append(val)
        if loc_obj.get("country") == "in" and "India" not in parts:
            parts.append("India")

    text = ", ".join(parts) or "Unspecified"
    if loc_obj.get("remote") and "remote" not in text.lower():
        text = f"{text}, Remote"
    return text


class SmartRecruitersCollector(BaseCollector):
    """Fetches jobs from SmartRecruiters v1 public postings API."""

    source_name = "smartrecruiters"
    LIST_URL = "https://api.smartrecruiters.com/v1/companies/{slug}/postings"
    DETAIL_URL = "https://api.smartrecruiters.com/v1/companies/{slug}/postings/{posting_id}"
    PAGE_LIMIT = 100
    MAX_POSTINGS = 300
    MAX_DETAIL_FETCHES = 40
    MAX_WORKERS = 6

    def collect(self, targets: list[dict[str, Any]], **kwargs: Any) -> CollectorResult:
        result = CollectorResult(source=self.source_name)
        valid_targets = [t for t in (targets or []) if str(t.get("slug", "")).strip()]
        if not valid_targets:
            return result

        preferences: dict[str, Any] = kwargs.get("preferences") or {}
        locations_hint = [
            str(loc).strip().lower()
            for loc in (preferences.get("locations") or [])
            if loc
        ]
        roles_include = [
            str(r).strip().lower()
            for r in (preferences.get("roles_include") or [])
            if r
        ]
        known_urls: set[str] = set(kwargs.get("known_urls") or ())
        known_sr_ids = {
            m.group(1)
            for u in known_urls
            if (m := _SR_ID_RE.search(u))
        }

        total_skipped = 0
        workers = min(self.MAX_WORKERS, len(valid_targets))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    self._collect_company,
                    target,
                    roles_include,
                    locations_hint,
                    known_urls,
                    known_sr_ids,
                )
                for target in valid_targets
            ]
            for fut in as_completed(futures):
                jobs, errors, skipped = fut.result()
                result.jobs.extend(jobs)
                result.errors.extend(errors)
                total_skipped += skipped

        if total_skipped:
            logger.info("smartrecruiters: skipped %d already-seen jobs", total_skipped)
        return result

    def _collect_company(
        self,
        target: dict[str, Any],
        roles_include: list[str],
        locations_hint: list[str],
        known_urls: set[str],
        known_sr_ids: set[str],
    ) -> tuple[list[Job], list[str], int]:
        slug = str(target.get("slug", "")).strip()
        company = str(target.get("name") or slug).strip()
        jobs: list[Job] = []
        errors: list[str] = []
        skipped_known = 0
        raw_items: list[dict[str, Any]] = []
        made_request = False

        with requests.Session() as session:
            session.headers.update(DEFAULT_HEADERS)
            try:
                for offset in range(0, self.MAX_POSTINGS, self.PAGE_LIMIT):
                    if made_request:
                        time.sleep(_REQUEST_DELAY_SECONDS)
                    made_request = True
                    resp = session.get(
                        self.LIST_URL.format(slug=slug),
                        params={"limit": self.PAGE_LIMIT, "offset": offset},
                        timeout=DEFAULT_TIMEOUT,
                    )
                    if resp.status_code == 429:
                        msg = f"smartrecruiters/{slug}: HTTP 429 rate limited"
                        logger.warning("%s; stopping company scan", msg)
                        errors.append(msg)
                        return jobs, errors, skipped_known
                    resp.raise_for_status()
                    payload = resp.json()
                    batch = payload.get("content") or []
                    if not batch:
                        break
                    raw_items.extend(batch)
                    total_found = int(payload.get("totalFound") or 0)
                    if len(raw_items) >= total_found or len(batch) < self.PAGE_LIMIT:
                        break
            except Exception as exc:
                msg = f"smartrecruiters/{slug}: {exc}"
                logger.warning("Failed to fetch %s", msg)
                errors.append(msg)
                return jobs, errors, skipped_known

            candidates: list[tuple[bool, dict[str, Any], str]] = []
            for item in raw_items:
                title = (item.get("name") or "").strip()
                posting_id = str(item.get("id") or "").strip()
                if not title or not posting_id:
                    continue

                fallback_url = f"https://jobs.smartrecruiters.com/{slug}/{posting_id}"
                if posting_id in known_sr_ids or (
                    known_urls and normalize_url(fallback_url) in known_urls
                ):
                    skipped_known += 1
                    continue

                location = _format_location(item.get("location"))
                if locations_hint and not is_location_eligible(location, locations_hint):
                    continue

                title_lower = title.lower()
                if is_non_tech_role(title_lower):
                    continue
                if any(matches_exclude(title_lower, tok) for tok in _EXEC_TOKENS):
                    continue
                if not has_broad_tech_stem(title_lower):
                    continue

                candidates.append((matches_roles_include(title_lower, roles_include), item, location))

            candidates.sort(key=lambda c: c[0], reverse=True)
            detail_fetches = 0
            rate_limited = False

            for _, item, location in candidates:
                title = (item.get("name") or "").strip()
                posting_id = str(item.get("id") or "").strip()
                apply_url = f"https://jobs.smartrecruiters.com/{slug}/{posting_id}"
                posted_at = item.get("releasedDate")

                exp_label = ""
                exp_obj = item.get("experienceLevel")
                if isinstance(exp_obj, dict):
                    exp_label = str(exp_obj.get("label") or "").strip()

                full_text = exp_label
                if not rate_limited and detail_fetches < self.MAX_DETAIL_FETCHES:
                    detail_fetches += 1
                    time.sleep(_REQUEST_DELAY_SECONDS)
                    detail_text, detail_url, hit_429 = self._fetch_detail(
                        session, slug, posting_id
                    )
                    if hit_429:
                        msg = f"smartrecruiters/{slug}: HTTP 429 rate limited on detail fetch"
                        logger.warning("%s; skipping remaining details", msg)
                        errors.append(msg)
                        rate_limited = True
                    else:
                        if detail_text:
                            full_text = (
                                f"{exp_label}\n{detail_text}".strip()
                                if exp_label
                                else detail_text
                            )
                        if detail_url:
                            apply_url = detail_url

                jobs.append(
                    Job(
                        title=title,
                        company=company,
                        location=location,
                        source=self.source_name,
                        apply_url=apply_url,
                        description_snippet=make_snippet(full_text),
                        full_description=full_text,
                        posted_at=posted_at,
                    )
                )

        return jobs, errors, skipped_known

    def _fetch_detail(
        self, session: requests.Session, slug: str, posting_id: str
    ) -> tuple[str, str, bool]:
        """Fetch full SmartRecruiters jobAd sections and canonical apply URL."""
        url = self.DETAIL_URL.format(slug=slug, posting_id=posting_id)
        try:
            resp = session.get(url, timeout=DEFAULT_TIMEOUT)
            if resp.status_code == 429:
                return "", "", True
            resp.raise_for_status()
            data = resp.json()
            apply_url = (data.get("postingUrl") or data.get("applyUrl") or "").strip()
            sections = (data.get("jobAd") or {}).get("sections") or {}
            parts = []
            for key in ("jobDescription", "qualifications", "additionalInformation"):
                sec = sections.get(key)
                if isinstance(sec, dict) and sec.get("text"):
                    parts.append(clean_html_to_text(sec["text"]))
            return " ".join(p for p in parts if p).strip(), apply_url, False
        except Exception as exc:
            logger.debug("SmartRecruiters detail fetch skipped (%s/%s): %s", slug, posting_id, exc)
            return "", "", False
