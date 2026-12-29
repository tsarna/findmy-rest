"""What happens after a failed fetch.

From 2026-09-14 the iCloud backend failed every poll and retried a full Apple
login on every request -- ~287 failed logins a day for five weeks -- while
/health said ok with auth_required false. These pin the fixes: a failure counts
against the floor, repeated failures back off, auth failures are recognised by
type and surfaced, and a dead-but-LOGGED_IN session can be replaced by /login.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient
from findmy.errors import InvalidCredentialsError, UnauthorizedError, UnhandledProtocolError
from findmy.reports import LoginState

from findmy_rest import memory
from findmy_rest import session as session_mod
from findmy_rest.app import create_app
from findmy_rest.backends.accessories import AccessoryBackend
from findmy_rest.backends.idevices import FmipBackend
from findmy_rest.config import Settings
from findmy_rest.failures import (
    MAX_BACKOFF_S,
    Backoff,
    describe,
    http_status,
    is_auth_failure,
    service_errors,
)
from findmy_rest.session import AppleSession, AuthRequiredError

# ── classification ────────────────────────────────────────────────────────────


# Stand-ins named like pyicloud's, so the test needs no optional dependency --
# the same reason the classifier matches on names.
class PyiCloudAcceptTermsException(Exception):
    pass


class PyiCloudAuthRequiredException(Exception):
    pass


class PyiCloudFailedLoginException(Exception):
    pass


class PyiCloud2FARequiredException(Exception):
    pass


class SubclassOfAuth(PyiCloudFailedLoginException):
    pass


class FakeResponse:
    """Only what http_status() reads off a requests.Response."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class FakeHTTPError(Exception):
    """Shaped like requests.exceptions.HTTPError: the status hangs off .response."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"{status_code} Server Error")
        self.response = FakeResponse(status_code)


def _raised_from(outer: BaseException, *causes: BaseException) -> BaseException:
    """`outer` raised from the chain `causes`, outermost cause first."""
    link = outer
    for cause in causes:
        link.__cause__ = cause
        link = cause
    return outer


@pytest.mark.parametrize(
    "exc",
    [
        # The exact failures of 2026-09-14 .. 2026-10-24, none of which said "2fa"
        # or "login" in their message.
        PyiCloudAcceptTermsException("You must accept the updated terms of service"),
        PyiCloudAuthRequiredException("Re-authentication required for account"),
        PyiCloudFailedLoginException("Invalid email/password combination."),
        UnhandledProtocolError("Error response for GSA request: 503"),
        InvalidCredentialsError("Email verification failed: This action cannot be completed"),
        UnauthorizedError("401"),
        AuthRequiredError("no logged-in Apple session"),
        SubclassOfAuth("matched through the MRO"),
    ],
)
def test_auth_failures_are_recognised_by_type(exc):
    assert is_auth_failure(exc)


@pytest.mark.parametrize("exc", [RuntimeError("login"), TimeoutError(), ValueError("2fa")])
def test_other_failures_are_transient_whatever_they_say(exc):
    # The old check matched these on their text.
    assert not is_auth_failure(exc)


# ── 2026-12-19: Apple 503 wearing a credentials error's clothes ───────────────


def test_failed_login_caused_by_a_5xx_is_transient():
    """The 23:51 and 05:53 chains: Apple 503 relabelled by pyicloud base.py:701."""
    exc = _raised_from(
        PyiCloudFailedLoginException("Invalid email/password combination."),
        PyiCloudAuthRequiredException("<html>503</html>"),
        FakeHTTPError(503),
    )
    assert http_status(exc) == 503
    assert not is_auth_failure(exc)


@pytest.mark.parametrize("status", [401, 403, 400])
def test_failed_login_caused_by_a_4xx_is_still_an_auth_failure(status):
    exc = _raised_from(
        PyiCloudFailedLoginException("Invalid email/password combination."),
        FakeHTTPError(status),
    )
    assert is_auth_failure(exc)


def test_a_definitive_type_in_the_chain_outranks_a_5xx():
    """The 16:46 chain: 2FA really was required; the 503 came from recovering."""
    exc = _raised_from(
        PyiCloudFailedLoginException("Invalid email/password combination."),
        FakeHTTPError(503),
        PyiCloud2FARequiredException("2FA authentication required (HSA2)"),
    )
    assert http_status(exc) == 503
    assert is_auth_failure(exc)


def test_a_text_only_503_is_not_a_status():
    """GSA refusals must stay auth failures: retrying extends the lockout."""
    exc = UnhandledProtocolError("Error response for GSA request: 503")
    assert http_status(exc) is None
    assert is_auth_failure(exc)


def test_http_status_ignores_what_carries_no_status():
    assert http_status(RuntimeError("503 in the message only")) is None
    assert http_status(PyiCloudFailedLoginException("nothing underneath")) is None


def test_http_status_survives_a_cycle():
    a = RuntimeError("a")
    b = FakeHTTPError(503)
    a.__cause__ = b
    b.__cause__ = a
    assert http_status(a) == 503


def test_describe_names_the_cause_behind_the_relabelling():
    exc = _raised_from(
        PyiCloudFailedLoginException("Invalid email/password combination."),
        FakeHTTPError(503),
    )
    text = describe(exc)
    assert "Invalid email/password combination." in text
    assert "FakeHTTPError 503" in text


def test_describe_blames_the_link_that_carries_the_status():
    """The real 23:51 chain put a status-less wrapper between the two."""
    exc = _raised_from(
        PyiCloudFailedLoginException("Invalid email/password combination."),
        PyiCloudAuthRequiredException("<html>503</html>"),
        FakeHTTPError(503),
    )
    assert describe(exc).endswith("(via FakeHTTPError 503)")


def test_describe_is_unchanged_for_a_bare_exception():
    assert describe(TimeoutError("network")) == "TimeoutError: network"


# ── backoff ───────────────────────────────────────────────────────────────────


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_backoff_doubles_from_the_floor_and_caps():
    clock = Clock()
    backoff = Backoff(clock=clock)
    assert backoff.ready()
    assert backoff.retry_in_s() is None

    delays = [backoff.failed(900, auth=False) for _ in range(8)]
    assert delays[:5] == [900, 1800, 3600, 7200, 14400]
    assert max(delays) == MAX_BACKOFF_S
    assert not backoff.ready()

    clock.now += MAX_BACKOFF_S
    assert backoff.ready()


def test_auth_failure_goes_straight_to_the_cap():
    backoff = Backoff(clock=Clock())
    assert backoff.failed(60, auth=True) == MAX_BACKOFF_S


def test_success_resets_the_backoff():
    backoff = Backoff(clock=Clock())
    backoff.failed(60, auth=True)
    backoff.succeeded()
    assert backoff.ready()
    assert backoff.failures == 0
    assert backoff.retry_in_s() is None


# ── FMIP backend ──────────────────────────────────────────────────────────────


def _fmip(tmp_path: Path, exc: BaseException) -> tuple[FmipBackend, list[int]]:
    settings = Settings(state_dir=tmp_path, enable_fmip=True)
    backend = FmipBackend(settings)
    calls: list[int] = []

    def failing():
        calls.append(1)
        raise exc

    backend._fetch_blocking = failing
    return backend, calls


async def test_fmip_failure_respects_the_floor(tmp_path):
    """The bug: nothing cached meant the floor never applied."""
    backend, calls = _fmip(tmp_path, TimeoutError("network"))
    for _ in range(20):
        assert await backend.fetch() == []
    assert len(calls) == 1
    assert backend.health.auth_required is False
    assert backend.backoff.failures == 1


async def test_fmip_terms_failure_flags_auth_and_backs_off_to_the_cap(tmp_path):
    backend, calls = _fmip(tmp_path, PyiCloudAcceptTermsException("accept the terms"))
    for _ in range(5):
        await backend.fetch()
    assert len(calls) == 1
    assert backend.health.auth_required is True
    assert "PyiCloudAcceptTermsException" in backend.health.last_error
    assert backend.backoff.retry_in_s() > MAX_BACKOFF_S - 60


async def test_fmip_503_retries_at_the_floor_and_keeps_the_session(tmp_path):
    """A flapping Apple edge must not cost 6h, nor throw away a good session.

    Dropping `_api` would make the next attempt rebuild a client and re-enter SRP
    -- the relabelling in the first place. Keeping it reuses the trusted session.
    """
    exc = _raised_from(
        PyiCloudFailedLoginException("Invalid email/password combination."),
        FakeHTTPError(503),
    )
    backend, calls = _fmip(tmp_path, exc)
    sentinel = object()
    backend._api = sentinel

    await backend.fetch()

    assert len(calls) == 1
    assert backend.health.auth_required is False
    assert backend._api is sentinel
    assert "FakeHTTPError 503" in backend.health.last_error
    retry = backend.backoff.retry_in_s()
    assert retry <= backend._settings.fmip_min_fetch_interval_s
    assert retry < MAX_BACKOFF_S / 2


async def test_fmip_force_overrides_the_backoff(tmp_path):
    backend, calls = _fmip(tmp_path, PyiCloudAcceptTermsException("accept the terms"))
    await backend.fetch()
    await backend.fetch(force=True)
    assert len(calls) == 2


async def test_fmip_success_clears_the_backoff(tmp_path):
    backend, _ = _fmip(tmp_path, TimeoutError())
    await backend.fetch()
    backend._fetch_blocking = list  # succeeds with no devices
    await backend.fetch(force=True)
    assert backend.backoff.failures == 0
    assert backend.health.last_error is None


# ── accessory backend ─────────────────────────────────────────────────────────


class FakeAccessory:
    name = "keys"
    identifier = "keys"
    model = None

    def get_min_index(self, dt):
        return 0

    def get_max_index(self, dt):
        return 100


class FailingAccount:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.calls = 0

    async def fetch_location(self, selected):
        self.calls += 1
        raise self.exc


class FakeSession:
    def __init__(self, account) -> None:
        self._account_obj = account
        self.auth_required = False

    async def account(self):
        return self._account_obj


def _accessories(tmp_path: Path, exc: BaseException):
    settings = Settings(state_dir=tmp_path, keys_dir=tmp_path / "keys")
    account = FailingAccount(exc)
    session = FakeSession(account)
    backend = AccessoryBackend(settings, session)
    backend._accessories = [FakeAccessory()]
    return backend, account, session


async def test_accessory_failure_respects_the_floor(tmp_path):
    backend, account, _ = _accessories(tmp_path, TimeoutError())
    for _ in range(10):
        await backend.fetch(wait=True)
    assert account.calls == 1


@pytest.mark.parametrize("uptime", [5.0, 1e6])
async def test_first_fetch_runs_however_long_the_host_has_been_up(tmp_path, monkeypatch, uptime):
    """time.monotonic() counts from boot. Marking "never fetched" as 0.0 made the
    first fetch wait until the host had been up longer than the floor -- caught by
    CI on a freshly booted runner; production nodes have long uptimes and hid it."""
    import findmy_rest.backends.accessories as acc_mod
    import findmy_rest.backends.idevices as fmip_mod
    import findmy_rest.failures as failures_mod

    for mod in (acc_mod, fmip_mod):
        monkeypatch.setattr(mod.time, "monotonic", lambda: uptime)
    monkeypatch.setattr(failures_mod.time, "monotonic", lambda: uptime)

    backend, account, _ = _accessories(tmp_path, TimeoutError())
    backend.backoff = Backoff(clock=lambda: uptime)
    await backend.fetch(wait=True)
    assert account.calls == 1

    fmip, calls = _fmip(tmp_path, TimeoutError())
    await fmip.fetch()
    assert len(calls) == 1


async def test_accessory_gsa_refusal_flags_auth_on_backend_and_session(tmp_path):
    backend, account, session = _accessories(
        tmp_path, UnhandledProtocolError("Error response for GSA request: 503")
    )
    await backend.fetch(wait=True)
    await backend.fetch(wait=True)
    assert account.calls == 1
    assert backend.health.auth_required is True
    assert session.auth_required is True
    assert backend.backoff.retry_in_s() > MAX_BACKOFF_S - 60


async def test_reauthenticating_lifts_the_backoff(tmp_path):
    backend, account, _ = _accessories(tmp_path, UnauthorizedError("401"))
    await backend.fetch(wait=True)
    backend.reauthenticated()
    await backend.fetch(wait=True)
    assert account.calls == 2


async def test_memory_is_trimmed_after_a_walk_even_when_it_fails(tmp_path, monkeypatch):
    trims: list[int] = []
    monkeypatch.setattr(memory, "trim", lambda: trims.append(1))
    backend, _, _ = _accessories(tmp_path, TimeoutError())
    await backend.fetch(wait=True)
    assert trims == [1]


def test_trim_is_safe_to_call_anywhere():
    # A no-op off glibc (this suite also runs on macOS); must never raise.
    assert memory.trim() is None or memory.trim() >= 0


# ── /login on a dead-but-LOGGED_IN session ────────────────────────────────────


class StaleAccount:
    login_state = LoginState.LOGGED_IN

    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True

    async def login(self, username, password):
        raise AssertionError("must not log in on the stale account")

    def to_json(self, path=None):
        return {}


class FreshAccount:
    created: ClassVar[list[FreshAccount]] = []

    def __init__(self, anisette) -> None:
        self.anisette = anisette
        self.login_state = LoginState.LOGGED_OUT
        FreshAccount.created.append(self)

    async def login(self, username, password):
        self.login_state = LoginState.LOGGED_IN
        return LoginState.LOGGED_IN

    def to_json(self, path=None):
        return {}


class SavedIdentity:
    def to_json(self, path=None):
        return {}


async def test_login_replaces_a_stale_session_but_keeps_the_identity(tmp_path, monkeypatch):
    FreshAccount.created = []
    monkeypatch.setattr(session_mod, "AsyncAppleAccount", FreshAccount)
    session = AppleSession(Settings(state_dir=tmp_path, apple_id="a@b.c", password="pw"))
    identity = SavedIdentity()
    monkeypatch.setattr(session, "_build_anisette", lambda: identity)
    stale = StaleAccount()
    session._account = stale

    result = await session.login()

    assert result["state"] == str(LoginState.LOGGED_IN)
    assert stale.closed
    assert len(FreshAccount.created) == 1
    # Same saved anisette identity, not a newly provisioned device.
    assert FreshAccount.created[0].anisette is identity
    assert session.auth_required is False


# ── /health ───────────────────────────────────────────────────────────────────


def test_health_reports_ages_and_session_auth(tmp_path):
    settings = Settings(state_dir=tmp_path / "state", keys_dir=tmp_path / "keys", enable_fmip=True)
    with TestClient(create_app(settings)) as client:
        body = client.get("/health").json()
    assert body["ok"] is True
    # Enabled but never succeeded: a number counted from start, not null.
    assert isinstance(body["fmip"]["last_success_age_s"], float)
    assert body["fmip"]["retry_in_s"] is None
    # No saved session is a login-required state, before any fetch has run.
    assert body["findmy"]["auth_required"] is True
    # The accessory backend is off here (no keys), so it has no age.
    assert body["findmy"]["last_success_age_s"] is None


# ── 2026-12-21: Apple's sign-in budget ────────────────────────────────────────
#
# `authenticate()` ran before every fetch. Each one is a full `accountLogin` --
# pyicloud's cheap reuse path needs an `X-APPLE-WEBAUTH-TOKEN` cookie Apple has
# never issued this account -- so the 900s floor spent ~96 sign-ins a day. From
# 2026-12-19 Apple answered the 5th or 6th in each 6h window with
# `hsaTrustedBrowser: false`, which pyicloud reads as 2FA-required, falls back to
# SRP, and is refused with -900007. fmip served ~45 minutes in every 6 hours.


class FakeDeviceData:
    def __init__(self, data: dict) -> None:
        self.data = data


class FakeManager:
    """Stands in for FindMyiPhoneServiceManager."""

    def __init__(self, raises: BaseException | None = None) -> None:
        self.refreshes = 0
        self._raises = raises

    def refresh(self) -> None:
        self.refreshes += 1
        if self._raises is not None:
            raise self._raises

    def __iter__(self):
        return iter([FakeDeviceData({"name": "phone", "id": "dev-1"})])


class FakeApi:
    """Counts sign-ins, which is the whole point of the budget."""

    def __init__(self, raises: BaseException | None = None) -> None:
        self.auth_calls = 0
        self.devices = FakeManager(raises)

    def authenticate(self) -> None:
        self.auth_calls += 1


def _fmip_api(tmp_path: Path, raises: BaseException | None = None, **kw):
    settings = Settings(state_dir=tmp_path, enable_fmip=True, **kw)
    backend = FmipBackend(settings)
    api = FakeApi(raises)
    backend._connect = lambda: api
    return backend, api


async def test_fmip_signs_in_once_then_reuses_it_within_the_window(tmp_path):
    """The regression that mattered: one sign-in per window, not per fetch."""
    backend, api = _fmip_api(tmp_path)

    for _ in range(12):
        devices = await backend.fetch(force=True)

    assert api.auth_calls == 1, "a sign-in per fetch is what Apple throttled"
    assert api.devices.refreshes == 12, "fetches still happen, only the sign-in is gated"
    assert len(devices) == 1
    assert backend.health.auth_required is False


async def test_fmip_renews_the_signin_once_the_window_lapses(tmp_path):
    backend, api = _fmip_api(tmp_path, fmip_reauth_interval_s=3600)

    await backend.fetch(force=True)
    assert api.auth_calls == 1

    # Age the sign-in past the window rather than the clock, so the test says
    # nothing about how long a fetch takes.
    backend._authenticated_at -= 3600
    await backend.fetch(force=True)
    assert api.auth_calls == 2

    # And the renewed one starts a fresh window.
    await backend.fetch(force=True)
    assert api.auth_calls == 2


async def test_fmip_failure_forces_the_next_signin(tmp_path):
    """A failure spends its one attempt on a deliberate sign-in, not a blind fetch."""
    backend, api = _fmip_api(tmp_path, raises=TimeoutError("network"))

    await backend.fetch(force=True)
    assert api.auth_calls == 1
    assert backend._reauth_forced is True

    # Transient, so the client survives -- but the sign-in is renewed anyway.
    assert backend._api is api
    api.devices._raises = None
    await backend.fetch(force=True)
    assert api.auth_calls == 2
    assert backend._reauth_forced is False
    assert backend.health.auth_required is False


async def test_fmip_auth_failure_drops_the_client_and_the_signin_clock(tmp_path):
    backend, _api = _fmip_api(tmp_path, raises=PyiCloudAcceptTermsException("terms"))

    await backend.fetch(force=True)
    assert backend.health.auth_required is True
    assert backend._api is None
    assert backend._authenticated_at is None, "a dropped client must not keep its window"

    # The replacement client signs in immediately, without waiting out the window.
    replacement = FakeApi()
    backend._connect = lambda: replacement
    await backend.fetch(force=True)
    assert replacement.auth_calls == 1


async def test_fmip_builds_its_client_without_a_hidden_signin(tmp_path, monkeypatch):
    """pyicloud's constructor signs in by default, before __init__ returns.

    Left on, building a client cost one `accountLogin` and the gate cost a second a
    moment later -- two against Apple's budget where one was intended, and a
    verification code texted to the account holder when the second came back
    untrusted. `authenticate()` swallows PyiCloud2FARequiredException, so the fetch
    still succeeded and /health showed nothing.
    """
    seen: dict = {}

    class FakeService:
        def __init__(self, apple_id, password, **kw):
            seen.update(kw)
            self.auth_calls = 0
            self.devices = FakeManager()

        def authenticate(self) -> None:
            self.auth_calls += 1

    module = types.ModuleType("pyicloud")
    module.PyiCloudService = FakeService
    monkeypatch.setitem(sys.modules, "pyicloud", module)

    backend = FmipBackend(Settings(state_dir=tmp_path, enable_fmip=True))
    await backend.fetch(force=True)

    assert seen.get("authenticate") is False, "the constructor must not sign in"
    assert backend._api.auth_calls == 1, "exactly one sign-in, and the gate owns it"

    # And the next fetch inside the window adds none at all.
    await backend.fetch(force=True)
    assert backend._api.auth_calls == 1


# ── 2026-12-29: Apple's 400 with a service error in the body ──────────────────
#
# 0.5.4 taught the classifier to excuse a chained 5xx. Apple also refuses
# transiently with HTTP 400 and a code in the body, which that test cannot see, so
# on 2026-12-29 at 07:28 a `-900007` armed the 6h cap and the same session signed in
# normally at 13:32. These pin the narrower rule: an allowlist of codes, read
# structurally out of the response body.


class PyiCloudAPIResponseException(Exception):
    """Shaped like pyicloud's: `.response` is the real requests.Response."""

    def __init__(self, status_code: int, body) -> None:
        super().__init__(f" ({status_code}): {body!r}")
        self.response = FakeJSONResponse(status_code, body)


class FakeJSONResponse:
    """A requests.Response as far as the classifier reads it: status plus json()."""

    def __init__(self, status_code: int, body) -> None:
        self.status_code = status_code
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _service_error(code: str, *, status: int = 400):
    """The real shape of the 2026-12-29 refusal, `iteration: 0` and all."""
    return PyiCloudAPIResponseException(
        status,
        {"iteration": 0, "serviceErrors": [{"code": code, "suppressDismissal": False}]},
    )


def _900007_chain() -> BaseException:
    """The exact 07:28 chain: _srp_begin raises FailedLogin from the API error."""
    return _raised_from(
        PyiCloudFailedLoginException("Failed to initiate srp authentication."),
        _service_error("-900007"),
    )


def test_service_error_900007_is_transient():
    exc = _900007_chain()
    assert http_status(exc) == 400, "still a 400; the status is not what saves it"
    assert service_errors(exc) == {"-900007"}
    assert not is_auth_failure(exc)


def test_an_unknown_service_error_stays_an_auth_failure():
    """The allowlist is the point: an unrecognised 400 is still Apple saying no."""
    exc = _raised_from(
        PyiCloudFailedLoginException("Invalid email/password combination."),
        _service_error("-20101"),
    )
    assert service_errors(exc) == {"-20101"}
    assert is_auth_failure(exc)


def test_a_bare_400_with_no_body_stays_an_auth_failure():
    exc = _raised_from(
        PyiCloudFailedLoginException("Invalid email/password combination."),
        FakeHTTPError(400),
    )
    assert service_errors(exc) == set()
    assert is_auth_failure(exc)


def test_a_definitive_type_outranks_a_transient_service_error():
    """Same ordering rule as the 5xx case: a named cause wins over a status."""
    exc = _raised_from(
        PyiCloudFailedLoginException("Failed to initiate srp authentication."),
        _service_error("-900007"),
        PyiCloud2FARequiredException("2FA authentication required (HSA2)"),
    )
    assert is_auth_failure(exc)


def test_service_errors_walks_the_whole_chain():
    exc = _raised_from(
        PyiCloudFailedLoginException("outer"),
        PyiCloudAuthRequiredException("middle, carries nothing"),
        _service_error("-900007"),
    )
    assert service_errors(exc) == {"-900007"}
    assert not is_auth_failure(exc)


@pytest.mark.parametrize(
    "body",
    [
        ValueError("not JSON at all"),
        "a bare string",
        ["a", "list"],
        {"serviceErrors": "not a list"},
        {"serviceErrors": [{"no_code_key": 1}]},
        {"no serviceErrors key": True},
    ],
)
def test_an_unreadable_body_yields_no_codes_and_stays_an_auth_failure(body):
    """Guessing from a shape we do not recognise is how the 0.5.4 bug happened."""
    exc = _raised_from(
        PyiCloudFailedLoginException("Invalid email/password combination."),
        PyiCloudAPIResponseException(400, body),
    )
    assert service_errors(exc) == set()
    assert is_auth_failure(exc)


def test_a_non_string_service_error_code_is_normalised():
    """Apple returns the code as a string here, but not on every endpoint."""
    exc = _raised_from(
        PyiCloudFailedLoginException("outer"),
        PyiCloudAPIResponseException(400, {"serviceErrors": [{"code": -900007}]}),
    )
    assert service_errors(exc) == {"-900007"}
    assert not is_auth_failure(exc)


def test_describe_names_the_service_error_code():
    """The discriminator has to reach /health, not just the pod log."""
    text = describe(_900007_chain())
    assert "Failed to initiate srp authentication." in text
    assert "400" in text
    assert "-900007" in text


async def test_fmip_900007_retries_at_the_floor_and_keeps_the_session(tmp_path):
    """The 07:28 failure, end to end: 15 minutes of darkness instead of six hours."""
    backend, calls = _fmip(tmp_path, _900007_chain())
    sentinel = object()
    backend._api = sentinel

    await backend.fetch()

    assert len(calls) == 1
    assert backend.health.auth_required is False
    assert backend._api is sentinel, "a transient refusal must not drop the session"
    assert "-900007" in backend.health.last_error
    retry = backend.backoff.retry_in_s()
    assert retry <= backend._settings.fmip_min_fetch_interval_s
    assert retry < MAX_BACKOFF_S / 2
