"""iDevice backend: phones, laptops and watches via the iCloud FMIP endpoint.

Optional and off by default, but not redundant: it is the *only* way to see an
online Apple device. A phone with any route to Apple reports directly and emits no
offline-finding beacons, so the accessory backend cannot see it at all -- measured
at 23 hours of silence from a phone sitting powered on, which resumed reporting
within ~17 minutes of going into airplane mode. When both backends can see a
device, merge.py keeps the fresher fix; in practice that is FMIP while it is online
(~5 m against ~98 m for the same phone) and the accessory path while it is off.

Two costs keep it secondary. Each fetch asks Apple to locate real devices rather
than reading reports it already holds, hence the separate, longer
`fmip_min_fetch_interval_s`. And family members' devices return battery but no
location unless that member shares location with this account -- which requires
both the per-person share *and* the account-level "Share My Location" switch. With
the master switch off the share is accepted and listed but inert, and the API
reports exactly what it reports when nothing is shared at all: `fmlyShare: false`
and no location. Nothing distinguishes the two, so check the switch first.

pyicloud is imported lazily so the package is not required unless enabled.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from ..config import Settings
from ..failures import Backoff, describe, is_auth_failure
from ..models import BackendHealth, Device, Kind, Source

logger = logging.getLogger(__name__)

# FMIP's numeric device status, as surfaced to consumers.
DEVICE_STATUS = {"200": "online", "201": "offline", "203": "pending", "204": "unregistered"}


class FmipBackend:
    source = Source.FMIP

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._api = None
        self._cache: list[Device] = []
        # Last *attempt*, successful or not: a failure counts against the floor.
        # None until the first one, so the floor never depends on host uptime.
        self._fetched_at: float | None = None
        # When the last `authenticate()` succeeded, and whether the next fetch must
        # renew regardless. None means "never", which forces one on the first fetch.
        self._authenticated_at: float | None = None
        self._reauth_forced = False
        self.backoff = Backoff()
        self.health = BackendHealth(enabled=settings.enable_fmip)

    def _connect(self):
        from pyicloud import PyiCloudService

        # `authenticate=False`: the constructor signs in by default, and that sign-in
        # is invisible here -- it happens before __init__ returns. Leaving it on meant
        # building a client cost one full `accountLogin` and the gate below cost a
        # second one a moment later, two against Apple's budget where one was intended,
        # and a verification code texted to the account holder when the second came
        # back untrusted. `authenticate()` swallows PyiCloud2FARequiredException, so
        # the fetch still succeeded and nothing in /health showed it. Signing in from
        # exactly one place is what makes the budget countable.
        return PyiCloudService(
            self._settings.apple_id,
            self._settings.password,
            cookie_directory=str(self._settings.state_dir / "icloud"),
            with_family=True,
            authenticate=False,
        )

    def _to_device(self, data: dict) -> Device:
        name = data.get("name") or data.get("deviceDisplayName") or "unknown"
        location = data.get("location") or {}
        level = data.get("batteryLevel")

        when = None
        stamp = location.get("timeStamp")
        if isinstance(stamp, (int, float)):
            when = datetime.fromtimestamp(stamp / 1000, tz=timezone.utc)

        apple_id = data.get("id") or name
        # No file to name these, so the registry is the only explicit source.
        owner, device_slug = self._settings.identify(name=name, apple_id=apple_id)
        return Device(
            upstream_id=apple_id,
            display_name=name,
            kind=Kind.IDEVICE,
            source=Source.FMIP,
            owner=owner,
            device=device_slug,
            lat=location.get("latitude"),
            lon=location.get("longitude"),
            time=when,
            eph=location.get("horizontalAccuracy"),
            alt=location.get("altitude"),
            epv=location.get("verticalAccuracy"),
            battery_pct=round(level * 100) if isinstance(level, (int, float)) and level else None,
            device_status=DEVICE_STATUS.get(str(data.get("deviceStatus")), None),
        )

    def _needs_reauth(self) -> bool:
        """True when the next fetch should renew the Apple sign-in first.

        Forced after any failure: whatever went wrong, the cheapest way back to a
        known-good session is one deliberate sign-in rather than discovering mid-fetch
        that the service token is gone.
        """
        if self._reauth_forced or self._authenticated_at is None:
            return True
        age = time.monotonic() - self._authenticated_at
        return age >= self._settings.fmip_reauth_interval_s

    def _fetch_blocking(self) -> list[Device]:
        if self._api is None:
            self._api = self._connect()

        # Refresh the service token ourselves, before touching `.devices`.
        #
        # pyicloud's own recovery is the hazard. When the findme service token
        # expires, `_refresh_client` raises and
        # FindMyiPhoneServiceManager._refresh_client_with_reauth answers with
        # `authenticate(force_refresh=True)` -- throwing away a perfectly good
        # trusted session for a full SRP re-login. Apple refuses that often
        # enough to matter, and every API error during SRP is relabelled
        # "Invalid email/password combination" (base.py:701) regardless of the
        # real cause, so the failure reads as a credentials problem it is not.
        # Observed: the first fetch after a session had sat overnight died that
        # way, with the password provably correct.
        #
        # A plain authenticate() reuses the trusted session and re-runs
        # accountLogin, which is all an expired *service* token needs. Both
        # `.devices` and `refresh()` route through that recovery, so this has to
        # happen before either.
        #
        # This is also why `self._api` is dropped below only on a genuine auth
        # failure. Since a chained 5xx now classifies as transient, a flapping
        # Apple edge retries against the *same* trusted session instead of
        # rebuilding a client that would re-enter SRP -- the very relabelling
        # described above -- on every attempt.
        #
        # But on a timer, not on every fetch. Apple rate-limits sign-ins and every
        # `authenticate()` here is a full `accountLogin` -- pyicloud's cheap
        # validate-and-reuse path needs an `X-APPLE-WEBAUTH-TOKEN` cookie we have
        # never been issued -- so per-fetch renewal spent ~96 sign-ins a day and, from
        # 2026-12-19, got the 5th or 6th in each 6h window answered with
        # `hsaTrustedBrowser: false`. That reads as 2FA-required, falls back to SRP,
        # and is refused with -900007, which costs a 6h backoff and texts the account
        # holder a code. See `fmip_reauth_interval_s` for the full account.
        #
        # The window is therefore a budget, not a cache: widening it is cheap, and
        # narrowing it towards per-fetch is what broke.
        # A new client has `_authenticated_at is None`, so `_needs_reauth()` already
        # covers it; there is no separate fresh-client branch to double up.
        if self._needs_reauth():
            self._api.authenticate()
            self._authenticated_at = time.monotonic()
            self._reauth_forced = False

        manager = self._api.devices
        manager.refresh()  # family devices arrive on a follow-up poll
        return [
            self._to_device(d.data)
            for d in manager
            if not self._settings.is_excluded(
                d.data.get("name") or "", d.data.get("deviceDisplayName")
            )
        ]

    async def fetch(self, *, force: bool = False) -> list[Device]:
        if not self._settings.enable_fmip:
            return []

        # Gated on the last attempt, not on having a cache. The old `self._cache and
        # age < floor` meant a backend that had never succeeded -- so had nothing
        # cached -- skipped the floor entirely and retried a login on every request.
        # `force` is an operator asking explicitly, so it overrides the backoff too.
        throttled = (
            self._fetched_at is not None
            and time.monotonic() - self._fetched_at < self._settings.fmip_min_fetch_interval_s
        )
        if not force and (throttled or not self.backoff.ready()):
            return self._cache

        try:
            # pyicloud is synchronous; keep it off the event loop.
            devices = await asyncio.to_thread(self._fetch_blocking)
        except Exception as exc:
            auth = is_auth_failure(exc)
            delay = self.backoff.failed(self._settings.fmip_min_fetch_interval_s, auth=auth)
            self._fetched_at = time.monotonic()
            logger.exception(
                "fmip fetch failed (%s); next attempt in %.0fs",
                "needs re-authentication" if auth else "transient",
                delay,
            )
            self.health.last_error = describe(exc)
            # Renew the sign-in on the next attempt whatever the cause. The backoff
            # already spaced that attempt out, so this costs no extra sign-in -- it
            # only decides that the one we do spend comes first, deliberately, rather
            # than from pyicloud's recovery partway through a fetch.
            self._reauth_forced = True
            if auth:
                self.health.auth_required = True
                # Reconnect next time: a fresh PyiCloudService reloads the trusted
                # session from the cookie directory instead of reusing a dead one.
                self._api = None
                self._authenticated_at = None
            return self._cache

        self.backoff.succeeded()
        self._cache = devices
        self._fetched_at = time.monotonic()
        self.health.auth_required = False
        self.health.last_error = None
        self.health.device_count = len(devices)
        self.health.last_fetch = datetime.now(tz=timezone.utc)
        return devices

    @property
    def cached(self) -> list[Device]:
        return self._cache
