"""Login budget, token persistence and reCAPTCHA handling, end to end.

Everything here drives the real setup / config flow against a fake *portal*
session and counts what was POSTed: the thing promised is about requests that
reach 50+ Mobiel, so patching `async_login` would hide it.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

import aiohttp
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.mobiel50plus.const import CONF_PASSWORD, CONF_USERNAME, DOMAIN

from custom_components.mobiel50plus.errors import (
    Mobiel50PlusApiError,
    Mobiel50PlusCaptchaError,
    Mobiel50PlusRateLimitedError,
)

from .test_api import (
    GOOD_STATUS_PAYLOAD,
    USERNAME,
    FakeResponse,
    full_login_responses,
    make_auth,
    make_client,
)

STORE_KEY = "mobiel50plus.auth"
CAPTCHA_MESSAGE = "Vink de reCAPTCHA aan om je inloggegevens te verifiëren"


class FakePortal:
    """A stateful stand-in for mijn.50plusmobiel.nl."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.captcha_at: int | None = None  # verifyLogin step (1 or 2), or None
        self.captcha_body: dict = {"step": "recaptcha", "message": CAPTCHA_MESSAGE}
        self.refresh_response: FakeResponse | None = None
        self.valid_access: set[str] = set()
        self._serial = 0

    def _issue(self) -> dict:
        self._serial += 1
        access = f"access-{self._serial}"
        self.valid_access.add(access)
        return {"access_token": access, "refresh_token": f"refresh-{self._serial}"}

    def post(self, url: str, **kwargs) -> FakeResponse:
        path = url.removeprefix("https://mijn.50plusmobiel.nl")
        body = kwargs.get("json") or {}
        self.calls.append((path, body))
        if path == "/verifyLogin":
            step = 2 if body["password"] else 1
            if self.captcha_at == step:
                return FakeResponse(json_data=self.captcha_body)
            if step == 1:
                return FakeResponse(json_data={"step": "password"})
            return FakeResponse(json_data={"step": "login", **self._issue()})
        if path == "/oauth/token":
            return self.refresh_response or FakeResponse(json_data=self._issue())
        token = kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        if token not in self.valid_access:
            return FakeResponse(status=401)
        if body["operationName"] == "getCustomerName":
            return FakeResponse(json_data={"data": {"me": {"firstName": "Sam"}}})
        return FakeResponse(json_data=GOOD_STATUS_PAYLOAD)

    def count(self, path: str) -> int:
        return sum(1 for called, _ in self.calls if called == path)

    @property
    def logins(self) -> int:
        """Handshakes started (each begins with a password-less step 1)."""
        return sum(
            1 for path, body in self.calls if path == "/verifyLogin" and not body["password"]
        )

    @property
    def passwords(self) -> int:
        """Requests that carried a password."""
        return sum(
            1 for path, body in self.calls if path == "/verifyLogin" and body["password"]
        )


@pytest.fixture
def portal():
    fake = FakePortal()
    with (
        patch(
            "custom_components.mobiel50plus.async_get_clientsession",
            return_value=fake,
        ),
        patch(
            "custom_components.mobiel50plus.config_flow.async_get_clientsession",
            return_value=fake,
        ),
    ):
        yield fake


def _add_entry(hass: HomeAssistant, name: str, password: str = "hunter2") -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=name,
        unique_id=f"{name}@example.com",
        data={CONF_USERNAME: f"{name}@example.com", CONF_PASSWORD: password},
    )
    entry.add_to_hass(hass)
    return entry


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def _reauth_flows(hass: HomeAssistant) -> list:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"].get("source") == "reauth"
    ]


def _restart(hass: HomeAssistant) -> None:
    """Forget everything in memory, as a Home Assistant restart would."""
    hass.data.pop(f"{DOMAIN}_auth", None)


def _stored(hass_storage: dict) -> dict:
    return hass_storage[STORE_KEY]["data"]


async def test_three_entries_starting_together_log_in_one_at_a_time(
    hass: HomeAssistant, portal: FakePortal, freezer: FrozenDateTimeFactory
) -> None:
    entries = [_add_entry(hass, name) for name in ("sam", "alex", "robin")]

    await _setup(hass, entries[0])

    assert (portal.logins, portal.passwords) == (1, 1)
    states = sorted(entry.state.value for entry in entries)
    assert states == ["loaded", "setup_retry", "setup_retry"]

    for _ in range(12):
        await _advance(hass, freezer, timedelta(seconds=90))

    assert [entry.state for entry in entries] == [ConfigEntryState.LOADED] * 3
    assert (portal.logins, portal.passwords) == (3, 3)
    assert not _reauth_flows(hass)


async def test_restart_reuses_the_stored_token_without_a_password_login(
    hass: HomeAssistant, portal: FakePortal, hass_storage: dict
) -> None:
    entry = _add_entry(hass, "sam")
    await _setup(hass, entry)
    await hass.config_entries.async_unload(entry.entry_id)
    _restart(hass)
    portal.calls.clear()

    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert portal.count("/verifyLogin") == 0
    assert portal.count("/oauth/token") == 0


async def test_expired_access_token_is_refreshed_without_a_password_login(
    hass: HomeAssistant, portal: FakePortal, hass_storage: dict
) -> None:
    entry = _add_entry(hass, "sam")
    await _setup(hass, entry)
    await hass.config_entries.async_unload(entry.entry_id)
    _restart(hass)
    portal.calls.clear()
    portal.valid_access.clear()

    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert portal.count("/verifyLogin") == 0
    refreshes = [body for path, body in portal.calls if path == "/oauth/token"]
    assert refreshes == [
        {
            "grant_type": "refresh_token",
            "refresh_token": "refresh-1",
            "client_id": "e80df68638c3ba8264d0d762da442ee0",
        }
    ]
    # The portal rotates the refresh token; the new one must be on disk.
    assert _stored(hass_storage)["tokens"]["sam@example.com"] == {
        "access_token": "access-2",
        "refresh_token": "refresh-2",
    }


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(FakeResponse(status=500), id="server-error"),
        pytest.param(FakeResponse(status=429), id="too-many-requests"),
        pytest.param(FakeResponse(json_data={}), id="no-token-in-answer"),
        pytest.param(FakeResponse(raises=TimeoutError()), id="timeout"),
    ],
)
async def test_transient_refresh_failure_never_falls_back_to_the_password(
    hass: HomeAssistant, portal: FakePortal, hass_storage: dict, response: FakeResponse
) -> None:
    entry = _add_entry(hass, "sam")
    await _setup(hass, entry)
    await hass.config_entries.async_unload(entry.entry_id)
    portal.calls.clear()
    portal.valid_access.clear()
    portal.refresh_response = response

    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert portal.count("/verifyLogin") == 0
    assert _stored(hass_storage)["tokens"]["sam@example.com"]["refresh_token"] == "refresh-1"


async def test_rejected_refresh_token_falls_back_to_one_password_login(
    hass: HomeAssistant, portal: FakePortal, freezer: FrozenDateTimeFactory
) -> None:
    entry = _add_entry(hass, "sam")
    await _setup(hass, entry)
    await hass.config_entries.async_unload(entry.entry_id)
    await _advance(hass, freezer, timedelta(minutes=5))
    portal.calls.clear()
    portal.valid_access.clear()
    portal.refresh_response = FakeResponse(status=400, json_data={"error": "invalid_grant"})

    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert portal.logins == 1


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"step": "recaptcha"}, id="step-only"),
        pytest.param({"step": "recaptcha", "message": CAPTCHA_MESSAGE}, id="both"),
        pytest.param({"step": "password", "message": CAPTCHA_MESSAGE}, id="message-only"),
    ],
)
async def test_recaptcha_is_not_a_wrong_password(
    hass: HomeAssistant, portal: FakePortal, body: dict
) -> None:
    portal.captcha_at, portal.captcha_body = 2, body
    entry = _add_entry(hass, "sam")

    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not _reauth_flows(hass)
    assert "reCAPTCHA" in entry.reason


async def test_recaptcha_on_the_first_step_sends_no_password(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    portal.captcha_at = 1
    await _setup(hass, _add_entry(hass, "sam"))

    assert portal.count("/verifyLogin") == 1
    assert portal.calls[0][1]["password"] is None


async def test_cooldown_blocks_all_logins_survives_restart_and_grows(
    hass: HomeAssistant,
    portal: FakePortal,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict,
) -> None:
    portal.captcha_at = 2
    first = _add_entry(hass, "sam")
    await _setup(hass, first)
    assert portal.logins == 1

    # HA keeps retrying setup; a restart and a second account change nothing.
    for _ in range(5):
        await _advance(hass, freezer, timedelta(hours=1))
    await hass.config_entries.async_unload(first.entry_id)
    _restart(hass)
    await _setup(hass, _add_entry(hass, "alex"))
    await _setup(hass, first)
    assert portal.count("/verifyLogin") == 2

    # After 6 hours exactly one new attempt, and the next wait is 12 hours.
    await _advance(hass, freezer, timedelta(hours=1, minutes=5))
    assert portal.logins == 2
    for _ in range(11):
        await _advance(hass, freezer, timedelta(hours=1))
    assert portal.count("/verifyLogin") == 4

    # Once the portal is happy again, setup recovers by itself.
    portal.captcha_at = None
    await _advance(hass, freezer, timedelta(hours=1, minutes=5))
    for _ in range(3):
        await _advance(hass, freezer, timedelta(minutes=11))
    states = [e.state for e in hass.config_entries.async_entries(DOMAIN)]
    assert states == [ConfigEntryState.LOADED] * 2
    assert _stored(hass_storage)["captcha_strikes"] == 0


async def test_refresh_keeps_working_during_a_cooldown(
    hass: HomeAssistant, portal: FakePortal, freezer: FrozenDateTimeFactory
) -> None:
    healthy = _add_entry(hass, "sam")
    await _setup(hass, healthy)
    await hass.config_entries.async_unload(healthy.entry_id)
    await _advance(hass, freezer, timedelta(minutes=5))
    portal.captcha_at = 2
    await _setup(hass, _add_entry(hass, "alex"))
    portal.valid_access.clear()

    await _setup(hass, healthy)

    assert healthy.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(("gap", "allowed"), [(3, 4), (65, 10)])
async def test_hourly_and_daily_caps(
    hass: HomeAssistant,
    portal: FakePortal,
    freezer: FrozenDateTimeFactory,
    gap: int,
    allowed: int,
) -> None:
    attempts = 4 + 1 if gap == 3 else 10 + 1
    for number in range(attempts):
        result = await _user_flow(hass, f"user{number}@example.com")
        await _advance(hass, freezer, timedelta(minutes=gap))

    assert portal.logins == allowed
    assert result["errors"] == {"base": "rate_limited"}


async def test_a_clock_that_jumped_back_cannot_block_for_ever(
    hass: HomeAssistant, portal: FakePortal, hass_storage: dict
) -> None:
    year = 365 * 86400
    hass_storage[STORE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": STORE_KEY,
        "data": {
            "tokens": {},
            "logins": [4_000_000_000 + year],
            "cooldown_until": 4_000_000_000 + year,
            "captcha_strikes": 1,
        },
    }
    result = await _user_flow(hass, "sam@example.com")

    assert result["errors"] == {"base": "captcha_required"}
    assert _stored(hass_storage)["cooldown_until"] < 4_000_000_000


async def _user_flow(hass: HomeAssistant, username: str) -> dict:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(
        "custom_components.mobiel50plus.async_setup_entry", return_value=True
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_USERNAME: username, CONF_PASSWORD: "hunter2"}
        )
        await hass.async_block_till_done()
    return result


async def test_config_flow_shares_the_entries_limiter(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    await _setup(hass, _add_entry(hass, "sam"))
    portal.calls.clear()

    result = await _user_flow(hass, "alex@example.com")

    assert result["errors"] == {"base": "rate_limited"}
    assert result["description_placeholders"]["until"]
    assert portal.calls == []


async def test_config_flow_reports_recaptcha(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    portal.captcha_at = 2

    result = await _user_flow(hass, "sam@example.com")

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "captcha_required"}


async def test_adding_an_account_logs_in_once(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "sam@example.com", CONF_PASSWORD: "hunter2"}
    )
    await hass.async_block_till_done()

    assert result["result"].state is ConfigEntryState.LOADED
    assert result["title"] == "Sam"
    assert portal.logins == 1


async def test_reauth_and_reload_make_exactly_one_login(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    entry = _add_entry(hass, "sam", password="old")
    result = await entry.start_reauth_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "new"}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    assert entry.state is ConfigEntryState.LOADED
    assert (portal.logins, portal.passwords) == (1, 1)


async def test_removing_an_entry_drops_its_tokens_but_not_the_budget(
    hass: HomeAssistant, portal: FakePortal, hass_storage: dict
) -> None:
    entry = _add_entry(hass, "sam")
    await _setup(hass, entry)

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert _stored(hass_storage)["tokens"] == {}
    assert len(_stored(hass_storage)["logins"]) == 1


async def test_connection_error_during_login_still_counts(
    hass: HomeAssistant, portal: FakePortal, hass_storage: dict
) -> None:
    with patch.object(portal, "post", side_effect=aiohttp.ClientError("down")):
        await _setup(hass, _add_entry(hass, "sam"))

    assert len(_stored(hass_storage)["logins"]) == 1


# -- Overlapping operations ---------------------------------------------------


async def test_removal_while_a_poll_is_in_flight_sends_no_login() -> None:
    auth = make_auth()
    await auth.async_login("sam", _login)
    stale = auth.access_token("sam")
    await auth.async_forget("sam")  # removed while the 401 was on its way
    calls: list[str] = []

    async def login() -> dict:
        calls.append("login")
        return await _login()

    with pytest.raises(Mobiel50PlusApiError):
        await auth.async_renew("sam", stale, _no_refresh, login)

    assert calls == []
    assert auth.access_token("sam") is None


async def test_concurrent_logins_are_serialized() -> None:
    auth = make_auth()
    release = asyncio.Event()
    started: list[str] = []

    async def slow_login() -> dict:
        started.append("login")
        await release.wait()
        return await _login()

    tasks = [
        asyncio.ensure_future(auth.async_access_token(name, slow_login))
        for name in ("sam", "alex", "robin")
    ]
    await asyncio.sleep(0.01)
    assert started == ["login"]
    release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)

    assert started == ["login"]
    assert sum(isinstance(r, Mobiel50PlusRateLimitedError) for r in results) == 2


async def test_simultaneous_401s_refresh_once() -> None:
    auth = make_auth()
    await auth.async_login("sam", _login)
    refreshed: list[str] = []

    async def refresh(token: str) -> dict:
        refreshed.append(token)
        await asyncio.sleep(0.01)
        return {"access_token": "new", "refresh_token": "rotated"}

    results = await asyncio.gather(
        *(auth.async_renew("sam", "access", refresh, _login) for _ in range(2))
    )

    assert results == ["new", "new"]
    assert refreshed == ["refresh"]


async def test_the_gap_runs_from_when_a_login_finished(
    freezer: FrozenDateTimeFactory,
) -> None:
    auth = make_auth()

    async def slow_login() -> dict:
        freezer.tick(timedelta(seconds=60))
        return await _login()

    await auth.async_login("sam", slow_login)
    freezer.tick(timedelta(seconds=90))

    with pytest.raises(Mobiel50PlusRateLimitedError):
        await auth.async_login("alex", _login)


@pytest.mark.parametrize("status", [403, 429])
async def test_recaptcha_with_an_http_error_status_still_cools_down(status: int) -> None:
    client, _session = make_client(
        [FakeResponse(status=status, json_data={"step": "recaptcha"})]
    )

    with pytest.raises(Mobiel50PlusCaptchaError):
        await client.async_login()


@pytest.mark.parametrize(
    "answer",
    [
        {"access_token": "new", "refresh_token": {"error": "temporary"}},
        {"access_token": ["new"]},
    ],
)
async def test_malformed_refresh_answer_keeps_the_old_tokens(answer: dict) -> None:
    client, _session = make_client(
        [
            *full_login_responses(),
            FakeResponse(status=401),
            FakeResponse(json_data=answer),
        ]
    )
    with pytest.raises(Mobiel50PlusApiError):
        await client.async_get_status()

    assert client._auth.access_token(USERNAME) == "tok-123"


async def _login() -> dict:
    return {"access_token": "access", "refresh_token": "refresh"}


async def _no_refresh(token: str) -> dict:
    raise AssertionError("no refresh expected")


async def test_a_rejected_refresh_is_logged_without_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _session = make_client(
        [
            *full_login_responses(),
            FakeResponse(status=401),
            FakeResponse(
                status=400,
                json_data={"error": "unauthorized_client", "hint": "refresh-1"},
            ),
        ]
    )
    # The password login that follows is inside the minimum gap.
    with pytest.raises(Mobiel50PlusRateLimitedError):
        await client.async_get_status()

    assert "HTTP 400, error: unauthorized_client" in caplog.text
    for secret in ("refresh-1", "tok-123", USERNAME):
        assert secret not in caplog.text
