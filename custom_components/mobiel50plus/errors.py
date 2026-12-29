"""Exceptions shared by the API client and the auth manager."""
from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.util import dt as dt_util


class Mobiel50PlusAuthError(Exception):
    """Raised when the portal rejects the credentials."""


class Mobiel50PlusApiError(Exception):
    """Raised when the API returns an unexpected or unusable response."""


class Mobiel50PlusRefreshRejected(Exception):
    """The refresh token is no longer accepted."""


class Mobiel50PlusLoginBlockedError(Exception):
    """No password login may be sent for now. Not a wrong password."""

    translation_key: str

    def __init__(self, until: datetime | None = None) -> None:
        self.until = until
        super().__init__(f"{self.translation_key} until {self.until_text}")

    @property
    def until_text(self) -> str:
        """`until` in Home Assistant's timezone, rounded up to the minute."""
        if self.until is None:
            return "?"
        local = dt_util.as_local(self.until)
        if local.second or local.microsecond:
            local += timedelta(minutes=1)
        return local.strftime("%Y-%m-%d %H:%M")


class Mobiel50PlusCaptchaError(Mobiel50PlusLoginBlockedError):
    """The portal wants a reCAPTCHA, or did recently."""

    translation_key = "captcha_required"


class Mobiel50PlusRateLimitedError(Mobiel50PlusLoginBlockedError):
    """This integration's own login budget is used up."""

    translation_key = "rate_limited"
