"""One login budget and token cache for every account on this Home Assistant.

50+ Mobiel answers too many password logins with a reCAPTCHA this client
cannot (and must not try to) solve. So password logins are a scarce resource
shared by all config entries *and* the config/reauth flow:

- tokens are persisted, and renewed with the refresh_token grant, so a restart
  or reload normally sends no password at all;
- password logins are serialized, spaced and capped;
- a reCAPTCHA demand stops all password logins for a growing period.

All of it survives a restart. Times are UTC epoch seconds. Token refreshes and
GraphQL calls are deliberately not limited, so accounts that still hold a token
keep working while logins are paused.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Protocol

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CAPTCHA_COOLDOWN,
    CAPTCHA_COOLDOWN_MAX,
    DOMAIN,
    LOGIN_MIN_GAP,
    LOGIN_WINDOWS,
)
from .errors import (
    Mobiel50PlusApiError,
    Mobiel50PlusCaptchaError,
    Mobiel50PlusLoginBlockedError,
    Mobiel50PlusRateLimitedError,
    Mobiel50PlusRefreshRejected,
)

Tokens = dict[str, str]
LoginFn = Callable[[], Awaitable[Tokens]]
RefreshFn = Callable[[str], Awaitable[Tokens]]

STORAGE_KEY = f"{DOMAIN}.auth"
STORAGE_VERSION = 1
DATA_KEY = f"{DOMAIN}_auth"


class AuthStore(Protocol):
    async def async_load(self) -> dict[str, Any] | None: ...

    async def async_save(self, data: dict[str, Any]) -> None: ...


def async_get_auth(hass: HomeAssistant) -> AuthManager:
    """The hass-wide manager. Synchronous, so concurrent setups share one."""
    if DATA_KEY not in hass.data:
        hass.data[DATA_KEY] = AuthManager(
            Store(hass, STORAGE_VERSION, STORAGE_KEY, private=True, atomic_writes=True)
        )
    return hass.data[DATA_KEY]


class AuthManager:
    """Owns the tokens, the login budget and the reCAPTCHA cooldown."""

    def __init__(self, store: AuthStore) -> None:
        self._store = store
        # Held across the network call: logins and refreshes are one at a time.
        self._lock = asyncio.Lock()
        self._data: dict[str, Any] | None = None

    async def _async_data(self) -> dict[str, Any]:
        """Load once. Only call while holding the lock."""
        if self._data is None:
            self._data = {
                "tokens": {},
                "logins": [],
                "cooldown_until": None,
                "captcha_strikes": 0,
                **(await self._store.async_load() or {}),
            }
        return self._data

    def access_token(self, username: str) -> str | None:
        """The cached access token, if any. Never logs in."""
        if self._data is None:
            return None
        return self._data["tokens"].get(username.lower(), {}).get("access_token")

    async def async_access_token(self, username: str, login: LoginFn) -> str:
        """The stored access token, logging in only if there is none."""
        async with self._lock:
            data = await self._async_data()
            if tokens := data["tokens"].get(username.lower()):
                return tokens["access_token"]
            return await self._async_login_locked(username, login)

    async def async_login(self, username: str, login: LoginFn) -> str:
        """A password login even if tokens exist (to validate a password)."""
        async with self._lock:
            await self._async_data()
            return await self._async_login_locked(username, login)

    async def async_renew(
        self, username: str, stale: str, refresh: RefreshFn, login: LoginFn
    ) -> str:
        """Replace an access token the API just rejected."""
        key = username.lower()
        async with self._lock:
            data = await self._async_data()
            tokens = data["tokens"].get(key)
            if tokens is None:
                # Discarded since the caller read them, e.g. the entry was
                # removed mid-poll. Logging in here would bring it back.
                raise Mobiel50PlusApiError("The login tokens were discarded")
            if tokens["access_token"] != stale:
                return tokens["access_token"]
            if tokens.get("refresh_token"):
                try:
                    new = await refresh(tokens["refresh_token"])
                except Mobiel50PlusRefreshRejected:
                    del data["tokens"][key]
                    await self._store.async_save(data)
                else:
                    # An answer without a new refresh token keeps the old one.
                    data["tokens"][key] = {**tokens, **new}
                    await self._store.async_save(data)
                    return new["access_token"]
            return await self._async_login_locked(username, login)

    async def async_forget(self, username: str) -> None:
        """Drop an account's tokens. The budget and cooldown stay."""
        async with self._lock:
            data = await self._async_data()
            if data["tokens"].pop(username.lower(), None) is not None:
                await self._store.async_save(data)

    async def _async_login_locked(self, username: str, login: LoginFn) -> str:
        data = self._data
        assert data is not None
        now = dt_util.utcnow().timestamp()
        before = (list(data["logins"]), data["cooldown_until"])
        try:
            self._check_allowed(data, now)
        except Mobiel50PlusLoginBlockedError:
            # Keep any clock correction, but don't rewrite on every retry.
            if before != (data["logins"], data["cooldown_until"]):
                await self._store.async_save(data)
            raise

        # Recorded before the request: a login that fails, hangs or is cut off
        # by a restart has still reached the portal.
        data["logins"].append(now)
        await self._store.async_save(data)

        try:
            tokens = await login()
        except Mobiel50PlusCaptchaError:
            data["captcha_strikes"] += 1
            cooldown = min(
                CAPTCHA_COOLDOWN * 2 ** min(data["captcha_strikes"] - 1, 10),
                CAPTCHA_COOLDOWN_MAX,
            )
            until = dt_util.utcnow().timestamp() + cooldown.total_seconds()
            data["cooldown_until"] = until
            await self._store.async_save(data)
            raise Mobiel50PlusCaptchaError(_as_datetime(until)) from None
        finally:
            # The password goes out up to a request timeout after the start:
            # space the next login from the end of this one.
            data["logins"][-1] = dt_util.utcnow().timestamp()
            await self._store.async_save(data)

        data["tokens"][username.lower()] = tokens
        data["captcha_strikes"] = 0
        data["cooldown_until"] = None
        await self._store.async_save(data)
        return tokens["access_token"]

    @staticmethod
    def _check_allowed(data: dict[str, Any], now: float) -> None:
        """Raise if no password login may be sent now."""
        # A clock that was ahead and got corrected must not block for ever.
        longest = max(window for window, _ in LOGIN_WINDOWS).total_seconds()
        data["logins"] = sorted(
            min(at, now) for at in data["logins"] if at > now - longest
        )
        if cooldown := data["cooldown_until"]:
            cooldown = min(cooldown, now + CAPTCHA_COOLDOWN_MAX.total_seconds())
            data["cooldown_until"] = cooldown
            if now < cooldown:
                raise Mobiel50PlusCaptchaError(_as_datetime(cooldown))

        logins = data["logins"]
        free_at = [logins[-1] + LOGIN_MIN_GAP.total_seconds()] if logins else []
        for window, limit in LOGIN_WINDOWS:
            seconds = window.total_seconds()
            recent = [at for at in logins if at > now - seconds]
            if len(recent) >= limit:
                free_at.append(recent[-limit] + seconds)
        if free_at and max(free_at) > now:
            raise Mobiel50PlusRateLimitedError(_as_datetime(max(free_at)))


def _as_datetime(timestamp: float) -> datetime:
    return dt_util.utc_from_timestamp(timestamp)
