"""Lever ATS public postings collector."""

from __future__ import annotations

from datetime import datetime, timezone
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


def _ms_to_iso(ms_val: Any) -> str | None:
    """Convert epoch milliseconds from Lever into ISO-8601 UTC string."""
    if not isinstance(ms_val, (int, float)) or ms_val <= 0:
        return None
    return (
        datetime.fromtimestamp(ms_val / 1000.0, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
    )


class LeverCollector(BaseCollector):
    """Fetches postings from Lever Postings API v0."""

    source_name = "lever"
    API_URL = "https://api.lever.co/v0/postings/{slug}?mode=json"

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
                postings = resp.json()
                if not isinstance(postings, list):
                    raise ValueError("Expected JSON list from Lever postings API")
            except Exception as exc:
                msg = f"lever/{slug}: {exc}"
                logger.warning("Failed to fetch %s", msg)
                result.errors.append(msg)
                continue

            for item in postings:
                title = (item.get("text") or "").strip()
                apply_url = (
                    item.get("hostedUrl") or item.get("applyUrl") or ""
                ).strip()
                if not title or not apply_url:
                    continue

                categories = item.get("categories") or {}
                all_locs = categories.get("allLocations") or []
                location = (categories.get("location") or "").strip()
                if all_locs and not location:
                    location = ", ".join(str(loc) for loc in all_locs if loc)
                elif all_locs and location and len(all_locs) > 1:
                    location = ", ".join(str(loc) for loc in all_locs if loc)
                if not location:
                    location = "Unspecified"

                parts = [
                    item.get("descriptionPlain")
                    or clean_html_to_text(item.get("description") or "")
                ]
                for lst in item.get("lists") or []:
                    if isinstance(lst, dict):
                        parts.append(str(lst.get("text") or ""))
                        parts.append(clean_html_to_text(str(lst.get("content") or "")))
                parts.append(clean_html_to_text(item.get("additional") or ""))
                full_text = " ".join(p for p in parts if p).strip()

                result.jobs.append(
                    Job(
                        title=title,
                        company=company,
                        location=location,
                        source=self.source_name,
                        apply_url=apply_url,
                        description_snippet=make_snippet(full_text),
                        full_description=full_text,
                        posted_at=_ms_to_iso(item.get("createdAt")),
                    )
                )

        return result
