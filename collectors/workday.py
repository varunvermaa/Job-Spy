"""Workday ATS public CXS job endpoint collector."""

from __future__ import annotations

import logging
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
)
from core.filter_ranker import is_location_eligible, is_title_eligible

logger = logging.getLogger(__name__)


class WorkdayCollector(BaseCollector):
    """Fetches jobs from Workday /wday/cxs/{tenant}/{site}/jobs endpoint."""

    source_name = "workday"
    PAGE_SIZE = 20
    MAX_PAGES = 3
    MAX_DETAIL_FETCHES = 30

    def collect(self, targets: list[dict[str, Any]], **kwargs: Any) -> CollectorResult:
        result = CollectorResult(source=self.source_name)
        preferences: dict[str, Any] = kwargs.get("preferences") or {}
        roles_include = [
            str(r).strip().lower() for r in (preferences.get("roles_include") or []) if r
        ]
        roles_exclude = [
            str(r).strip().lower() for r in (preferences.get("roles_exclude") or []) if r
        ]
        locations_hint = [
            str(loc).strip().lower()
            for loc in (preferences.get("locations") or kwargs.get("locations_hint") or [])
            if loc
        ]

        for target in targets or []:
            tenant = str(target.get("tenant", "")).strip()
            site = str(target.get("site", "")).strip()
            host = str(target.get("host", "")).strip().rstrip("/")
            company = str(target.get("name") or tenant).strip()
            search_text = str(target.get("search_text", "")).strip()

            if not tenant or not site or not host:
                continue

            if not host.startswith(("http://", "https://")):
                base_url = f"https://{host}"
            else:
                base_url = host

            jobs_url = f"{base_url}/wday/cxs/{tenant}/{site}/jobs"
            headers = {
                **DEFAULT_HEADERS,
                "Content-Type": "application/json",
                "Origin": base_url,
                "Referer": f"{base_url}/{site}",
            }

            raw_postings: list[dict[str, Any]] = []
            try:
                for page in range(self.MAX_PAGES):
                    payload = {
                        "appliedFacets": {},
                        "limit": self.PAGE_SIZE,
                        "offset": page * self.PAGE_SIZE,
                        "searchText": search_text,
                    }
                    resp = requests.post(
                        jobs_url,
                        json=payload,
                        headers=headers,
                        timeout=DEFAULT_TIMEOUT,
                    )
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
                result.errors.append(msg)
                continue

            detail_fetches = 0
            for item in raw_postings:
                title = (item.get("title") or "").strip()
                ext_path = (item.get("externalPath") or "").strip()
                if not title or not ext_path:
                    continue

                location = (item.get("locationsText") or "Unspecified").strip()
                apply_url = f"{base_url}/en-US/{site}{ext_path}"
                posted_at = item.get("postedOn")
                bullets = " ".join(
                    str(b) for b in (item.get("bulletFields") or []) if b
                )

                full_text = bullets
                # Fetch full description & resolved locations for title/location-eligible candidates
                loc_lower = location.lower()
                multi_location = "locations" in loc_lower
                path_hint = ext_path.lower()
                title_ok = is_title_eligible(title, roles_include, roles_exclude)
                loc_relevant = (
                    not locations_hint
                    or multi_location
                    or is_location_eligible(location, locations_hint)
                    or any(hint in path_hint for hint in locations_hint)
                )
                if title_ok and loc_relevant and detail_fetches < self.MAX_DETAIL_FETCHES:
                    detail_fetches += 1
                    detail_text, resolved_loc = self._fetch_detail(
                        base_url, tenant, site, ext_path, headers
                    )
                    if detail_text:
                        full_text = detail_text
                    if resolved_loc:
                        location = resolved_loc
                elif multi_location and ext_path.startswith("/job/"):
                    # Fallback: extract city/country slug from /job/<Location-Slug>/...
                    parts = ext_path.split("/")
                    if len(parts) >= 3 and parts[2]:
                        location = parts[2].replace("-", ", ")

                result.jobs.append(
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

        return result

    def _fetch_detail(
        self,
        base_url: str,
        tenant: str,
        site: str,
        external_path: str,
        headers: dict[str, str],
    ) -> tuple[str, str]:
        """Best-effort fetch of a Workday posting's full description and locations."""
        detail_url = f"{base_url}/wday/cxs/{tenant}/{site}{external_path}"
        try:
            resp = requests.get(
                detail_url, headers=headers, timeout=DEFAULT_TIMEOUT
            )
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
            return desc, ", ".join(locs)
        except Exception as exc:
            logger.debug("Workday detail fetch skipped (%s): %s", detail_url, exc)
            return "", ""
