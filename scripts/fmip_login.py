#!/usr/bin/env python3
"""Create the trusted iCloud session the FMIP backend needs. See docs/HOWTO.md.

The service cannot do this itself: pyicloud's 2FA has no endpoint here, so it is run
once by hand, *where the service runs* (inside the pod), with the service's own
environment. It uses exactly what backends/idevices.py uses -- the Apple ID,
password, `$FINDMY_REST_STATE_DIR/icloud` cookie directory and with_family -- so the
service picks up the session it leaves behind.

The 2FA code is read from a file the operator writes, so the login can wait across
a human round trip without a TTY:

    kubectl exec deploy/findmy-rest -- python3 -u /path/to/fmip_login.py   # waits
    kubectl exec deploy/findmy-rest -- sh -c 'printf %s 123456 > /tmp/fmip-2fa-code'

Success is judged by actually listing devices, not by validate_2fa_code()'s bool,
which reduces a wrong code, an expired one and a failed trust step to the same False.
Any existing session files are copied to `*.stale-<timestamp>`, never deleted, and
the live copies are put back if the login fails before producing a usable session.
That matters more than it sounds: on 2026-12-21 Apple refused `signin/init` outright
one second in, and because the previous version renamed the files up front, a login
that never reached Apple's 2FA step still took out the working session's only
on-disk copy. A refused login must leave the directory as it found it.
"""

import logging
import os
import shutil
import sys
import time
from pathlib import Path

COOKIE_DIR = Path(os.environ.get("FINDMY_REST_STATE_DIR", "/var/lib/findmy-rest")) / "icloud"
CODE_FILE = Path(os.environ.get("FMIP_2FA_CODE_FILE", "/tmp/fmip-2fa-code"))
WAIT_S = 600
STAMP = time.strftime("%Y%m%dT%H%M%S")


class Capture(logging.Handler):
    """Keep pyicloud's own error lines: validate_2fa_code() reduces them to False."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.lines = []

    def emit(self, record):
        self.lines.append(f"{record.levelname} {record.name}: {record.getMessage()}")


def say(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


capture = Capture()
logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
logging.getLogger().addHandler(capture)

from pyicloud import PyiCloudService

apple_id = os.environ["FINDMY_REST_APPLE_ID"]
password = os.environ["FINDMY_REST_PASSWORD"]

# Set the dead session aside so the login starts clean -- but COPY it first and
# keep the live path restorable. A sign-in that fails has told us nothing about
# the old session, so destroying it is pure loss.
COOKIE_DIR.mkdir(parents=True, exist_ok=True)
_preserved: list[tuple[Path, Path]] = []
for f in sorted(COOKIE_DIR.iterdir()):
    if f.suffix in (".session", ".cookiejar"):
        backup = f.with_name(f"{f.name}.stale-{STAMP}")
        shutil.copy2(f, backup)
        f.unlink()
        _preserved.append((f, backup))
        say(f"set aside {f.name} -> {backup.name}")
CODE_FILE.unlink(missing_ok=True)


def give_up(code: int) -> None:
    """Exit, having put the previous session back where the service expects it.

    Only for paths that failed BEFORE a usable session existed. Once one does,
    restoring would clobber the thing we came here to create.
    """
    for live, backup in _preserved:
        if not live.exists() and backup.exists():
            shutil.copy2(backup, live)
            live.chmod(0o600)
            say(f"restored {live.name} (backup kept as {backup.name})")
    if _preserved:
        say("previous session is back in place; nothing was lost")
    sys.exit(code)


say("signing in")
try:
    api = PyiCloudService(apple_id, password, cookie_directory=str(COOKIE_DIR), with_family=True)
except Exception as exc:  # noqa: BLE001 - report any failure, then exit non-zero
    say(f"SIGN-IN FAILED: {type(exc).__name__}: {exc}")
    for line in capture.lines:
        say(f"  pyicloud: {line}")
    give_up(1)

say(
    f"requires_2fa={api.requires_2fa} requires_2sa={api.requires_2sa} trusted={api.is_trusted_session}"
)

if api.requires_2fa:
    sent = api.request_2fa_code()
    say(
        f"2FA requested: sent={sent} via={api.two_factor_delivery_method}"
        f" notice={api.two_factor_delivery_notice!r}"
    )
    say(f"WAITING for code in {CODE_FILE} (up to {WAIT_S}s)")
    deadline = time.time() + WAIT_S
    while not CODE_FILE.exists() and time.time() < deadline:
        time.sleep(2)
    if not CODE_FILE.exists():
        say("TIMED OUT waiting for the code")
        give_up(2)
    code = CODE_FILE.read_text().strip()
    CODE_FILE.unlink(missing_ok=True)
    say(f"validating code ({len(code)} digits)")
    ok = api.validate_2fa_code(code)
    say(f"validate_2fa_code -> {ok}; trusted={api.is_trusted_session}")
    if not api.is_trusted_session:
        say(f"trust_session -> {api.trust_session()}; trusted={api.is_trusted_session}")
    else:
        # Recorded because it distinguishes two runs that look identical: on
        # 2026-10-26 validate_2fa_code() alone left a session that lasted eight
        # weeks, on 2026-12-19 one that a fresh client could not reuse at all.
        say("trust_session not called: validate_2fa_code already reported trusted")

for line in capture.lines:
    say(f"  pyicloud: {line}")

# Capability, not return values: can this session see devices?
try:
    api.authenticate()
    manager = api.devices
    manager.refresh()
    devices = list(manager)
    with_loc = sum(1 for d in devices if (d.data.get("location") or {}).get("latitude") is not None)
    say(f"DEVICES OK: {len(devices)} devices, {with_loc} with a location")
except Exception as exc:  # noqa: BLE001 - report any failure, then exit non-zero
    say(f"DEVICE FETCH FAILED: {type(exc).__name__}: {exc}")
    give_up(3)

say("files now in cookie dir: " + ", ".join(sorted(p.name for p in COOKIE_DIR.iterdir())))

# DEVICES OK above only proves the session works in the client that just created
# it, holding state this process will throw away. findmy-rest never sees that
# client: it builds a fresh PyiCloudService per reconnect and expects the saved
# cookie jar to carry a trust token. On 2026-12-19 DEVICES OK passed and the
# service's next reconnect was asked for 2FA again, 25 minutes later. So prove
# the thing that is actually load-bearing -- a second client, same files.
try:
    reuse = PyiCloudService(apple_id, password, cookie_directory=str(COOKIE_DIR), with_family=True)
    if reuse.requires_2fa or reuse.requires_2sa:
        say(
            "REUSE FAILED: a fresh client is asked for 2FA again"
            f" (requires_2fa={reuse.requires_2fa} requires_2sa={reuse.requires_2sa})."
            " The saved session will not survive a findmy-rest reconnect."
        )
        say(
            "  Keeping it anyway -- it is newer than the backup, and which of the two"
            " is worth less is a judgement call, not the script's to make."
        )
        say(f"  To go back: copy *.stale-{STAMP} over the live names in {COOKIE_DIR}")
        sys.exit(4)
    reuse.authenticate()
    reuse_manager = reuse.devices
    reuse_manager.refresh()
    say(f"REUSE OK: a fresh client sees {len(list(reuse_manager))} devices")
except SystemExit:
    raise
except Exception as exc:  # noqa: BLE001 - report any failure, then exit non-zero
    say(f"REUSE FAILED: {type(exc).__name__}: {exc}")
    say("  The saved session will not survive a findmy-rest reconnect.")
    say(f"  To go back: copy *.stale-{STAMP} over the live names in {COOKIE_DIR}")
    sys.exit(4)

say("DONE")
