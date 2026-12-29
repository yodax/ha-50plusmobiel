# 50+ Mobiel Home Assistant integration

Custom HA integration reporting 50PlusMobiel (Dutch MVNO) account status —
remaining data bundle (MB and %), bundle size, days/date until the bundle
refreshes, contract end date, minutes/SMS — for one or more personal
accounts. Distributed via HACS.

## Current state: full sensor set implemented, test-deployed and working

`custom_components/mobiel50plus/` has the full standard HA integration shape
(manifest, config flow, `DataUpdateCoordinator`, sensor platform), and
`api.py`'s `async_login()` / `async_get_status()` call the real
`mijn.50plusmobiel.nl` API (see "The real API" below) — verified working
end-to-end against a real account, both outside of HA and deployed on a real
HA instance. The integration ships an English source language
(`strings.json` / `translations/en.json`) plus a Dutch translation
(`translations/nl.json`) — entity names use `translation_key` +
`has_entity_name` so they follow the user's HA language setting rather than
being hardcoded in English.

### Why: the portal is a JS SPA, not scrapeable HTML

A plain HTTP GET to `mijn.50plusmobiel.nl` returns an empty HTML shell — all
content is rendered client-side. That rules out the "GET the page + BeautifulSoup"
scraping pattern some HACS integrations use, since there'd be nothing in the
raw response to parse.

Running a real headless browser (Playwright/Selenium) *inside* the HA
integration at runtime was also considered and rejected: HA's custom-component
`requirements:` mechanism pip-installs pure-Python packages into the running
container, it doesn't provision Chromium/browser binaries, and even if it
could, spinning up a browser per poll cycle is heavy for what should be a
lightweight periodic sensor poll.

**Conclusion: find the JSON API the SPA calls, and poll that directly** with
plain `aiohttp` — the same approach almost all "unofficial API" HACS
integrations use (log in once, get a session/token, hit JSON endpoints on an
interval).

### The real API

Captured via devtools (Playwright) against a real account and confirmed
against `api.py`'s live implementation:

- **Login (reworked 2026-07)**: the portal was reworked at some point after
  this integration was first written, retiring the old standalone
  `POST /token/login` endpoint entirely (it now 404s — this is what broke
  a live install, surfaced as `Error communicating with 50+ Mobiel: 404,
  ... url='https://mijn.50plusmobiel.nl/token/login'`). Re-diagnosed
  2026-07-24 via Playwright devtools against the live portal — initially
  only the *invalid*-credentials path was observed end-to-end, with the
  success path inferred from the SPA's own JS bundle. That inference was
  confirmed 2026-08-29 against a real account on a live HA instance (v0.2.1,
  dashboard cards showing real bundle data), so the full `verifyLogin` +
  `oauth/token` handshake below is now live-verified end-to-end, not just
  inferred. The SPA's `verifyLogin` two-step is no longer just a UI
  affordance; it's now load-bearing:
  1. `POST /verifyLogin`, body `{"username", "phoneNumber": null,
     "password": null, "step": null, "response": ""}` → response
     `{"step": "password"}` for a normal password-login account.
  2. `POST /verifyLogin` again, same shape but `"password": <password>,
     "step": "password"` → on success, response `{"step": "login"}`; on
     failure, `{"message": "Ongeldige inloggegevens", "step": "password"}`
     (confirmed live with a bogus account). Other `step` values seen in the
     SPA's JS (`"phone"`, `"recaptcha"`, `"redirect"`) mean an auth factor
     `api.py` doesn't implement is required — not expected for a normal
     personal account.
  3. **Re-reworked 2026-12-10:** the step-2 `"step": "login"` response now
     itself carries `{"access_token", "refresh_token"}` and `api.py` uses it
     directly. The old third call, `POST /oauth/token` with
     `grant_type: password`, now answers 400 `unauthorized_client` (verified
     live; the SPA bundle only uses `/oauth/token` for `refresh_token`
     grants). This is what broke logins that worked fine in the browser.
     Confirmed live 2026-12-10 against a real account (login + status).
  All calls are stateless — confirmed no cookies are set or required
  between them (checked via Playwright's cookie jar), so `api.py` can fire
  them back-to-back exactly as the SPA does, with no session/CSRF plumbing
  needed.
- **Refresh** (from the SPA bundle; live-verified 2026-12-29 on two accounts):
  `POST /oauth/token`, JSON `{grant_type: "refresh_token", refresh_token,
  client_id}`, returning a new `access_token` and `refresh_token`. The SPA
  refreshes only on a GraphQL 401, one at a time. **The access token lives 1
  hour** (`expires_in: 3600`), the same as the poll interval, so nearly every
  poll is a 401 followed by a refresh. The refresh token is opaque and its
  lifetime is unknown.
- **reCAPTCHA** (seen 2026-12-29): `verifyLogin` answers with a Dutch `message`
  ("Vink de reCAPTCHA aan ..."); the SPA shows the widget on `step:
  "recaptcha"`. What triggers it (account, IP, both) is unknown. Never try to
  solve or bypass it.
- **Status**: `POST https://mijn.50plusmobiel.nl/api/graphql`, header
  `Authorization: Bearer <access_token>`, GraphQL query
  `getCustomerForMsisdn` (see `api.py`'s `STATUS_QUERY`). Response shape:
  `data.me.subscriptionGroups[].msisdns[].balance` with fields
  `dataAvailable`/`dataAssigned` (remaining/total, in MB) and
  `voiceAvailable`/`smsAvailable` (minutes/SMS remaining — `null` on
  unlimited calling/SMS plans; treat `null` as "unlimited", not an error).
- **The GraphQL endpoint has introspection enabled** (`{__schema{...}}`
  works with just a valid bearer token, no special access needed) — used to
  find fields the SPA's own query doesn't request, confirmed by querying
  them live against a real account:
  - `Balance.dataPercentage` — remaining-data percentage, computed
    server-side (matched `dataAvailable/dataAssigned` on the probed
    account: 9433/12000 ≈ 79%). Used directly instead of computing it
    client-side.
  - `SubscriptionGroup.remainingBeforeBill` — integer days until the data
    bundle resets. Confirmed against the probed account: value `18`,
    `activeSubscriptionGroupBundle.startDate` day-of-month `3`, and
    today+18 days lands on day-of-month `3` — consistent with a monthly
    billing-cycle reset. `api.py` derives `bundle_refresh_date` as
    `date.today() + timedelta(days=remainingBeforeBill)` rather than
    exposing a separate API-provided date field (none was found).
  - `SubscriptionGroup.activeContract.endDate` — contract end date
    (`"YYYY-MM-DD"` string, no time component, unlike other date fields on
    this schema which are full ISO timestamps). Can be `null` if the
    account has no `activeContract` — treated as "unknown", not an error.
  - `SubscriptionGroup.nextRenewedSubscriptionDate` was also considered for
    "next bundle date" but came back `null` on the probed account
    (`canRenew: false`) — it appears to track *contract renewal*, not the
    monthly data reset, so `remainingBeforeBill` was used instead.
- The `verifyLogin` two-step **was** a pure UI affordance when this
  integration was first written (the old `/token/login` worked standalone,
  so `api.py` skipped `verifyLogin` entirely) — no longer true after the
  2026-07 portal rework, see "Login (reworked 2026-07)" above. The
  reCAPTCHA response slot in `verifyLogin`'s payload (`"response": ""`)
  still appears to be an unused affordance for normal accounts — sent
  empty in both live-confirmed calls above with no recaptcha challenge
  triggered.
- `getCustomerForMsisdn` was called with an explicit `selectedMsisdn`
  variable in the SPA (for accounts with multiple numbers/delegated
  access), but omitting that variable returns the account's own number(s)
  by default — one round-trip instead of two (`api.py` doesn't call the
  separate `msisdns` query the SPA also uses).

## Login budget and tokens (`auth.py`)

One `AuthManager` per Home Assistant (`hass.data["mobiel50plus_auth"]`), shared by
all entries and the config/reauth flow, persisted in the `mobiel50plus.auth`
Store: tokens keyed by lowercased username, login timestamps, captcha cooldown.
Rules that must survive refactoring:

- **Nothing else sends a password.** `async_get_account_first_name()` never logs in.
- A login is recorded *before* it is sent. Blocked calls raise (with the time),
  they never sleep, and do not count or escalate.
- Refresh and GraphQL are not limited; a transient refresh failure (timeout,
  5xx, 429, odd body) keeps the tokens and never falls back to the password.
  Only 400/401/`invalid_grant` does.
- The cooldown is global because the reCAPTCHA's scope is unknown.
- Limits (`const.py`): 2 min gap, 4/hour, 10/day; cooldown 6h doubling to 48h.
  Judgement calls, not portal facts.
- `tests/test_auth.py` counts POSTs against a fake portal through real setup;
  don't replace that with patching `async_login`. HA's setup retry backs off to
  10 minutes on the venv's HA (about 80 s at the 2026.3.0 floor), so tests
  advance in steps that large and blocked calls must not rewrite the store.
- `async_renew` never logs in for an account whose tokens have gone (removed
  mid-poll).
- Known gaps, accepted: HA's `Store` swallows write errors, so a full disk loses
  the budget across a restart; a config flow killed between validation and entry
  creation leaves that account's tokens in the private store.

## Cutting a release

HACS installs whatever the **latest GitHub release** points at, but the
version it displays — and the one HA logs at startup — comes from
`manifest.json` inside that archive, so the two must be bumped together.
There is no release workflow; releases are created by hand:

```bash
# 1. bump "version" in custom_components/mobiel50plus/manifest.json
# 2. commit + push to main (this runs Validate / hassfest / Test)
# 3. tag the release
gh release create vX.Y.Z --title "..." --notes "..."
```

Tag name is `v` + the exact manifest version. **Step 3 also triggers Validate
on the tag**, where the `manifest-version` job asserts exactly that. Skipping
the step-1 bump otherwise ships an archive whose reported version is wrong
forever — nothing in HACS or hassfest compares the two, and upstream
`sirkirby/unifi-network-rules` shipped every tagged archive one version behind
for exactly this reason (their #157). The job is **detective, not preventive**:
`gh release create` publishes the release and the tag in one step, so a red run
means delete the release *and* the tag, fix `manifest.json`, and re-cut. Watch
the tag's run, not just `main`'s.

## CI has no schedule (dropped 2026-11-29)
`validate.yml` and `hassfest.yml` run on push, pull_request (`validate.yml` also on manual
dispatch) only. The daily `schedule` trigger was removed: GitHub disables scheduled workflows
after 60 days without commits and mails a warning each time. The cost is that nothing
re-checks the repo against newer HACS/hassfest rules while it sits idle. So **on every push,
act on the result**: watch the runs (`gh run watch` / `gh run list`), and if HACS or hassfest
fails for a reason the diff did not cause, an upstream rule changed — fix it then. After a
long idle spell, trigger Validate manually (`gh workflow run validate.yml`) before
cutting a release; `hassfest.yml` has no `workflow_dispatch`, so push to run it.

## Design decisions

- **Domain name is `mobiel50plus`, not `50plusmobiel`** — HA integration
  domains are Python package names and can't start with a digit. Display
  name "50+ Mobiel" (set in `manifest.json`) is what actually shows in the UI.
- **Multi-account = multiple config entries.** No custom multi-account data
  model in code — HA's native pattern (add the same integration again with
  different credentials) covers tracking several accounts. `config_flow.py`
  sets `unique_id` to the lowercased username specifically so the same
  account can't be added twice, while different accounts can each get their
  own entry.
- **Entity names are translated, not hardcoded.** `sensor.py` sets
  `translation_key` per `SensorEntityDescription` and `has_entity_name =
  True` instead of a literal `name=`, with the actual strings living in
  `strings.json` (source/English) and `translations/{en,nl}.json`. This is
  the standard HA i18n pattern — it's what lets entity names follow the
  user's configured HA language instead of always showing English.
- **HACS custom repository install now works.** A tagged GitHub release
  exists and CI (HACS validation + hassfest) is green, so HACS can install
  this as a custom repository. Default-store inclusion (searchable in HACS
  without adding a custom repository URL first) is the remaining step — see
  README's "HACS registration" section.
- **Polling interval defaults to 1 hour** (`const.py`,
  `DEFAULT_SCAN_INTERVAL`, raised from 30 minutes in v0.3.0) — a conservative
  default for an unofficial, reverse-engineered API; tighten only if 50+
  Mobiel's portal turns out to tolerate more frequent polling without
  rate-limiting/blocking. An hour costs the README's low-data automation
  nothing: a monthly bundle takes weeks to drain, so the notification still
  fires within an hour of the threshold. All API
  requests also carry a 30s `aiohttp.ClientTimeout` (`api.py`'s
  `REQUEST_TIMEOUT`) so a stalled portal can't hang a poll cycle
  indefinitely, and `coordinator.py` catches `aiohttp.ClientError`/
  `asyncio.TimeoutError` as `UpdateFailed` rather than letting them surface
  as raw uncaught exceptions.
- **Config entry titles are never the username.** `config_flow.py`'s
  `account_title()` picks the account holder's first name
  (`Customer.firstName`, fetched once via `ACCOUNT_NAME_QUERY`), else the
  email's local part, else `DEFAULT_ACCOUNT_NAME`. HA slugifies the entry
  title into the device name and from there into every `entity_id` and
  friendly name, so the old `title=user_input[CONF_USERNAME]` put a real
  email address into `sensor.<address>_data_bundle_remaining` and into any
  dashboard YAML a user shares. `unique_id` is deliberately unchanged (still
  the lowercased username): it is invisible, and it is what stops the same
  account being added twice.
  - **`firstName` is the *contract holder's* name, not the login's.**
    Confirmed live: four accounts on one contract, four different login
    emails, all returning the same first name. So `account_title()`
    disambiguates a collision with an existing entry's title
    (case-insensitively) by appending the local part — `Robin (alex)` —
    because four entries all titled "Robin" would be worse than the address
    they replace.
  - **`async_get_account_first_name()` returns only the string.** The `me`
    query would hand back a whole `Customer` (`lastName`, `email`, `iban`,
    `invoiceAddress`, ...); `ACCOUNT_NAME_QUERY` asks for the one field and
    the method returns `str | None`, never raising — a display name is a
    nicety and must not block adding the integration.
  - **Existing entries are not renamed.** The reauth flow deliberately passes
    no `title=`. Entity IDs are fixed at creation, so an install predating
    v0.3.0 keeps its IDs, dashboards and automations; migrating them is a
    separate decision.
- **Dates come from HA's timezone, not the process's.** `api.py` derives
  `bundle_refresh_date` with `dt_util.now().date()`, not `date.today()`. The
  latter is the *container's* local date; it was correct only by the
  coincidence of the HA container's TZ matching HA's configured timezone. On
  a UTC container (the common case) with a European HA timezone it is a day
  early for part of every night, silently.
  `TestBundleRefreshDateTimezone` pins this with a frozen clock at 23:30 UTC
  and a deliberately mismatched process timezone.
- **Polling carries a stable per-install offset.** `coordinator.py`'s
  `poll_jitter()` hashes the config entry's `entry_id` with **`hashlib`, not
  the builtin `hash()`** (which is salted per process and would re-roll the
  offset on every HA restart while still reading as deterministic) and
  phase-shifts the *first* scheduled poll by 0–15 minutes; every later poll
  inherits the phase. Seeded from `entry_id` rather than `unique_id` so two
  HA instances tracking the same account still get different offsets, and so
  no email address enters the calculation. Implemented by lending the base
  class a longer `update_interval` for one `_schedule_refresh()` call rather
  than reimplementing HA's scheduling — `_schedule_refresh` and
  `_retry_after` are private API, so that override is the piece most likely
  to need attention on an HA upgrade — they are therefore read through
  `getattr`, so an HA version that renames or drops one degrades to "no
  offset" rather than raising. Verified against the HA in this repo's venv
  (2026.8.3); **not** verified against `hacs.json`'s 2026.3.0 floor. `test_schedule.py`'s
  `test_offset_is_stable_across_processes` is the only test that catches the
  `hash()` mistake; verified by swapping `hash()` back in, where it fails and
  every other test in the file still passes.
- **A leak gate runs on commit.** `.githooks/` (ported from the sibling
  `ha-trappers` repo, whose header documents three earlier versions that
  looked installed and guarded nothing) blocks RFC1918 addresses, JWTs,
  IBANs, homelab vocabulary, Dutch mobile numbers and email addresses in both
  the staged diff and the commit message. Identity-specific patterns load
  from outside the repo. It is **not** enabled by cloning — `git config
  core.hooksPath .githooks`. `.githooks/test-pre-commit.sh` (77 cases) must
  stay green; it caught two real holes in the phone-number patterns and one
  false positive on `icon@2x.png` while being written.
  - **Do not exempt file extensions from the email pattern.** The first
    version did, and its list contained `sh`, `md`, `py` and `zip` — every one
    of them also a real TLD, so any address on one of those was invisible to
    the gate. (Writing that sentence with a literal sample address in it is
    what the gate blocked on the first attempt at this commit; the worked
    examples live in `.githooks/test-pre-commit.sh`, which is exempt from the
    generic patterns precisely so it can contain them.)
    The exemption is anchored on the retina-density marker `@<digits>x`
    instead, which is the only filename shape that actually parses as an
    address here.
  - **Each gate names itself in its banner, and the harness asserts the
    specific one.** Two earlier markers were both too loose. `leak check:`
    also appears in the *success* path's "generic patterns only" warning, so
    any unrelated crash printing it satisfied `should_block()` with nothing
    detected. `leak check: BLOCKED` was narrower but *identical for both
    hooks*, so a staged-content assertion was equally satisfied by the
    commit-**message** gate firing on a fixture carrying the same string in
    both places — the secret never in the staged diff, the content scanner
    never matching, the test still green. The banner is now
    `leak check: BLOCKED (staged changes)` / `... (commit message)`, and the
    harness's last two cases reproduce that false pass in both directions and
    fail if it returns. Verified by collapsing the two scopes back to one
    string, which fails them and eight message cases. Raised by the
    `ha-trappers-build` session, which hit the same thing independently.
    Cases that expect an abort rather than a detection set `EXPECT_MARKER`.
- **v0.3.0 was reviewed by an independent model (codex) before release**, over
  the whole diff and explicitly including the verification method. It found
  six real defects that the author's own tests did not: the file-extension
  hole above, the loose harness marker, a 1-in-900 flaky offset test, missed
  and false-positive phone shapes, an offset consumed even when it was never
  applied (`pref_disable_polling`/`_retry_after`), and a `tzset()` teardown
  ordering bug. All six are fixed with regression tests. Worth repeating on
  the next substantial change — every one of them was in a place the author
  had already written a passing test.
- **GraphQL responses are validated before indexing.** `STATUS_QUERY` asks
  for fields the SPA's own query doesn't request (`dataPercentage`,
  `remainingBeforeBill`, `activeContract.endDate`) — exactly the surface
  most likely to move if the vendor renames/removes a field. A renamed
  field, or an account with no subscription group/msisdn, answers with
  HTTP 200 and either a GraphQL `errors` array or a data shape that doesn't
  match what `api.py` expects. `async_get_status()` checks
  `payload.get("errors")` and catches `KeyError`/`TypeError`/`IndexError`
  around the response indexing, raising `Mobiel50PlusApiError` (mapped to
  `UpdateFailed` in `coordinator.py`) instead of letting a raw `TypeError`
  reach the log.
- **Bad credentials trigger HA's reauth flow instead of stranding the
  entry.** `coordinator.py` raises `ConfigEntryAuthFailed` (not
  `UpdateFailed`) specifically on `Mobiel50PlusAuthError` — a rejected
  password, from `verifyLogin`'s `message` field (a reCAPTCHA demand is *not*
  one) — so HA surfaces a reauth notification rather than leaving all
  sensors silently unavailable forever. `config_flow.py` implements
  `async_step_reauth`/`async_step_reauth_confirm` to collect the new
  password (within the login budget, see "Login budget and tokens") and update the existing config entry in place. The "account
  needs an auth factor this client doesn't support" case from
  `async_login()` and the post-reauth GraphQL-still-401 case in
  `async_get_status()` deliberately raise `Mobiel50PlusApiError` instead
  (→ `UpdateFailed`) — re-entering the same password can't fix either one,
  so routing them through reauth would just be a dead end that re-shows
  "invalid username or password" for a problem that isn't that.
- **Icon is an original mark, not 50+ Mobiel's logo.**
  `custom_components/mobiel50plus/brand/icon.svg` (+ rasterized
  `icon.png`/`icon@2x.png`/`logo.png`/`logo@2x.png`) is a phone/signal/
  data-gauge glyph in a muted burnt-amber deliberately shifted away from
  50+ Mobiel's actual brand orange (`#EE7C00`, confirmed from their public
  marketing site's CSS) — evokes "mobile account monitoring" without
  copying their actual logo, so it reads as related-but-distinct/unofficial.
- **Icon lives in `custom_components/mobiel50plus/brand/`, not a
  `home-assistant/brands` PR.** A custom integration shipping its own
  top-level `brand/` folder (singular, inside the integration package) with
  `icon.png`/`icon@2x.png`/`logo.png`/`logo@2x.png` gets served directly by
  HA's own `/api/brands/integration/` endpoint on recent HA versions
  (`homeassistant/components/brands/__init__.py`'s
  `_serve_from_custom_integration`, gated on `Integration.has_branding` in
  `loader.py`) — no CDN fetch, no `home-assistant/brands` PR needed. If a
  future HA version changes this, a `home-assistant/brands` submission is
  the fallback path, but isn't needed now. Because that endpoint is only
  present on HA 2026.3.0+, `hacs.json`'s `homeassistant` floor is set to
  `2026.3.0` — anything lower would install fine but silently show no icon,
  contradicting the README.
- **`api.py` is tested with a hand-rolled fake `aiohttp.ClientSession`, not
  `aioresponses`.** Tried `aioresponses` first (the usual choice for mocking
  aiohttp) — as of 0.7.9 it's incompatible with the aiohttp version Home
  Assistant itself pins (`ClientResponse.__init__()` in that aiohttp gained
  a required `stream_writer` kwarg aioresponses doesn't pass), so every test
  using it fails with a `TypeError` unrelated to the code under test.
  `tests/test_api.py`'s `FakeSession`/`FakeResponse` fake only the two
  things `api.py` actually touches (`.post()` as an async context manager,
  `.status`/`.json()`/`.raise_for_status()` on the result), sidestepping
  that version coupling entirely. `tests/test_coordinator.py` and
  `tests/test_config_flow.py` instead use
  [`pytest-homeassistant-custom-component`](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component)'s
  real (in-memory) `hass` fixture — that's the standard way to test a
  config flow/coordinator against actual HA behavior (e.g. confirming
  `ConfigEntryAuthFailed` really starts a reauth flow), and needs
  `custom_components.mobiel50plus.config_flow` imported before the test so
  `Mobiel50PlusConfigFlow` is registered in HA's `HANDLERS` — otherwise
  `async_start_reauth_if_available()` silently no-ops.

## Development notes

This integration was developed with AI assistance and has been tested and
confirmed working end-to-end by a human, against a real 50+ Mobiel account
and a real Home Assistant instance. Deploy/test tooling tied to any specific
person's own infrastructure is intentionally kept out of this repository.
