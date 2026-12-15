"""Classify employers using direct sources and configurable company names."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

ATS_SOURCES = {"greenhouse", "lever", "ashby", "workday", "smartrecruiters"}
COMPANY_TIERS = ("verified_top", "standard", "low_signal")
_CONFIG = Path(__file__).resolve().parents[1] / "config"

_LEGAL_SUFFIXES = {
    "co", "company", "corp", "corporation", "inc", "limited", "llc", "llp",
    "ltd", "plc", "private", "pvt", "gmbh", "ag", "india",
}


def _words(value: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", value.casefold()))


def _company_key(value: str) -> str:
    words = value.split()
    while len(words) > 1 and words[-1] in _LEGAL_SUFFIXES:
        words.pop()
    return " ".join(words)


class CompanyQuality:
    def __init__(
        self,
        preferences: Mapping[str, Any],
        ats_companies: Mapping[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        preferred = self._configured_names(preferences, "preferred_companies")
        blocked = self._configured_names(preferences, "blocked_companies")
        for source, companies in (ats_companies or {}).items():
            if source in ATS_SOURCES:
                preferred.extend(target.get("name", "") for target in companies or [])
        self.preferred = {_company_key(_words(name)) for name in preferred if name}
        self.blocked = tuple(f" {phrase} " for name in blocked if (phrase := _words(name)))

    @staticmethod
    def _configured_names(preferences: Mapping[str, Any], key: str) -> list[str]:
        names = preferences.get(key, [])
        if names is None:
            return []
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError(f"{key} must be a list of company names or phrases.")
        return list(names)

    @classmethod
    def from_config(cls) -> CompanyQuality:
        preferences = yaml.safe_load((_CONFIG / "preferences.yaml").read_text(encoding="utf-8"))
        companies = yaml.safe_load((_CONFIG / "companies.yaml").read_text(encoding="utf-8"))
        return cls(preferences or {}, companies or {})

    def classify(self, company: str, source: str) -> str:
        if source.strip().casefold() in ATS_SOURCES:
            return "verified_top"
        name = _words(company)
        if not name or name in {"unknown", "undisclosed", "n a", "na"}:
            return "low_signal"
        if _company_key(name) in self.preferred:
            return "verified_top"
        padded_name = f" {name} "
        if any(phrase in padded_name for phrase in self.blocked):
            return "low_signal"
        return "standard"
