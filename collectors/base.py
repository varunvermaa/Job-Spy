"""Common Job schema, collector interface, and normalization helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import hashlib
import html
import re
import unicodedata
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

DEFAULT_TIMEOUT = 15

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
}

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "gh_src",
    "lever-source",
    "ref",
    "source",
}


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class DateNormalizer:
    """Convert source dates to UTC calendar dates."""

    @staticmethod
    def to_iso_date(raw_value: str | int | float | None, *, as_of: str = "") -> str:
        """Normalize an absolute date or resolve a relative label as of a UTC date."""
        if raw_value is None or isinstance(raw_value, bool):
            return ""
        value = str(raw_value).strip()
        relative = re.fullmatch(r"(?:posted\s+)?(today|yesterday|(\d+)\+?\s+days?\s+ago)", value, re.I)
        try:
            if relative:
                days = int(relative[2]) if relative[2] else int(relative[1].lower() == "yesterday")
                reference = date.fromisoformat(as_of) if as_of else datetime.now(timezone.utc).date()
                return (reference - timedelta(days=days)).isoformat()
            if isinstance(raw_value, (int, float)) or re.fullmatch(r"-?\d{9,}", value):
                stamp = float(value)
                # Current epoch milliseconds have three more digits than epoch seconds.
                seconds = stamp / 1000 if abs(stamp) >= 1e11 else stamp
                return datetime.fromtimestamp(seconds, timezone.utc).date().isoformat()
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return (stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp).date().isoformat()
        except (ValueError, OverflowError, OSError):
            return ""


class LocationNormalizer:
    """Assign a canonical Indian hub to a source location."""

    _CITIES = {
        "bangalore": "Bengaluru", "bengaluru": "Bengaluru", "hyderabad": "Hyderabad",
        "pune": "Pune", "mumbai": "Mumbai", "thane": "Mumbai", "chennai": "Chennai",
        "gurgaon": "Delhi NCR", "gurugram": "Delhi NCR", "noida": "Delhi NCR",
        "delhi": "Delhi NCR", "ncr": "Delhi NCR",
    }
    _STATES = {"karnataka": "Bengaluru", "telangana": "Hyderabad", "tamil nadu": "Chennai"}
    _CODES = {"ka": "Bengaluru", "ts": "Hyderabad", "tg": "Hyderabad", "mh": "Mumbai",
              "hr": "Delhi NCR", "dl": "Delhi NCR", "up": "Delhi NCR", "tn": "Chennai"}

    @classmethod
    def extract_city(cls, raw_location: str) -> str:
        """Recognize remote work, city names, and state-level aliases."""
        text = unicodedata.normalize("NFKD", raw_location.lower()).encode("ascii", "ignore").decode()
        words = re.findall(r"[a-z]+", text)
        if not words or words == ["unspecified"]:
            return "Other"
        text = " ".join(words)
        if re.search(r"\b(?:remote|wfh|work from home)\b", text):
            return "Remote (India)"
        for word in words:
            if word in cls._CITIES:
                return cls._CITIES[word]
        if "india" in words:
            for word in words:
                if word in cls._CODES:
                    return cls._CODES[word]
        return next((city for state, city in cls._STATES.items() if re.search(rf"\b{state}\b", text)), "Other India")


def clean_html_to_text(raw_html: str | None) -> str:
    """Strip HTML tags and unescape entities into clean single-spaced text."""
    if not raw_html:
        return ""
    unescaped = html.unescape(raw_html)
    # Handle double-encoded HTML (common in Greenhouse content field)
    if "<" in unescaped and ">" in unescaped:
        unescaped = html.unescape(unescaped)
    stripped = _TAG_RE.sub(" ", unescaped)
    return _WS_RE.sub(" ", stripped).strip()


def make_snippet(text: str, max_len: int = 360) -> str:
    """Return a clean truncated description snippet."""
    cleaned = _WS_RE.sub(" ", (text or "")).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def normalize_url(url: str) -> str:
    """Normalize an apply URL by removing common tracking query parameters."""
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    filtered_qs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS
    ]
    clean_path = parsed.path.rstrip("/") or "/"
    normalized = parsed._replace(
        scheme=parsed.scheme.lower(),
        netloc=parsed.netloc.lower(),
        path=clean_path,
        query=urlencode(sorted(filtered_qs)),
        fragment="",
    )
    return urlunparse(normalized)


def compute_canonical_key(company: str, title: str) -> str:
    """Build normalized cross-source dedup key: lowercase(company)::lowercase(title)."""
    norm_company = _WS_RE.sub(" ", (company or "").strip().lower())
    norm_title = _WS_RE.sub(" ", (title or "").strip().lower())
    return f"{norm_company}::{norm_title}"


def compute_job_hash(
    apply_url: str,
    company: str,
    title: str,
    location: str,
) -> str:
    """Compute deterministic SHA-256 hash from normalized URL or job identity."""
    norm_url = normalize_url(apply_url)
    if norm_url:
        key = norm_url
    else:
        key = "|".join(
            [
                company.strip().lower(),
                title.strip().lower(),
                location.strip().lower(),
            ]
        )
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


@dataclass
class Job:
    """Normalized job representation shared across collectors, ranker, DB, and UI."""

    title: str
    company: str
    location: str
    source: str
    apply_url: str
    description_snippet: str = ""
    full_description: str = ""
    matched_skills: list[str] = field(default_factory=list)
    match_score: int = 0
    match_tier: str = "primary"
    tier_reason: str = ""
    canonical_key: str = ""
    status: str = "new"
    first_seen_at: str = field(default_factory=utc_now_iso)
    posted_at: str | int | float | None = None
    job_hash: str = ""
    min_yoe: int | None = None
    max_yoe: int | None = None
    location_city: str = field(init=False)

    def __post_init__(self) -> None:
        self.title = (self.title or "").strip()
        self.company = (self.company or "").strip()
        self.location = (self.location or "Unspecified").strip()
        self.location_city = LocationNormalizer.extract_city(self.location)
        self.posted_at = DateNormalizer.to_iso_date(self.posted_at) or None
        self.source = (self.source or "unknown").strip().lower()
        self.apply_url = (self.apply_url or "").strip()
        if not self.description_snippet and self.full_description:
            self.description_snippet = make_snippet(self.full_description)
        if not self.canonical_key:
            self.canonical_key = compute_canonical_key(self.company, self.title)
        if not self.job_hash:
            self.job_hash = compute_job_hash(
                self.apply_url, self.company, self.title, self.location
            )


@dataclass
class CollectorResult:
    """Result returned by a single collector run, including non-fatal errors."""

    source: str
    jobs: list[Job] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class BaseCollector(ABC):
    """Abstract base interface for all ATS and job-board collectors."""

    source_name: str = "base"

    @abstractmethod
    def collect(self, targets: list[dict[str, Any]], **kwargs: Any) -> CollectorResult:
        """Fetch raw normalized jobs from the configured targets."""
