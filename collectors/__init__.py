"""Collectors package exporting all ATS and job-board collectors."""

from collectors.ashby import AshbyCollector
from collectors.base import BaseCollector, CollectorResult, Job
from collectors.greenhouse import GreenhouseCollector
from collectors.jobspy_collector import JobSpyCollector
from collectors.lever import LeverCollector
from collectors.smartrecruiters import SmartRecruitersCollector
from collectors.workday import WorkdayCollector

__all__ = [
    "AshbyCollector",
    "BaseCollector",
    "CollectorResult",
    "GreenhouseCollector",
    "Job",
    "JobSpyCollector",
    "LeverCollector",
    "SmartRecruitersCollector",
    "WorkdayCollector",
]
