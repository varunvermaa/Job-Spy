"""Greenhouse ATS public job board collector."""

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


class GreenhouseCollector(BaseCollector):
    """Fetches jobs from Greenhouse Boards API v1."""

    source_name = "greenhouse"
    API_URL = "https://api.greenhouse.io/v1/boards/{slug}/jobs?content=true"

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
                msg = f"greenhouse/{slug}: {exc}"
                logger.warning("Failed to fetch %s", msg)
                result.errors.append(msg)
                continue

            for item in payload.get("jobs", []):
                title = (item.get("title") or "").strip()
                apply_url = (item.get("absolute_url") or "").strip()
                if not title or not apply_url:
                    continue

                loc_obj = item.get("location") or {}
                location = (loc_obj.get("name") or "").strip()
                if not location:
                    offices = [
                        o.get("name", "").strip()
                        for o in (item.get("offices") or [])
                        if o.get("name")
                    ]
                    location = ", ".join(offices) or "Unspecified"

                full_text = clean_html_to_text(item.get("content") or "")
                posted_at = item.get("first_published") or item.get("updated_at")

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
