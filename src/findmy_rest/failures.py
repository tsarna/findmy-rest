"""What a backend does after a failed fetch: classify it, then wait before retrying.

Both rules exist because of what happened when neither did. From 2026-09-14 the
iCloud backend failed every poll (the account's terms of service had changed) and,
since a failure never counted as a fetch, retried a full Apple login on *every*
request: ~287 failed logins a day for five weeks. And because "needs re-auth" was
decided by searching the message for "2fa" or "login", none of those failures --
"You must accept the updated terms of service", "Re-authentication required" --
ever set `auth_required`, so nothing alerted.

So: a failure always counts as a fetch for the floor, repeated failures back off
exponentially, and anything that only a human can fix backs off straight to the cap.
Retrying cannot clear an auth failure, and every retry is one more failed login on
Apple's books for this account.

The third rule came later, from the opposite mistake. Deciding "needs a human" by
exception *type* is only as good as the type, and pyicloud's is not: it reports a
transient 503 from Apple and a wrong password as the same exception with the same
message. Charging the 6h cap to a 503 cost ~24h of darkness on 2026-12-19. So two
pyicloud types are treated as ambiguous and settled by the HTTP status underneath
them -- structurally, never by reading the message, which is what keeps a GSA 503
on the accessory side an auth failure where it belongs.
"""

from __future__ import annotations

import time

# Matched by class name, through the MRO, so neither optional library has to be
# importable here (pyicloud is only installed with the fmip extra).
AUTH_FAILURES = frozenset(
    {
        # findmy-rest's own: no logged-in Apple session.
        "AuthRequiredError",
        # FindMy.py. UnhandledProtocolError is how GSA refusals surface (the
        # 2026-09 "Error response for GSA request: 503"); UnauthorizedError is a
        # report fetch answering 401, e.g. a session with no searchPartyToken.
        "InvalidCredentialsError",
        "UnauthorizedError",
        "UnhandledProtocolError",
        # pyicloud. PyiCloudFailedLoginException and PyiCloudAuthRequiredException
        # are NOT here -- see AMBIGUOUS_AUTH_FAILURES.
        "PyiCloudAcceptTermsException",
        "PyiCloud2FARequiredException",
        "PyiCloud2SARequiredException",
        "PyiCloudPasswordException",
        "PyiCloudNoStoredPasswordAvailableException",
        "PyiCloudNoTrustedNumberAvailable",
        "PyiCloudTrustedDevicePromptException",
        "PyiCloudTrustedDeviceVerificationException",
    }
)

# These two name a *symptom*, not a cause: "pyicloud could not complete a
# re-login". pyicloud reaches for them whatever went wrong -- base.py:701
# relabels every API error raised during SRP as "Invalid email/password
# combination", so a 503 from Apple's edge and a genuinely wrong password arrive
# as the identical exception with the identical message. On 2026-12-19 that cost
# ~24h: four of five attempts were Apple 503ing `idmsa.apple.com/appleauth/auth/
# signin/complete`, each one charged the 6h cap, while the saved session was in
# fact fine (an attempt that got through authenticated normally).
#
# So they are auth failures only until something in the chain says otherwise.
AMBIGUOUS_AUTH_FAILURES = frozenset(
    {
        "PyiCloudFailedLoginException",
        "PyiCloudAuthRequiredException",
    }
)

# Chain depth to walk. Generous for pyicloud (HTTPError -> APIResponseException
# -> FailedLoginException is three) and bounded so a pathological chain cannot
# spin.
_MAX_CHAIN = 10

# Long enough that a dead session costs Apple four failed logins a day, short
# enough that a fix made outside this service (accepting new terms on the web) is
# picked up the same day without a restart.
MAX_BACKOFF_S = 6 * 3600


def _chain(exc: BaseException):
    """`exc` and the exceptions it was raised from, nearest first."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and len(seen) < _MAX_CHAIN:
        if id(current) in seen:
            return
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _names(exc: BaseException) -> set[str]:
    return {cls.__name__ for cls in type(exc).__mro__}


def _own_status(exc: BaseException) -> int | None:
    """The HTTP status `exc` itself carries, ignoring what it was raised from."""
    for owner in (getattr(exc, "response", None), exc):
        status = getattr(owner, "status_code", None)
        if isinstance(status, int):
            return status
    return None


def http_status(exc: BaseException) -> int | None:
    """The HTTP status behind `exc`, if anything in its chain carries one.

    Deliberately structural: it reads `.response.status_code` (what pyicloud
    chains from `requests`) or a bare `.status_code`, and never parses a message.
    That is what keeps FindMy.py out of it -- `UnhandledProtocolError` puts the
    number in its text only ("Error response for GSA request: 503"), and a GSA 503
    must stay an auth failure: in 2026-09 it meant Apple refusing our client
    outright until a dependency bump, and it is also how Apple says "rate limited",
    where retrying extends the lockout. See docs/api.md.
    """
    for link in _chain(exc):
        status = _own_status(link)
        if status is not None:
            return status
    return None


def describe(exc: BaseException) -> str:
    """`exc` for /health, naming what it was raised from.

    `last_error` used to be the outermost exception alone, which for pyicloud is
    the least informative thing available: for a day in 2026-12 /health read
    "Invalid email/password combination" while the password was correct and the
    real answer -- a 503 -- sat in the pod log. The cause belongs where the
    operator looks first.
    """
    text = f"{type(exc).__name__}: {exc}"
    causes = [link for link in _chain(exc) if link is not exc]
    if not causes:
        return text
    # Prefer whichever link actually carries the status over the nearest one, so
    # the number is attributed to the exception that really reported it.
    blamed = next((link for link in causes if _own_status(link) is not None), causes[0])
    status = _own_status(blamed)
    detail = type(blamed).__name__
    if status is not None:
        detail = f"{detail} {status}"
    return f"{text} (via {detail})"


def is_auth_failure(exc: BaseException) -> bool:
    """True when retrying cannot help: Apple wants a human, not another attempt."""
    ambiguous = False
    for link in _chain(exc):
        names = _names(link)
        # A definitive type anywhere in the chain settles it. Order matters: the
        # 2026-12-19 16:46 failure was PyiCloud2FARequiredException -> 503 ->
        # FailedLogin, and that one really did need a human.
        if names & AUTH_FAILURES:
            return True
        ambiguous = ambiguous or bool(names & AMBIGUOUS_AUTH_FAILURES)
    if not ambiguous:
        return False
    # Only a symptom to go on. A 5xx names Apple as the cause, which another
    # attempt can clear; anything else (401, 403, no status at all) does not.
    status = http_status(exc)
    return not (status is not None and 500 <= status < 600)


class Backoff:
    """When the next attempt is allowed, after zero or more consecutive failures."""

    def __init__(self, *, cap_s: float = MAX_BACKOFF_S, clock=time.monotonic) -> None:
        self._cap_s = cap_s
        self._clock = clock
        self.failures = 0
        self._not_before = 0.0

    def ready(self) -> bool:
        return self._clock() >= self._not_before

    def retry_in_s(self) -> float | None:
        """Seconds until the next attempt is allowed, or None if not backing off."""
        if not self.failures:
            return None
        return max(0.0, self._not_before - self._clock())

    def failed(self, floor_s: float, *, auth: bool) -> float:
        """Record a failure; return the delay before the next attempt.

        The first plain failure waits one floor, as a success would. Each further
        one doubles it, up to the cap. An auth failure goes straight to the cap.
        """
        self.failures += 1
        delay = self._cap_s if auth else floor_s * 2 ** (self.failures - 1)
        delay = min(max(delay, floor_s), self._cap_s)
        self._not_before = self._clock() + delay
        return delay

    def succeeded(self) -> None:
        self.failures = 0
        self._not_before = 0.0
