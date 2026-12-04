"""Pause a LinkedIn Company Page inbox after a refusal the next poll cannot fix.

New file (Blue Monkey Media fork), called with one line from
``LinkedInCompanyProvider.get_messages``. The inbox polls every connected
account every five minutes (``apps/inbox/tasks.py``) and remembers nothing of
the previous poll. For a LinkedIn Page that went wrong twice over, every day:

- ``GET /rest/socialActions/{post}/comments`` answers 403 ACCESS_DENIED when the
  token lacks ``r_organization_social_feed``. That does not pass by itself: the
  permission has to be on the app and in a new grant, and a new grant means a
  new token.
- In the Development tier of the Community Management API a member gets 100
  calls per resource per day (``APPLICATION_AND_MEMBER DAY limit``), counted
  until midnight UTC. Five-minute polling is 288 polls a day, so the posts
  lookup ran out around 08:15 UTC and answered 429 for the rest of the day.

So: after a 403 the inbox of that account stays quiet for as long as the token
stays the same, at most a day. After the day limit it waits for midnight UTC.
One warning per pause instead of one per poll. Everything else is raised as
before, so the inbox task logs it the way upstream does.

The pause lives in the Django cache. Without ``REDIS_URL`` that is the memory of
the worker process, so a restart costs one more refused call, nothing worse.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime, timedelta

from django.core.cache import cache

from .exceptions import APIError, RateLimitError

logger = logging.getLogger(__name__)

DENIED_PAUSE_SECONDS = 24 * 3600


def poll(account, fetch):
    """Return ``fetch()``, or ``[]`` while this account's inbox is paused."""
    key = _pause_key(account)
    if cache.get(key):
        return []
    try:
        return fetch()
    except RateLimitError as exc:
        if " DAY limit" not in _message(exc):
            raise
        seconds = exc.retry_after or seconds_until_utc_midnight()
        reason = "day limit reached (Development tier: 100 calls per member per day)"
    except APIError as exc:
        if exc.status_code != 403:
            raise
        seconds = DENIED_PAUSE_SECONDS
        reason = (
            f"403 {_message(exc)[:160]}. For comments the token needs r_organization_social_feed; "
            "reconnect once the app has that permission"
        )
    cache.set(key, True, timeout=seconds)
    logger.warning(
        "LinkedIn Company inbox paused for account %s for %d min: %s",
        getattr(account, "id", "?"),
        seconds // 60,
        reason,
    )
    return []


def seconds_until_utc_midnight(now: datetime | None = None) -> int:
    """Seconds to LinkedIn's daily reset, plus a minute of margin."""
    now = now or datetime.now(UTC)
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((midnight - now).total_seconds()) + 60


def _pause_key(account) -> str:
    # The token is part of the key, so reconnecting (a new token) lifts the
    # pause at once. Only a digest: the token itself never goes in the cache.
    token = getattr(account, "oauth_access_token", "") or ""
    digest = hashlib.sha256(token.encode()).hexdigest()[:16]
    return f"bmm:linkedin-inbox-pause:{getattr(account, 'id', '')}:{digest}"


def _message(exc) -> str:
    raw = getattr(exc, "raw_response", None)
    return str(raw.get("message", "")) if isinstance(raw, dict) else ""
