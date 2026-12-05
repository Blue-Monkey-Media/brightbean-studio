"""A LinkedIn Page inbox stops asking after a refusal the next poll cannot fix.

The inbox polls every account every five minutes. A Page whose token lacks
``r_organization_social_feed`` got a 403 on the comments call each time, and in
the Development tier the posts lookup ran into the day limit (100 calls per
member) around eight in the morning UTC and answered 429 for the rest of the
day: 288 failing polls a day, every day.
"""

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache

from providers.exceptions import APIError, RateLimitError
from providers.linkedin import LinkedInProvider
from providers.linkedin_company import LinkedInCompanyProvider
from providers.linkedin_inbox_pause import poll, seconds_until_utc_midnight

DENIED = APIError(
    "LinkedIn (Company Page) API error 403",
    status_code=403,
    raw_response={
        "status": 403,
        "serviceErrorCode": 100,
        "code": "ACCESS_DENIED",
        "message": "Not enough permissions to access: partnerApiSocialActions.GET_ALL.20260401",
    },
)
DAY_LIMIT = RateLimitError(
    "Rate limit exceeded",
    raw_response={
        "status": 429,
        "serviceErrorCode": 101,
        "code": "TOO_MANY_REQUESTS",
        "message": "Resource level throttle APPLICATION_AND_MEMBER DAY limit for calls to this resource is reached.",
    },
)


@pytest.fixture(autouse=True)
def _empty_cache():
    cache.clear()
    yield
    cache.clear()


def _account(account_id="acc-1", token="token-abc"):
    return SimpleNamespace(
        id=account_id, account_platform_id="98765", oauth_access_token=token, platform="linkedin_company"
    )


class _Fetch:
    """Counts calls, and raises ``error`` while it is set."""

    def __init__(self, error=None):
        self.error = error
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.error:
            raise self.error
        return ["msg"]


def test_a_403_pauses_the_inbox_instead_of_asking_again_every_poll():
    account = _account()
    fetch = _Fetch(DENIED)

    assert poll(account, fetch) == []
    assert poll(account, fetch) == []
    assert poll(account, fetch) == []

    assert fetch.calls == 1


def test_the_pause_says_once_what_is_missing(caplog):
    account = _account()
    fetch = _Fetch(DENIED)

    with caplog.at_level(logging.WARNING, logger="providers.linkedin_inbox_pause"):
        poll(account, fetch)
        poll(account, fetch)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "r_organization_social_feed" in warnings[0]
    assert "partnerApiSocialActions" in warnings[0]
    assert "token-abc" not in warnings[0]


def test_a_new_token_polls_again_straight_away():
    """Reconnecting is the fix for a missing scope, and it brings a new token."""
    fetch = _Fetch(DENIED)
    poll(_account(token="old"), fetch)

    fetch.error = None
    assert poll(_account(token="new"), fetch) == ["msg"]
    assert fetch.calls == 2


def test_the_pause_is_per_account():
    fetch = _Fetch(DENIED)
    poll(_account("acc-1"), fetch)

    fetch.error = None
    assert poll(_account("acc-2"), fetch) == ["msg"]


def test_the_day_limit_pauses_until_midnight_utc():
    account = _account()
    fetch = _Fetch(DAY_LIMIT)

    with patch("providers.linkedin_inbox_pause.cache.set") as cache_set:
        assert poll(account, fetch) == []

    timeout = cache_set.call_args.kwargs["timeout"]
    assert 60 <= timeout <= 24 * 3600 + 60


def test_the_day_limit_is_not_asked_again_the_same_day():
    account = _account()
    fetch = _Fetch(DAY_LIMIT)

    poll(account, fetch)
    poll(account, fetch)

    assert fetch.calls == 1


def test_seconds_until_utc_midnight():
    assert seconds_until_utc_midnight(datetime(2026, 10, 15, 8, 16, tzinfo=UTC)) == 15 * 3600 + 44 * 60 + 60
    assert seconds_until_utc_midnight(datetime(2026, 10, 15, 23, 59, 30, tzinfo=UTC)) == 90


@pytest.mark.parametrize(
    "error",
    [
        RateLimitError("short throttle", raw_response={"status": 429, "message": "Too many requests per minute"}),
        APIError("server error", status_code=500, raw_response={}),
        APIError("bad request", status_code=400, raw_response={}),
    ],
)
def test_anything_else_is_raised_as_before(error):
    account = _account()
    fetch = _Fetch(error)

    with pytest.raises(type(error)):
        poll(account, fetch)
    with pytest.raises(type(error)):
        poll(account, fetch)

    assert fetch.calls == 2


def test_the_company_provider_goes_through_the_pause():
    provider = LinkedInCompanyProvider({})
    account = _account()

    with patch.object(LinkedInProvider, "_messages_for_author", side_effect=DENIED) as author_call:
        assert provider.get_messages("token-abc", None, account=account) == []
        assert provider.get_messages("token-abc", None, account=account) == []

    assert author_call.call_count == 1


def test_company_provider_asks_for_the_feed_scopes():
    """Without them the comments call is a 403 and the inbox only ever pauses.

    The app has both scopes in the developer portal (checked 4 December 2026);
    a scope the app lacks would make LinkedIn refuse the whole connect.
    """
    scopes = LinkedInCompanyProvider().required_scopes
    assert "r_organization_social_feed" in scopes
    assert "w_organization_social_feed" in scopes
