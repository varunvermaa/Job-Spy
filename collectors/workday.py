"""Workday ATS public CXS job endpoint collector."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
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


class WorkdayCollector(BaseCollector):
    """Fetches jobs from Workday /wday/cxs/{tenant}/{site}/jobs endpoint."""

    source_name = "workday"
    PAGE_SIZE = 20
    MAX_OFFSET = 100
    MAX_DETAIL_FETCHES = 60
    MAX_WORKERS = 6

    def collect(self, targets: list[dict[str, Any]], **kwargs: Any) -> CollectorResult:
        result = CollectorResult(source=self.source_name)
        valid_targets = [
            t for t in (targets or [])
            if t.get("tenant") and t.get("site") and t.get("host")
        ]
        if not valid_targets:
            return result

        preferences: dict[str, Any] = kwargs.get("preferences") or {}
        roles_include = [
            str(r).strip().lower() for r in (preferences.get("roles_include") or []) if r
        ]
        locations_hint = [
            str(loc).strip().lower()
            for loc in (preferences.get("locations") or kwargs.get("locations_hint") or [])
            if loc
        ]
        known_urls: set[str] = set(kwargs.get("known_urls") or ())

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
                )
                for target in valid_targets
            ]
            for fut in as_completed(futures):
                jobs, errors, skipped = fut.result()
                result.jobs.extend(jobs)
                result.errors.extend(errors)
                total_skipped += skipped

        if total_skipped:
            logger.info("workday: skipped %d already-seen jobs", total_skipped)
        return result

    def _collect_company(
        self,
        target: dict[str, Any],
        roles_include: list[str],
        locations_hint: list[str],
        known_urls: set[str],
    ) -> tuple[list[Job], list[str], int]:
        tenant = str(target.get("tenant", "")).strip()
        site = str(target.get("site", "")).strip()
        host = str(target.get("host", "")).strip().rstrip("/")
        company = str(target.get("name") or tenant).strip()
        search_text = str(target.get("search_text", "")).strip()

        base_url = host if host.startswith(("http://", "https://")) else f"https://{host}"
        jobs_url = f"{base_url}/wday/cxs/{tenant}/{site}/jobs"
        headers = {
            **DEFAULT_HEADERS,
            "Content-Type": "application/json",
            "Origin": base_url,
            "Referer": f"{base_url}/{site}",
        }

        jobs: list[Job] = []
        errors: list[str] = []
        skipped_known = 0
        raw_postings: list[dict[str, Any]] = []
        made_request = False

        with requests.Session() as session:
            session.headers.update(headers)
            try:
                for offset in range(0, self.MAX_OFFSET + 1, self.PAGE_SIZE):
                    if made_request:
                        time.sleep(_REQUEST_DELAY_SECONDS)
                    made_request = True
                    resp = session.post(
                        jobs_url,
                        json={
                            "appliedFacets": {},
                            "limit": self.PAGE_SIZE,
                            "offset": offset,
                            "searchText": search_text,
                        },
                        timeout=DEFAULT_TIMEOUT,
                    )
                    if resp.status_code == 429:
                        msg = f"workday/{tenant}/{site}: HTTP 429 rate limited"
                        logger.warning("%s; stopping company scan", msg)
                        errors.append(msg)
                        return jobs, errors, skipped_known
                    resp.raise_for_status()
                    data = resp.json()
                    batch = data.get("jobPostings") or []
                    if not batch:
                        break
                    raw_postings.extend(batch)
                    total = int(data.get("total") or 0)
                    if len(raw_postings) >= total or len(batch) < self.PAGE_SIZE:
                        break
            except Exception as exc:
                msg = f"workday/{tenant}/{site}: {exc}"
                logger.warning("Failed to fetch %s", msg)
                errors.append(msg)
                return jobs, errors, skipped_known

            candidates: list[tuple[bool, dict[str, Any]]] = []
            for item in raw_postings:
                title = (item.get("title") or "").strip()
                ext_path = (item.get("externalPath") or "").strip()
                if not title or not ext_path:
                    continue

                apply_url = f"{base_url}/en-US/{site}{ext_path}"
                if known_urls and normalize_url(apply_url) in known_urls:
                    skipped_known += 1
                    continue

                location = (item.get("locationsText") or "Unspecified").strip()
                loc_lower = location.lower()
                multi_location = "locations" in loc_lower
                path_hint = ext_path.lower()
                loc_relevant = (
                    not locations_hint
                    or multi_location
                    or is_location_eligible(location, locations_hint)
                    or any(hint in path_hint for hint in locations_hint)
                )
                if not loc_relevant:
                    continue

                title_lower = title.lower()
                if is_non_tech_role(title_lower):
                    continue
                if any(matches_exclude(title_lower, tok) for tok in _EXEC_TOKENS):
                    continue
                if not has_broad_tech_stem(title_lower):
                    continue

                candidates.append((matches_roles_include(title_lower, roles_include), item))

            candidates.sort(key=lambda c: c[0], reverse=True)

            detail_fetches = 0
            rate_limited = False
            for _, item in candidates:
                title = (item.get("title") or "").strip()
                ext_path = (item.get("externalPath") or "").strip()
                location = (item.get("locationsText") or "Unspecified").strip()
                apply_url = f"{base_url}/en-US/{site}{ext_path}"
                posted_at = item.get("postedOn")
                bullets = " ".join(str(b) for b in (item.get("bulletFields") or []) if b)

                full_text = bullets
                if not rate_limited and detail_fetches < self.MAX_DETAIL_FETCHES:
                    detail_fetches += 1
                    time.sleep(_REQUEST_DELAY_SECONDS)
                    detail_text, resolved_loc, hit_429 = self._fetch_detail(
                        session, base_url, tenant, site, ext_path
                    )
                    if hit_429:
                        msg = f"workday/{tenant}/{site}: HTTP 429 rate limited on detail fetch"
                        logger.warning("%s; skipping remaining details", msg)
                        errors.append(msg)
                        rate_limited = True
                    else:
                        if detail_text:
                            full_text = detail_text
                        if resolved_loc:
                            location = resolved_loc
                elif "locations" in location.lower() and ext_path.startswith("/job/"):
                    parts = ext_path.split("/")
                    if len(parts) >= 3 and parts[2]:
                        location = parts[2].replace("-", ", ")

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
        self,
        session: requests.Session,
        base_url: str,
        tenant: str,
        site: str,
        external_path: str,
    ) -> tuple[str, str, bool]:
        """Best-effort fetch of a Workday posting's full description and locations."""
        detail_url = f"{base_url}/wday/cxs/{tenant}/{site}{external_path}"
        try:
            resp = session.get(detail_url, timeout=DEFAULT_TIMEOUT)
            if resp.status_code == 429:
                return "", "", True
            resp.raise_for_status()
            info = resp.json().get("jobPostingInfo") or {}
            desc = clean_html_to_text(info.get("jobDescription") or "")
            locs: list[str] = []
            primary_loc = (info.get("location") or "").strip()
            if primary_loc:
                locs.append(primary_loc)
            for extra in info.get("additionalLocations") or []:
                extra_str = str(extra).strip()
                if extra_str and extra_str not in locs:
                    locs.append(extra_str)
            return desc, ", ".join(locs), False
        except Exception as exc:
            logger.debug("Workday detail fetch skipped (%s): %s", detail_url, exc)
            return "", "", False
