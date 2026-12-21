# HOWTO: from exported keys to a running service

Getting the accessory keys is the hard part, and it happens once — see
**[key-export.md](key-export.md)**. Everything after it is a directory of files, a
container, and a single interactive login.

You need two things to start:

- **Exported accessory keys**, one JSON file per tracker.
- **An Apple ID to fetch with.** Any account works — it does **not** need to own the
  accessories, and does not even need to be in the same family. A dedicated account used
  only for this is the tidiest option, since the service holds a logged-in session for
  whatever you give it.

## 1. Lay out the keys

Rename each exported file to **`<owner>.<device>.json`**. Both halves are slugs you
choose: I suggest lowercase letters, digits and dashes, starting alphanumeric.

```
keys/
├── jane.keys.json
├── jane.purse.json
├── john.luggage.json
└── john.bike.json
```

That filename becomes the device's identity everywhere — the service reports
`owner: jane`, `device: keys`, and consumers address it as `jane/keys`. Apple's own
names and identifiers are not usable for this (they contain `#`, `/` and `§`, and
change when someone renames a tag in Find My), which is why **you** pick the name instead.
See [api.md](api.md#identity-use-ownerdevice-never-id-or-name).

Pick owner ids per person and stay consistent. They are yours; nothing checks them
against Apple.

## 2. Point the service at it

Two directories matter:

| Path | What it holds | Notes |
|---|---|---|
| `FINDMY_REST_KEYS_DIR` | the `*.json` key files | read-only is fine |
| `FINDMY_REST_STATE_DIR` | Apple session, anisette identity, alignment cache | **must persist** |

**State must survive restarts.** It holds a logged-in Apple session and an *anisette
identity* — a virtual device registered with Apple. Losing it means redoing the login
and 2FA below on every restart, and presenting Apple with a stream of new devices,
which it rate-limits. It is a few megabytes. Give it a real volume.

### Docker Compose

```yaml
services:
  findmy-rest:
    image: ghcr.io/tsarna/findmy-rest:0.2.0
    ports:
      - "8080:8080"
    environment:
      FINDMY_REST_APPLE_ID: you@example.com
      # Only read during login; the saved session covers normal operation.
      FINDMY_REST_PASSWORD: ${ICLOUD_PASSWORD}
      # Which 2FA method to use when re-authenticating unattended. Set this
      # once you have seen the method list in step 3.
      FINDMY_REST_2FA_PREFER: sms
    volumes:
      - ./keys:/etc/findmy-rest/accessories:ro
      - state:/var/lib/findmy-rest

volumes:
  state:
```

Those two container paths are the image defaults, so no `KEYS_DIR`/`STATE_DIR` needed.

### Or without Docker

```bash
pip install git+https://github.com/tsarna/findmy-rest   # add [fmip] for iCloud devices

FINDMY_REST_APPLE_ID=you@example.com \
FINDMY_REST_PASSWORD=... \
FINDMY_REST_KEYS_DIR=./keys \
FINDMY_REST_STATE_DIR=./state \
  python -m findmy_rest
```

The full environment-variable table is in the [README](../README.md#running-it).

## 3. Log in, once

The service starts without a session and says so rather than crash-looping — an auth
failure is not fatal, because restarting cannot fix it and would only burn 2FA attempts:

```console
$ curl -s localhost:8080/health | jq '.findmy.auth_required'
true
```

Log in. With `FINDMY_REST_PASSWORD` set, the body can be empty:

```console
$ curl -sXPOST localhost:8080/login | jq
{
  "state": "LoginState.REQUIRE_2FA",
  "selected": 1,
  "preference": "sms",
  "methods": [
    {"index": 0, "type": "AsyncTrustedDeviceSecondFactor", "phone_number": null},
    {"index": 1, "type": "AsyncSmsSecondFactor", "phone_number": "(•••) •••-••19"}
  ]
}
```

This list is what `FINDMY_REST_2FA_PREFER` selects from later. Note the *masked*
digits — `sms:19` matches what Apple displays, not the real number. Plain `sms` picks
the only SMS method, which is simpler when there is only one.

Ask Apple to send a code, then submit it:

```console
$ curl -sXPOST 'localhost:8080/login/2fa/request?method_index=1'
{"requested": true, "method_index": 1}

$ curl -sXPOST localhost:8080/login/2fa \
    -H 'content-type: application/json' -d '{"code": "123456"}'
{"state": "LoginState.LOGGED_IN", "auth_required": false}
```

That is the last interactive step. The session is written to the state volume and
restored on every restart.

> A submitted code is only accepted while a request *the service itself made* is in
> flight, and only once. That is what makes it safe to wire the 2FA endpoint to an
> automated SMS handler later: a replayed or unrelated code cannot burn attempts.

If Apple later invalidates the session — a password change does — run the same steps
again. `/login` discards a saved session that still claims to be logged in and starts
afresh on the same anisette identity.

### The iCloud backend logs in separately

`FINDMY_REST_ENABLE_FMIP` adds a second, independent Apple session: pyicloud's, in
`$FINDMY_REST_STATE_DIR/icloud/`. The endpoints above do **not** create it — the
service has no pyicloud 2FA flow — so it is made once by hand with
`scripts/fmip_login.py`, run *where the service runs* so it uses the same environment
and lands in the same state directory. On Kubernetes (the script is not in the image,
so copy it in):

```console
$ kubectl exec -i deploy/findmy-rest -- sh -c 'cat > /tmp/fmip_login.py' < scripts/fmip_login.py
$ kubectl exec deploy/findmy-rest -- python3 -u /tmp/fmip_login.py     # leave running
[04:04:49] requires_2fa=True requires_2sa=False trusted=False
[04:04:49] 2FA requested: sent=False via=unknown notice=None
[04:04:49] WAITING for code in /tmp/fmip-2fa-code (up to 600s)
```

Apple pushes a sign-in prompt with a 6-digit code to the account's trusted Apple
devices at this point, even when pyicloud reports `sent=False via=unknown` as above.
From a second terminal, hand the code over:

```console
$ kubectl exec deploy/findmy-rest -- sh -c 'printf %s 154315 > /tmp/fmip-2fa-code'
```

```console
[04:07:34] validate_2fa_code -> True; trusted=True
[04:07:37] DEVICES OK: 13 devices, 1 with a location
[04:07:39] REUSE OK: a fresh client sees 13 devices
[04:07:39] DONE
```

**`REUSE OK` is the line that matters, not `DEVICES OK`.** `DEVICES OK` only proves the
session works in the client the script just built, holding state this process is about
to throw away. findmy-rest never sees that client — it builds a fresh `PyiCloudService`
on every reconnect and needs the saved cookie jar to carry a trust token. On 2026-12-19
`DEVICES OK` passed and the service was asked for 2FA again 25 minutes later, which cost
a day. `REUSE OK` re-opens a second client against the saved files and is the only
evidence that the session will outlive the login.

If you see `REUSE FAILED`, the login has not actually worked, whatever the lines above
it say. Do not wait for the service to pick it up; it will not.

Existing session files are renamed `*.stale-<timestamp>`, not deleted. Then delete
`/tmp/fmip_login.py` from the pod and enable (or leave enabled) the backend.

When this session dies, the FMIP backend sets `auth_required`, backs off between
attempts rather than retrying a login on every poll, and `last_success_age_s` grows —
alert on that. Fix it by running the script again.

Three cautions, each learned the expensive way on 2026-12-19 and 2026-12-21:

- **Check `retry_in_s` in `/health` first**, and put as much time as possible
  between the login and the service's last sign-in — *not* just after it. The
  earlier advice here said the opposite, to dodge a simultaneous poll, and on
  2026-12-21 following it put a login five minutes behind a service renewal:
  Apple refused `signin/init` outright with `-900007` one second in, having
  accepted the renewal and texted a code moments before. A sign-in casts a shadow
  over the next one for a window we have not measured, so a backoff is an
  opportunity — a 6h `retry_in_s` is six quiet hours to log in, not six hours of
  being stuck. Aim for hours of clearance, and stop if a login is refused rather
  than trying again.
- **Do not restart the pod to force a retry.** Restarting spends a sign-in, and if
  Apple is already rate-limiting, that extends it. Note the two cases are
  different, and conflating them cost a 6h outage on 2026-12-21: restarting to
  *hurry an attempt along* is the mistake, but a restart is the only way to
  **adopt a session a login just wrote**, because `_api` is dropped only on an
  auth failure, so a healthy process never re-reads the cookie directory. Expect
  the restart to cost one sign-in and to lose the working in-memory client, which
  is a real cost if the new session then turns out to be refused.

The third needs more than a line. **Before re-running the login, check whether the
session is actually dead.** A dead session and a rate-limited one read almost
identically in `/health` -- `auth_required: true` with a `-900007` or 503
`last_error` -- but the log tells them apart:

```console
$ kubectl logs deploy/findmy-rest | grep -E 'devices found|fetch failed'
```

Successful fetches between failures mean the session works and Apple is refusing
the *sign-in*, not the credential. A hand login then costs a verification code and
produces a session that behaves exactly like the one already on disk. Confirm it
from the cookiejar before reaching for the script: if
`X-APPLE-WEBAUTH-HSA-TRUST` is still months from expiry, the trust token is fine
and logging in again fixes nothing.

## 4. Read it

```console
$ curl -s localhost:8080/devices | jq -r '.[] | "\(.id)  \(.battery_level)"'
jane/keys      medium
jane/purse     full
john/luggage   full
john/bike      low
```

Reads are served from cache and refreshed in the background, so responses are fast and
*your* poll interval sets freshness. Useful query parameters:

```bash
curl -s 'localhost:8080/devices?located=true'       # only things with a fix
curl -s 'localhost:8080/devices?max_age=30m'        # only reasonably fresh fixes
curl -s 'localhost:8080/devices?wait=true'          # block for a live refresh
```

From here the output is just JSON on an interval — publish it to MQTT, scrape it into
a dashboard, feed a geofence, emit metrics and notify on battery level so a tracker
never dies unnoticed. Nothing about the service assumes any of those.

The one thing worth alerting on: `GET /health` exposes `findmy.auth_required`, which
goes true if Apple ever invalidates the session. Everything else keeps working from
cache until someone repeats step 3.

## Kubernetes

Same shape, different plumbing — a Deployment, a PVC, and a Secret. There is no chart
here to install; the parts that are easy to get wrong:

- **State on a PersistentVolumeClaim**, `ReadWriteOnce`. With `strategy: Recreate` and
  **one replica** — never two. A second pod cannot attach the volume, and two pods
  would fight over one Apple session and one anisette identity.
- **Keys in a Secret**, mounted read-only at `/etc/findmy-rest/accessories`, with one
  Secret key per file named exactly `<owner>.<device>.json`. The service globs `*.json`,
  which conveniently skips the `..data` symlinks a projected Secret volume adds.
- **The registry** (optional, maps Apple names to slugs) is not secret — a ConfigMap.
- **`enableServiceLinks: false`.** Kubernetes injects legacy Docker-link variables for
  every Service in the namespace, so a Service named `findmy-rest` sets
  `FINDMY_REST_PORT=tcp://10.43.x.x:8080` — colliding exactly with this app's config
  prefix, and the container exits with `invalid literal for int()`. Set an explicit
  `FINDMY_REST_PORT` too.
- **`readOnlyRootFilesystem: true` needs writable `/tmp`** (an `emptyDir` is enough):
  anisette unpacks its emulated Apple libraries there at startup.
- **Probe `/health`, but do not restart on `auth_required`.** It stays `ok: true`
  deliberately — a restart cannot re-authenticate, and a restart loop burns 2FA
  attempts.

### Managing the keys

Anything that produces a Secret works. One option, if you already run [External Secrets
Operator][eso] on AWS: keep each key in AWS SSM Parameter Store and let ESO sweep a path, so
adding a tracker is a push rather than a chart edit. `scripts/sync_ssm.py` in this repo
pushes a key directory to SSM (with optional 1Password backup) and enforces the
`<owner>.<device>.json` convention on the way in:

```bash
scripts/sync_ssm.py keys/                      # plan only (the default)
scripts/sync_ssm.py keys/ --apply              # write
scripts/sync_ssm.py keys/ --external-secret    # emit an ExternalSecret data block
```

SSM and ESO are one possibility among many — sealed secrets, SOPS, Vault, or a
hand-made Secret are all fine. The service only cares that the files land in a
directory with the right names.

[eso]: https://external-secrets.io/
