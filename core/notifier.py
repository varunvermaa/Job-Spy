"""Optional Discord and Telegram webhook notifications for high-score jobs."""

from __future__ import annotations

import logging
import os
from typing import Any

import requests

from collectors.base import DEFAULT_TIMEOUT, Job

logger = logging.getLogger(__name__)


def _format_lines(jobs: list[Job]) -> list[str]:
    lines = []
    for job in jobs:
        skills = ", ".join(job.matched_skills[:6]) or "none"
        lines.append(
            f"• [{job.match_score}%] {job.title} @ {job.company} ({job.location})\n"
            f"  Skills: {skills}\n"
            f"  Apply: {job.apply_url}"
        )
    return lines


def notify_new_jobs(
    new_jobs: list[Job], preferences: dict[str, Any] | None = None
) -> bool:
    """Send Discord and/or Telegram alerts for newly saved high-score jobs."""
    if not new_jobs:
        return False

    notif_cfg = (preferences or {}).get("notifications") or {}
    min_score = int(notif_cfg.get("min_match_score", 40))
    max_items = int(notif_cfg.get("max_jobs_per_alert", 10))

    high_score = sorted(
        [j for j in new_jobs if j.match_score >= min_score],
        key=lambda j: j.match_score,
        reverse=True,
    )[:max_items]

    if not high_score:
        return False

    discord_url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if not discord_url and not (tg_token and tg_chat_id):
        return False

    header = f"🚀 {len(high_score)} new high-match tech job(s) found:"
    body = "\n\n".join(_format_lines(high_score))
    message = f"{header}\n\n{body}"

    sent = False
    if discord_url:
        try:
            resp = requests.post(
                discord_url,
                json={"content": message[:1950]},
                timeout=DEFAULT_TIMEOUT,
            )
            resp.raise_for_status()
            sent = True
        except Exception as exc:
            logger.warning("Discord notification failed: %s", exc)

    if tg_token and tg_chat_id:
        try:
            tg_url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
            resp = requests.post(
                tg_url,
                json={
                    "chat_id": tg_chat_id,
                    "text": message[:4000],
                    "disable_web_page_preview": True,
                },
                timeout=DEFAULT_TIMEOUT,
            )
            resp.raise_for_status()
            sent = True
        except Exception as exc:
            logger.warning("Telegram notification failed: %s", exc)

    return sent
