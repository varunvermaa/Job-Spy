"""Ashby ATS public job board collector."""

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

logger = logging.getLogger(__name__)


class AshbyCollector(BaseCollector):
    """Fetches jobs from Ashby Posting API."""

    source_name = "ashby"
    API_URL = "https://api.ashbyhq.com/posting-api/job-board/{slug}"

    def collect(self, targets: list[dict[str, Any]], **kwargs: Any) -> CollectorResult:
        result = CollectorResult(source=self.source_name)
        for target in targets or []:
            slug = str(target.get("slug", "")).strip()
            company = str(target.get("name") or slug).strip()
            if not slug:
                continue

            url = self.API_URL.format(slug=slug)
            try:
                resp = requests.get(
                    url, headers=DEFAULT_HEADERS, timeout=DEFAULT_TIMEOUT
                )
                resp.raise_for_status()
                payload = resp.json()
            except Exception as exc:
                msg = f"ashby/{slug}: {exc}"
                logger.warning("Failed to fetch %s", msg)
                result.errors.append(msg)
                continue

            for item in payload.get("jobs", []):
                if item.get("isListed") is False:
                    continue
                title = (item.get("title") or "").strip()
                apply_url = (
                    item.get("jobUrl") or item.get("applyUrl") or ""
                ).strip()
                if not title or not apply_url:
                    continue

                locs: list[str] = []
                primary_loc = (item.get("location") or "").strip()
                if primary_loc:
                    locs.append(primary_loc)
                for sec in item.get("secondaryLocations") or []:
                    sec_loc = (sec.get("location") or "").strip()
                    if sec_loc and sec_loc not in locs:
                        locs.append(sec_loc)
                if item.get("isRemote") and not any("remote" in l.lower() for l in locs):
                    locs.append("Remote")
                location = ", ".join(locs) or "Unspecified"

                full_text = (item.get("descriptionPlain") or "").strip()
                if not full_text:
                    full_text = clean_html_to_text(item.get("descriptionHtml") or "")

                result.jobs.append(
                    Job(
                        title=title,
                        company=company,
                        location=location,
                        source=self.source_name,
                        apply_url=apply_url,
                        description_snippet=make_snippet(full_text),
                        full_description=full_text,
                        posted_at=item.get("publishedAt"),
                    )
                )

        return result
