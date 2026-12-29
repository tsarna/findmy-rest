# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.5.7] - 2026-12-29

0.5.4 taught the failure classifier to see through pyicloud's relabelling when a
**5xx** sat underneath it. Apple also refuses transiently with a **400** carrying a
service error code in the body, which that rule cannot see.

### Fixed

- **A `-900007` refusal no longer costs six hours.** On 2026-12-29 at 07:28 the fmip
  backend was refused at `signin/init` with HTTP 400 and service error `-900007`.
  pyicloud reported it as `PyiCloudFailedLoginException`, the 5xx test did not
  apply, and the 6h cap was armed -- yet the very same saved session signed in
  normally at 13:32. The backend was down for six hours for a condition that cleared
  by itself.

  `-900007` is now on a short allowlist of Apple service error codes treated as
  transient, read **structurally** out of the response body's documented
  `serviceErrors` envelope rather than parsed from the exception's message -- the
  same discipline that keeps FindMy.py's text-only `"GSA request: 503"` an auth
  failure where it belongs. `signin/init` carries only the username, so a refusal
  there cannot be a verdict on a password that has not been offered yet.

  Deliberately an allowlist and not a rule about 4xx: an unrecognised 400 is still
  Apple saying no, and excusing the whole class would give a genuinely rejected
  credential an endless retry loop.

- **`/health` now names the service error code.** `last_error` read
  `PyiCloudFailedLoginException ... (via PyiCloudAPIResponseException 400)`, which
  does not say *which* refusal it was. It now appends the code, e.g.
  `[-900007]`. Keeping the discriminator out of `/health` is what sent the
  2026-12-29 diagnosis to the pod log and nowhere else -- the same mistake 0.5.4's
  `describe()` was written to fix.

## [0.5.6] - 2026-12-21

A follow-up to 0.5.5, found the same evening when a verification code arrived
beside a perfectly healthy `/health`.

### Fixed

- **Building a client no longer costs a second, invisible sign-in.**
  `PyiCloudService.__init__` defaults to `authenticate=True` and signs in before
  `__init__` returns. `_connect()` left that on, so creating a client cost one full
  `accountLogin` and the hourly gate cost another a moment later -- two against
  Apple's budget where one was intended. Harmless while 0.5.5's predecessor signed
  in on every fetch and this was lost in the noise; a large share of the budget once
  renewals became hourly.

  It was also silent. `authenticate()` catches `PyiCloud2FARequiredException` and
  only sets `_requires_mfa`, so when Apple answered the second sign-in with
  `hsaTrustedBrowser: false` the fetch still succeeded off the webservices map the
  first login had established. `/health` read `auth_required: false` with devices
  and no error, while the account holder got a verification text. The only external
  symptom was that text.

  `_connect()` now passes `authenticate=False` and the gate owns the sign-in, so
  there is exactly one place that signs in and the budget is countable. A new client
  has `_authenticated_at is None`, which `_needs_reauth()` already treats as due, so
  no separate fresh-client branch is needed -- that branch was the bug.

## [0.5.5] - 2026-12-21

Stops spending Apple sign-ins on every poll. 0.5.4 made a transient 503 cheap;
this removes the thing that was provoking Apple in the first place.

### Fixed

- **One Apple sign-in per hour, not per fetch.** `_fetch_blocking` called
  `authenticate()` before every fetch, deliberately -- it pre-empts pyicloud's own
  recovery, which answers an expired *service* token with
  `authenticate(force_refresh=True)` and throws a good trusted session into a full
  SRP re-login. What was missed is that each of those calls is itself a full
  `accountLogin`: pyicloud's cheap validate-and-reuse path
  (`_try_reuse_cached_session` -> `_validate_token`) opens by requiring an
  `X-APPLE-WEBAUTH-TOKEN` cookie, and Apple has never issued this account one --
  it is absent from every cookiejar generation on disk, including the one that ran
  for eight weeks. So the 900s fetch floor meant ~96 full sign-ins a day.

  Apple tolerated that until 2026-12-19, then began answering the 5th or 6th
  sign-in in a ~6h window with `hsaTrustedBrowser: false`. pyicloud reads an
  untrusted session as 2FA-required, falls back to SRP, and SRP is refused with
  service error `-900007` -- which also texts the account holder a verification
  code. Each cycle cost a 6h backoff, so the backend served roughly 45 minutes out
  of every 6 hours while the saved session and its trust token were provably fine
  (`X-APPLE-WEBAUTH-HSA-TRUST` valid for another 58 days throughout).

  The sign-in is now renewed only when the last one is older than
  `fmip_reauth_interval_s` (default 3600s, `FINDMY_REST_FMIP_REAUTH_INTERVAL`), or
  immediately after any failure. The pre-emption the comment argued for is kept --
  the fetch path still never discovers a dead service token on its own -- but at
  ~24 sign-ins a day against the 4-6 per 6h Apple was observed to tolerate.

  Not our bug alone: others hit the same wall at the same time
  (timlaing/pyicloud#544, filed 2026-11-20 and closed without an explanation), so
  the budget is Apple's and may tighten again. Widening the interval is the cheap
  lever; narrowing it towards per-fetch is what broke.

## [0.5.4] - 2026-12-20

Fixes from the 2026-12-19 iCloud outage, where an ordinary expired session took
~24 hours to recover rather than minutes. The session itself was fine throughout:
an attempt that got through to Apple authenticated normally five hours in.

### Fixed

- **An Apple 503 no longer costs six hours.** pyicloud raises
  `PyiCloudFailedLoginException: Invalid email/password combination.` for *any*
  failure during SRP, a transient `503` from `idmsa.apple.com` included — it
  relabels every API error raised there regardless of cause (`base.py:701`). That
  exception was classified as "a human must fix this", so each 503 went straight
  to the 6-hour cap: four of five attempts over 17 hours, while the saved session
  was valid. `PyiCloudFailedLoginException` and `PyiCloudAuthRequiredException`
  are now settled by the HTTP status chained underneath them — a `5xx` is
  transient and retries at the 900s floor, a `4xx` or no status at all stays an
  auth failure.

  The status is read **structurally**, from `.response.status_code`, never by
  parsing a message. That is deliberate: FindMy.py's `UnhandledProtocolError`
  carries its number in text only ("Error response for GSA request: 503"), and a
  GSA 503 must stay an auth failure — in 2026-09 it meant Apple refusing our
  client outright until a dependency bump, and it is also how Apple says "rate
  limited", where retrying extends the lockout.

  A transient classification also keeps `self._api`, so a flapping Apple edge
  retries against the same trusted session instead of rebuilding a client that
  would re-enter SRP on every attempt.
- **`/health` names the real failure.** `last_error` now carries the chained
  cause — `PyiCloudFailedLoginException: Invalid email/password combination.
  (via HTTPError 503)` — attributed to whichever exception actually reported the
  status. Previously `/health` read "Invalid email/password combination" for a
  day while the password was provably correct, and the 503 was only visible in a
  pod-log traceback.
- **`scripts/fmip_login.py` proves the session survives a reconnect.** Its
  `DEVICES OK` check only ever exercised the client it had just built, holding
  state the process then discarded. findmy-rest never sees that client: it builds
  a fresh `PyiCloudService` per reconnect and needs the saved cookie jar to carry
  a trust token. On 2026-12-19 `DEVICES OK` passed and the service was asked for
  2FA again 25 minutes later. The script now re-opens a second client against the
  saved files and reports `REUSE OK`, or exits non-zero with `REUSE FAILED`. It
  also records whether `trust_session()` ran, which is what distinguishes an
  eight-week session from a useless one.

## [0.5.3] - 2026-10-25

Reliability fixes from the 2026-09/10 outages, during which `/health` reported
`ok: true, auth_required: false` throughout.

0.5.2 was tagged but never published: its CI failed on Python 3.10 (see the last
item under Fixed). 0.5.3 is the same release with that fixed.

### Added

- **`last_success_age_s`** per backend in `/health`: seconds since the last successful
  fetch, counted from process start when there has been none, so "never worked" is a
  large number rather than a `null`. Alert on this; it catches any failure whatever
  Apple's error says. `null` only when the backend is disabled.
- **`retry_in_s`** per backend in `/health`: how long until the next attempt after
  failures, or `null` when not backing off.

### Fixed

- **A failing backend no longer retries Apple on every request.** A failure never
  counted as a fetch, and both backends skipped their minimum interval whenever nothing
  was cached — which is exactly the state of a backend that has never succeeded. From
  2026-09-14 the iCloud backend therefore attempted a full login on every request, ~287
  failed logins a day for five weeks. Now a failure counts against the floor, repeated
  failures back off exponentially (capped at 6 hours) and reset on success, and a
  failure only a human can fix backs off to the cap at once. A successful `/login` lifts
  the backoff; `?force=true` overrides it.
- **Auth failures are recognised by exception type, not by searching the message for
  "2fa" or "login".** None of the real failures matched — "You must accept the updated
  terms of service", "Re-authentication required", GSA refusals — so `auth_required`
  never went true and the existing alert on it never fired. `findmy.auth_required` now
  also reflects the session itself, so a cold start with no session reports it before
  any fetch has run.
- **`/login` recovers a session that died while still marked logged in.** FindMy.py
  refuses to log in an account whose saved state says `LOGGED_IN`, which is what a
  password change leaves behind, so `/login` returned 500 and the only fix was editing
  the state on disk. It now discards the stale account session and starts afresh on the
  same anisette identity.
- **Memory is released after each accessory key walk** (`malloc_trim`). A walk for a
  silent accessory holds the whole window's keys at once, and glibc kept the freed
  memory, so RSS ratcheted up to each walk's high-water mark and hit a 512 Mi limit
  every 7–8 hours. Verified on glibc: 74 MiB of 80 MiB freed returned to the OS.
  Pair with `MALLOC_ARENA_MAX=2` in the container environment.
- **The first fetch no longer depends on how long the host has been up.** "Never
  fetched" was recorded as timestamp `0.0`, so a backend was due only once
  `time.monotonic()` -- seconds since boot -- exceeded the minimum interval. A host up
  for less than a minute never started its first fetch. Caught by CI on a freshly
  booted runner; production nodes' long uptimes would have hidden it.

## [0.5.1] - 2026-10-24

### Fixed

- **Apple sign-in no longer fails with `Error response for GSA request: 503`.** Since
  around 2026-09-11 Apple's GSA endpoint refuses any request whose
  `X-MMe-Client-Info` names `com.apple.dt.Xcode`, which FindMy.py 0.10.1 sent, and
  it does so before checking credentials -- so every fresh login failed regardless of
  the password. An existing session kept working, which hid it until something forced
  a re-login. FindMy.py 0.10.2 identifies as `akd` instead
  ([FindMy.py#271](https://github.com/malmeloo/FindMy.py/pull/271)); the dependency
  floor is now `findmy>=0.10.2`.

  The constraint already allowed 0.10.2, but nothing pins resolved versions, so the
  0.5.0 image kept the 0.10.1 it was built with. Raising the floor makes a rebuild
  unable to produce the broken combination.

## [0.5.0] - 2026-09-09

### Added

- **`FINDMY_REST_FMIP_MIN_FETCH_INTERVAL`** (default `900`): the iCloud backend now has
  its own fetch floor instead of sharing `FINDMY_REST_MIN_FETCH_INTERVAL` with the
  accessory backend. The two cost Apple different things — the accessory path reads
  reports Apple already holds, while an FMIP fetch asks Apple to *locate* real devices,
  which reaches out to them. Sharing one interval meant polling both at whatever suited
  the cheap one.

### Fixed

- **The iCloud backend no longer lets pyicloud discard a working session.** When the
  `findme` service token expires, pyicloud's own recovery calls
  `authenticate(force_refresh=True)`, throwing away a valid trusted session for a full
  SRP re-login — which Apple refuses often enough to matter. Worse, every API error
  during SRP is relabelled `Invalid email/password combination` regardless of cause, so
  the failure reads as a credentials problem it is not. Observed in practice: a fetch
  died that way with the password provably correct.

  The backend now calls plain `authenticate()` before touching the device manager, which
  reuses the trusted session and re-runs `accountLogin` — all an expired *service* token
  actually needs. Both the `.devices` property and `refresh()` route through the bad
  recovery, so this has to happen before either.

## [0.4.0] - 2026-09-09

### Changed — behaviour

- **`/devices` returns one object per `id`.** A phone, watch or Mac can be visible
  through both backends at once — the accessory backend decrypts its offline-finding
  beacons while FMIP asks iCloud — and those two records previously both appeared,
  sharing an `id`. The response now carries whichever holds the **fresher fix**.

  This is not merely deduplication. Which backend is right flips with the state of
  the device: while it is online it emits no beacons, so FMIP wins and brings a far
  better fix (~5 m against ~98 m for the same phone); while it is off or in airplane
  mode it beacons and FMIP is frozen at the moment connectivity stopped, so the
  accessory backend wins — exactly when its position matters most. A record with no
  fix never displaces one that has a location.

  `source` on the returned object says which backend produced it, and is expected to
  change over time for the same device. `?source=findmy` / `?source=fmip` still give
  a single backend's unmerged view.

- **`kind` now describes the thing, not the backend that saw it.** An iPhone or Watch
  reached through exported accessory keys previously reported `kind: accessory`,
  because the accessory backend hardcoded it. It is now derived from the device-type
  bits of the status byte, so such devices report `idevice`.

  Consumers filtering on `kind` will see the change — notably battery alerting, where
  the point of the field is to separate "replace this tracker's cell" from "this phone
  wants a charger". If `kind` is a metric label, expect existing series for those
  devices to stop and new ones to start.

  The value is provisional until a report has actually been decrypted, since the byte
  only exists in a report; a device never heard from still reads `accessory`. Once
  learned it is remembered across polls that decrypt nothing, so it does not flap.

### Added

- `device_type`: `apple_device` | `airtag` | `third_party` | `airpods`, decoded from
  bits 5–4 of the accessory status byte. `status_raw` remains on the wire unmodified.

## [0.3.0] - 2026-09-08

### Changed

- **The published image now includes the optional FMIP extra.** The workflow passes
  `EXTRAS=[fmip]`, so pyicloud ships in the image instead of only being installed in
  CI. Previously the backend could be enabled by configuration but would fail on its
  first poll, because the package it imports was not there.

  This does **not** turn the backend on. It remains off unless
  `FINDMY_REST_ENABLE_FMIP` says otherwise, and enabling it still requires a separately
  authenticated iCloud session. One image rather than a second tag stream: the extra is
  a few MB, and a variant would double the release surface for very little.

### Added

- The image smoke test asserts pyicloud is importable inside the published image.
  The backend imports it lazily, so a missing extra is invisible at startup and would
  otherwise surface only as an exception on the first poll after someone enabled it.

## [0.2.0] - 2026-09-07

### Changed — breaking

The device object's identity fields were rearranged. `id` previously held Apple's
opaque identifier and had to be documented as **not** addressable, which is a trap: the
field named like an identifier was the one you must not use.

- **`id` is now the addressable slug pair**, `<owner>/<device>` (e.g. `jane/keys`). It
  is derived, so it cannot disagree with the halves, which remain published separately
  for building topic segments.
- **`id` → `upstream_id`** for Apple's opaque identifier. Not `apple_id`, which in this
  project already means the iCloud *account* (`FINDMY_REST_APPLE_ID`).
- **`name` → `display_name`** for Apple's freeform display name, making it obvious the
  field is for humans rather than addressing.

To upgrade a consumer: `id` → `upstream_id`, `name` → `display_name`, and anything
keyed on the old `id` should move to the new one, which is stabler across renames.

### Added

- `/health` reports the running `version`, so a pinned deployment can be checked
  without exec'ing into the container.
- [docs/HOWTO.md](docs/HOWTO.md): deployment end to end, from exported keys through
  Docker Compose or a bare CLI to the one-time login, plus a Kubernetes section.
- `docs/api.md` now marks which fields are standard GPSD TPV and which are ours, and
  documents the device-type bits in the accessory status byte.

## [0.1.0] - 2026-09-07

First release. Serves Find My accessory location and battery over HTTP, from
exported accessory keys, with no Apple hardware in the loop.

### Added

- `GET /devices` — location and battery for every known accessory, served from
  cache so the response time does not depend on Apple's. Filters: `source`,
  `located`, `max_age`, and `wait` to block for a live refresh.
- `GET /health` — per-backend `auth_required`, `last_fetch`, `last_error`,
  `refreshing` and `deferred` counts, plus `two_factor_pending` and the running
  version.
- `POST /login`, `POST /login/2fa/request`, `POST /login/2fa` — unattended
  re-authentication. A requested code is accepted only inside a bounded window,
  and only once, so an SMS-driven automation cannot be replayed.
- Accessory backend: batched report fetches, local (Unicorn) anisette, and an
  Apple session persisted across restarts so a password and 2FA are needed once
  rather than every poll.
- Optional FMIP backend (`fmip` extra) for iCloud devices — phones and laptops
  rather than tags. Off by default.
- Key alignment cache. Rolling-key derivation ratchets forward from the last
  known index, so an accessory that has been silent costs minutes of CPU on a
  cold start; persisting the index turns that into a few hundred derivations.
- Cost-proportional polling. An accessory's index range widens by ~96 a day
  while it is not reporting and can never be narrowed except by a report, so
  accessories exceeding `POLL_BUDGET` share it and are polled in inverse
  proportion to their cost. They are deferred, never dropped: their last known
  position is still served, and one that starts reporting again returns to
  every-cycle polling immediately.
- Stable `owner`/`device` identity for each accessory, from the key filename,
  an explicit registry, or a default owner — Apple's names and ids are neither
  stable nor safe as topic segments.
- Both battery representations on every device: a coarse
  `full`/`medium`/`low`/`critical` level and a `battery_pct`, each synthesised
  from the other when only one is available, so consumers can graph a number
  without special-casing accessories.
- `scripts/sync_ssm.py` — push a directory of accessory keys to AWS SSM
  Parameter Store, with optional 1Password backup.
- `scripts/verify_reports.py` — fetch and decrypt live reports from exported
  keys, for proving a set of keys works before deploying it.
- Multi-arch (amd64/arm64) container image, built on native runners and
  published to `ghcr.io/tsarna/findmy-rest`.

[0.2.0]: https://github.com/tsarna/findmy-rest/releases/tag/v0.2.0
[0.1.0]: https://github.com/tsarna/findmy-rest/releases/tag/v0.1.0
