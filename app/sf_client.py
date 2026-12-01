"""Thin Salesforce wrapper (simple-salesforce). ALL creds from ENV or Postgres.

Auth, in priority order:
  A. Multi-client OAuth2 Client Credentials — headless, per-client Connected
     App, no username/password. Select a client per-request via client_key,
     which by convention is the org's own Salesforce Organization Id (Apex:
     UserInfo.getOrganizationId()) so callers never have to invent/coordinate
     a label. Entries come from two merged sources:
       - SF_CLIENTS_JSON (env var, static, requires a redeploy to change)
       - Postgres client_orgs table (dynamic, via register_client()/DATABASE_URL) —
         wins on client_key collision. Fully optional: behaves exactly like
         env-only mode when DATABASE_URL isn't set.
  B. Username + Password + Consumer Key/Secret (simple-salesforce's OAuth2 username-password flow).
  C. Username + Password + Security Token (simplest, single client).

Handles: resume fetch, watermark image fetch/upload, masked PDF upload,
dynamic client-org registration (register_client/remove_client).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
from typing import Callable, TypeVar

import requests
from simple_salesforce import Salesforce
from simple_salesforce.exceptions import SalesforceExpiredSession, SalesforceAuthenticationFailed

from app import crypto_util, db

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Salesforce record Ids are always 15 (case-sensitive) or 18 (case-insensitive)
# alphanumeric chars. job_applicant_id/account_id arrive from the public /mask
# HTTP body and get f-string-interpolated straight into SOQL below, so this is
# the SOQL-injection guard (e.g. a value like "x' OR Id != '" would otherwise
# widen the WHERE clause) — validate at the boundary, not deep in the query.
_SF_ID_RE = re.compile(r"^[a-zA-Z0-9]{15,18}$")


class MissingCredentialsError(RuntimeError):
    pass


class ResumeNotFoundError(RuntimeError):
    """No usable resume. `files_present` says whether the record had files that
    just weren't usable (a scanned .jpg, say) -- that candidate HAS a resume,
    so it must not be replaced by one built from the template."""

    def __init__(self, message: str, files_present: bool = False):
        super().__init__(message)
        self.files_present = files_present


class WatermarkNotFoundError(RuntimeError):
    pass


class InvalidIdError(RuntimeError):
    pass


class UnknownClientError(RuntimeError):
    pass


class SalesforceAuthenticationError(RuntimeError):
    """Salesforce itself rejected the credentials (bad password/token/
    consumer key-secret) -- distinct from MissingCredentialsError (nothing
    configured at all). Wraps simple_salesforce's SalesforceAuthenticationFailed
    so every caller uses this module's own exception vocabulary instead of
    reaching into simple_salesforce's. Previously uncaught anywhere, which
    turned a bad password (env var OR a bad Settings-tab-saved override)
    into an unhandled 500 on /mask, /mask/batch, and /watermark/upload
    instead of a clean, actionable error message."""


class PostgresNotConfiguredError(RuntimeError):
    pass


class ClientAlreadyRegisteredError(RuntimeError):
    pass


def _safe_id(value: str | None, field: str) -> str:
    if not value or not _SF_ID_RE.match(value):
        raise InvalidIdError(f"Invalid Salesforce Id for {field}: {value!r}")
    return value


def _require(*names: str) -> dict[str, str]:
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        raise MissingCredentialsError(
            "Salesforce credentials not configured. Missing: " + ", ".join(missing))
    return {n: os.environ[n] for n in names}


# ── Multi-client Connected App registry (OAuth2 Client Credentials) ─────────
#
# Two merged sources, keyed by "client_key" (by convention, the org's own
# Salesforce Organization Id). Each entry needs: client_id, client_secret,
# token_url, instance_url.
#
#   1. SF_CLIENTS_JSON (env var, static) -- example:
#      SF_CLIENTS_JSON={
#        "00D5f000000ABCDEAU": {
#          "client_id": "3MVG9...",
#          "client_secret": "64585...",
#          "token_url": "https://acme.my.salesforce.com/services/oauth2/token",
#          "instance_url": "https://acme.my.salesforce.com"
#        }
#      }
#   2. Postgres client_orgs table (dynamic, via register_client()) -- wins on
#      client_key collision. Absent entirely if DATABASE_URL isn't set.
_REQUIRED_CLIENT_FIELDS = ("client_id", "client_secret", "token_url", "instance_url")

# In-memory access-token cache: client_key -> {"access_token": ..., "expires_at": epoch_seconds}
_token_cache: dict[str, dict] = {}

# In-memory merged-registry cache. Not a pure TTL cache -- writes made through
# register_client()/remove_client() call invalidate_registry_cache() so the
# writer's own process sees the change on its very next read; the TTL is only
# a backstop for other processes/replicas to converge without needing pub/sub.
_registry_cache: dict[str, dict] | None = None
_registry_cache_at: float = 0.0
_REGISTRY_CACHE_TTL = 30  # seconds

# In-memory cache for the default (no client_key) connection's Postgres
# override -- same TTL/invalidate-on-write pattern as _registry_cache above.
# _default_override_loaded distinguishes "not loaded yet" from "loaded, and
# there's genuinely no override row" (both would otherwise look like None).
_default_override_cache: dict | None = None
_default_override_loaded: bool = False
_default_override_cache_at: float = 0.0
_DEFAULT_OVERRIDE_CACHE_TTL = 30  # seconds


def _load_env_registry() -> dict[str, dict]:
    raw = os.environ.get("SF_CLIENTS_JSON")
    if not raw:
        return {}
    try:
        registry = json.loads(raw)
    except json.JSONDecodeError as e:
        raise MissingCredentialsError(f"SF_CLIENTS_JSON is not valid JSON: {e}") from e
    if not isinstance(registry, dict):
        raise MissingCredentialsError("SF_CLIENTS_JSON must be a JSON object keyed by client_key.")
    for key, entry in registry.items():
        if not isinstance(entry, dict) or any(f not in entry for f in _REQUIRED_CLIENT_FIELDS):
            raise MissingCredentialsError(
                f"SF_CLIENTS_JSON['{key}'] must include: " + ", ".join(_REQUIRED_CLIENT_FIELDS))
    return registry


def _load_db_registry() -> dict[str, dict]:
    """Never raises -- a Postgres hiccup degrades to "env entries still work",
    not a full outage of every /mask call across every client org."""
    if not db.is_configured():
        return {}
    try:
        rows = db.list_entries()
        return {
            key: {
                "client_id": row["client_id"],
                "client_secret": crypto_util.decrypt_secret(row["encrypted_client_secret"]),
                "token_url": row["token_url"],
                "instance_url": row["instance_url"],
            }
            for key, row in rows.items()
        }
    except Exception:
        return {}


def _load_client_registry(force: bool = False) -> dict[str, dict]:
    global _registry_cache, _registry_cache_at
    now = time.time()
    if not force and _registry_cache is not None and (now - _registry_cache_at) < _REGISTRY_CACHE_TTL:
        return _registry_cache

    env_entries = _load_env_registry()  # raises MissingCredentialsError on malformed SF_CLIENTS_JSON
    db_entries = _load_db_registry()    # never raises; {} on any failure
    merged = {**env_entries, **db_entries}  # DB wins on key collision

    # Drop cached tokens for client_keys no longer in the merged registry (e.g.
    # a client was removed from SF_CLIENTS_JSON or deleted from Postgres) so
    # stale entries don't linger in memory for the life of the process.
    for stale_key in _token_cache.keys() - merged.keys():
        del _token_cache[stale_key]

    _registry_cache = merged
    _registry_cache_at = now
    return merged


def invalidate_registry_cache() -> None:
    """Called after every admin/self-service registry write so the next read
    in this process reflects it immediately, without waiting out the TTL."""
    global _registry_cache, _registry_cache_at
    _registry_cache = None
    _registry_cache_at = 0.0


def list_client_keys() -> list[str]:
    return sorted(_load_client_registry().keys())


def _get_client_entry(client_key: str) -> dict:
    registry = _load_client_registry()
    entry = registry.get(client_key)
    if entry is None:
        raise UnknownClientError(
            f"Unknown client_key '{client_key}'. Configured: {sorted(registry.keys()) or 'none'}")
    return entry


def _fetch_client_credentials_token(entry: dict) -> tuple[str, str]:
    """POST the OAuth2 Client Credentials grant. Returns (access_token, instance_url)."""
    try:
        resp = requests.post(
            entry["token_url"],
            data={
                "grant_type": "client_credentials",
                "client_id": entry["client_id"],
                "client_secret": entry["client_secret"],
            },
            timeout=15,
        )
    except requests.exceptions.RequestException as e:
        raise MissingCredentialsError(f"Salesforce token request failed: {e}") from e
    if resp.status_code != 200:
        raise MissingCredentialsError(
            f"Salesforce token request failed ({resp.status_code}): {resp.text[:300]}")
    payload = resp.json()
    access_token = payload["access_token"]
    # Salesforce echoes the org's instance_url in the token response; prefer that,
    # fall back to the configured one if absent.
    instance_url = payload.get("instance_url") or entry["instance_url"]
    return access_token, instance_url


def get_client_credentials_token(client_key: str, force_refresh: bool = False) -> tuple[str, str]:
    """Cached per-client access token. Refreshes ~60s before expiry (or if uncached).

    force_refresh=True skips the cache and fetches a new token unconditionally —
    used by the 401 retry path in with_session() when the cached token turned
    out to be dead (e.g. revoked, or the 15-minute conservative TTL undershot
    Salesforce's actual expiry).
    """
    entry = _get_client_entry(client_key)
    cached = _token_cache.get(client_key)
    now = time.time()
    if not force_refresh and cached and cached["expires_at"] > now:
        return cached["access_token"], cached["instance_url"]

    access_token, instance_url = _fetch_client_credentials_token(entry)
    # Client Credentials tokens don't carry a reliable expires_in from Salesforce;
    # cache conservatively and let a 401 downstream force a fresh fetch next call.
    _token_cache[client_key] = {
        "access_token": access_token,
        "instance_url": instance_url,
        "expires_at": now + 15 * 60,
    }
    return access_token, instance_url


def _connect_with_client_credentials(client_key: str, force_refresh: bool = False) -> Salesforce:
    access_token, instance_url = get_client_credentials_token(client_key, force_refresh=force_refresh)
    host = instance_url.replace("https://", "").replace("http://", "").rstrip("/")
    try:
        return Salesforce(instance_url=instance_url, session_id=access_token, domain=host)
    except Exception as e:
        # Same defense-in-depth as connect()'s catch-all below: constructing
        # a Salesforce session from an already-issued token is usually safe,
        # but must never leak a raw exception out to an unhandled 500 either.
        raise SalesforceAuthenticationError(
            f"Failed to establish a Salesforce session for client_key '{client_key}': "
            f"{type(e).__name__}: {e}") from e


def _load_default_override(force: bool = False) -> dict | None:
    """Postgres-backed override for the default (no client_key) connection --
    lets /candidate/MaskProfileIndex's Settings tab rotate the
    password/security-token/Connected-App creds without a Railway redeploy.

    Returns None if unset, or if Postgres is unreachable/unconfigured (never
    raises -- a DB hiccup degrades to 'fall back to the static env vars',
    not an outage of every no-client_key /mask call). SF_USERNAME is
    deliberately NOT part of this override; it stays an env var."""
    global _default_override_cache, _default_override_loaded, _default_override_cache_at
    now = time.time()
    if not force and _default_override_loaded and (now - _default_override_cache_at) < _DEFAULT_OVERRIDE_CACHE_TTL:
        return _default_override_cache

    override = None
    if db.is_configured():
        try:
            row = db.get_default_credentials()
            if row is not None:
                override = {
                    "password": crypto_util.decrypt_secret(row["encrypted_password"]),
                    "client_id": (crypto_util.decrypt_secret(row["encrypted_client_id"])
                                  if row["encrypted_client_id"] else None),
                    "client_secret": (crypto_util.decrypt_secret(row["encrypted_client_secret"])
                                       if row["encrypted_client_secret"] else None),
                    "login_host": row["login_host"],
                }
        except Exception:
            override = None

    _default_override_cache = override
    _default_override_loaded = True
    _default_override_cache_at = now
    return override


def invalidate_default_override_cache() -> None:
    """Called after POST /candidate/settings writes so the next connect() in
    this process reflects it immediately, without waiting out the TTL."""
    global _default_override_cache, _default_override_loaded, _default_override_cache_at
    _default_override_cache = None
    _default_override_loaded = False
    _default_override_cache_at = 0.0


def _domain(value: str | None) -> str:
    """The simple-salesforce host prefix for `value`.

    simple-salesforce builds https://{domain}.salesforce.com out of this, so it
    wants "login" or "test", not a word describing the org. The deployed
    configuration sets SF_DOMAIN="Live", which resolves to nothing and fails
    every connection with a DNS error rather than an auth error; the same
    spelling arrives from the Settings tab. Production is "login", whatever it
    is called.
    """
    value = (value or "").strip()
    if not value or value.lower() in ("live", "prod", "production", "login"):
        return "login"
    if value.lower() in ("test", "sandbox"):
        return "test"
    return value


def connect(client_key: str | None = None, force_refresh: bool = False) -> Salesforce:
    if client_key:
        # A client_key only means something when a multi-client registry has
        # been set up. With none configured there is exactly one org this
        # service can talk to -- the one in the environment -- so a key names
        # it rather than contradicting it.
        #
        # Rejecting it instead cost a long hunt: the Apex sends
        # UserInfo.getOrganizationId() as the client_key on every call, so a
        # single-tenant deployment had every batch refused with "Unknown
        # client_key ... Configured: none" while its own credentials sat
        # working in the environment.
        if not _load_client_registry():
            logger.info("client_key %r ignored: no client registry is "
                        "configured, using the default credentials", client_key)
        else:
            return _connect_with_client_credentials(
                client_key, force_refresh=force_refresh)

    override = _load_default_override(force=force_refresh)
    try:
        if override is not None:
            username = os.environ.get("SF_USERNAME", "").strip()
            if not username:
                raise MissingCredentialsError(
                    "Salesforce credentials not configured. Missing: SF_USERNAME "
                    "(the Settings-tab-stored password/creds need SF_USERNAME set "
                    "in the environment alongside them).")
            domain = _domain(override["login_host"])
            if override["client_id"] and override["client_secret"]:
                return Salesforce(username=username, password=override["password"],
                                  consumer_key=override["client_id"], consumer_secret=override["client_secret"],
                                  domain=domain)
            # No Connected App creds stored -- plain username/password login. The
            # Settings-tab form tells the caller to concatenate the security token
            # into the password themselves, so security_token="" here (simple-
            # salesforce just concatenates password + security_token internally;
            # "" is a no-op when the token is already part of the password).
            return Salesforce(username=username, password=override["password"],
                              security_token="", domain=domain)

        domain = _domain(os.environ.get("SF_DOMAIN"))
        if os.environ.get("SF_CONSUMER_KEY"):
            c = _require("SF_USERNAME", "SF_PASSWORD", "SF_CONSUMER_KEY", "SF_CONSUMER_SECRET")
            return Salesforce(username=c["SF_USERNAME"], password=c["SF_PASSWORD"],
                              consumer_key=c["SF_CONSUMER_KEY"], consumer_secret=c["SF_CONSUMER_SECRET"],
                              domain=domain)
        c = _require("SF_USERNAME", "SF_PASSWORD", "SF_SECURITY_TOKEN")
        return Salesforce(username=c["SF_USERNAME"], password=c["SF_PASSWORD"],
                          security_token=c["SF_SECURITY_TOKEN"], domain=domain)
    except MissingCredentialsError:
        raise  # deliberate control-flow signal, not a connection failure -- let it propagate as-is
    except SalesforceAuthenticationFailed as e:
        source = "the Settings-tab-stored default connection" if override is not None else "the configured (env var) credentials"
        raise SalesforceAuthenticationError(
            f"Salesforce rejected {source}: {e}. If this was just changed via "
            "the Settings tab, clear it with DELETE /candidate/settings to "
            "fall back to the working env-var credentials.") from e
    except Exception as e:
        # Catch-all: this is exactly what two real production 500s came
        # from -- a bad Settings-tab-saved credential combo (once a wrong
        # password, once a Consumer Key/Secret pair simple_salesforce
        # rejected with a DIFFERENT exception type than
        # SalesforceAuthenticationFailed) hit a failure mode this function
        # hadn't anticipated, and it propagated all the way to an unhandled
        # 500 on /mask and /mask/batch. Connecting to Salesforce must never
        # raise anything but this module's own exception types -- any other
        # failure (a library bug, a network error, a malformed Connected
        # App config, anything) gets wrapped here instead of leaking out raw.
        source = "the Settings-tab-stored default connection" if override is not None else "the configured (env var) credentials"
        raise SalesforceAuthenticationError(
            f"Failed to connect to Salesforce using {source}: {type(e).__name__}: {e}. "
            "If this was just changed via the Settings tab, clear it with "
            "DELETE /candidate/settings to fall back to the working env-var credentials.") from e


class SessionExpiredError(RuntimeError):
    """Raised when a raw VersionData download (bypasses simple_salesforce's exception
    mapping) gets a 401. Caught by with_session() the same way as SalesforceExpiredSession."""


# Exceptions that mean "the session died, not that the request was invalid" --
# public so callers doing their own per-item error handling around with_session()
# (e.g. the /mask/batch loop) can distinguish "retry the whole operation" from
# "this one item legitimately failed."
SESSION_EXPIRED_ERRORS = (SalesforceExpiredSession, SessionExpiredError)


#: What a Salesforce failure looks like when the right response is to try
#: again in a moment. Measured, not imagined -- these are the three seen in a
#: week of live runs, all of them at the login step and all of them with the
#: org perfectly healthy either side:
#:
#:     Authentication failed (code: 503): We are down for maintenance
#:     Authentication failed (code: unknown_error): retry your request
#:     Authentication failed (code: 504): upstream request timeout
#:
#: Matched on these signatures rather than on the exception type, because
#: simple-salesforce reports a maintenance window and a wrong password as the
#: same class. That distinction is the whole point: a wrong password retried
#: three times is still a wrong password, and INVALID_LOGIN deliberately
#: matches nothing here.
_TRANSIENT_SIGNS = (
    "code: 502", "code: 503", "code: 504",
    "down for maintenance", "retry your request", "upstream request time",
    "server is busy", "temporarily unavailable", "request_limit_exceeded",
)

#: How many times a transient failure is tried in total, and how long the
#: wait grows between attempts. Small: this is for riding out a blip of a few
#: seconds, not for waiting out an outage -- one item in twenty failed this
#: way on a live 20-resume run, which at 100 resumes is five lost to nothing
#: but bad luck.
RETRY_ATTEMPTS = int(os.environ.get("SF_RETRY_ATTEMPTS", "3"))
RETRY_BACKOFF = float(os.environ.get("SF_RETRY_BACKOFF", "1.5"))


def is_transient(exc: BaseException) -> bool:
    """Is `exc` a Salesforce blip rather than a real answer?

    Conservative by design. Anything not recognised here is treated as final,
    because retrying a permanent failure -- a Job Applicant with no resume, a
    document that will not convert, a rejected password -- only spends
    Salesforce API calls to arrive at the same place.
    """
    if isinstance(exc, (ResumeNotFoundError, MissingCredentialsError,
                        UnknownClientError)):
        return False
    text = f"{exc}".lower()
    if "invalid_login" in text or "invalid_grant" in text:
        return False                      # a real credential problem
    return any(sign in text for sign in _TRANSIENT_SIGNS)


def with_session(fn: Callable[[Salesforce], T], client_key: str | None = None,
                 attempts: int | None = None) -> T:
    """Run fn(sf) against a fresh/cached Salesforce session, retrying once on a
    dead session and a few times on a transient failure.

    The client-credentials token cache uses a conservative fixed TTL (Salesforce
    doesn't reliably return expires_in for that grant), so a cached token can go
    stale before its cache entry does. Rather than let that surface as an
    opaque failure on whatever call happened to hit it, this retries the whole
    operation once with a forced-fresh token. fn should be idempotent up to the
    point of failure -- true here since every sf_client operation either reads
    or does a single atomic Salesforce write.

    The same idempotence is what makes the transient retry safe. Salesforce
    goes briefly unavailable often enough to matter in bulk -- one item in
    twenty on a live 20-resume run -- and at that rate a hundred resumes lose
    five to nothing but timing, with nobody watching to re-run them. Only
    failures is_transient() recognises are retried; everything else is
    returned as the answer it is, immediately.
    """
    total = RETRY_ATTEMPTS if attempts is None else attempts
    for attempt in range(1, max(1, total) + 1):
        try:
            sf = connect(client_key=client_key)
            try:
                return fn(sf)
            except SESSION_EXPIRED_ERRORS:
                sf = connect(client_key=client_key, force_refresh=True)
                return fn(sf)
        except Exception as e:
            if attempt >= total or not is_transient(e):
                raise
            # A blip at the login step leaves a cached token that may itself
            # be the problem, so the next attempt reconnects from scratch.
            time.sleep(RETRY_BACKOFF * attempt)
    raise AssertionError("unreachable")        # pragma: no cover


def creds_configured(client_key: str | None = None) -> bool:
    try:
        connect_kwargs_present(client_key=client_key)
        return True
    except (MissingCredentialsError, UnknownClientError):
        return False


def connect_kwargs_present(client_key: str | None = None) -> None:
    if client_key and _load_client_registry():
        _get_client_entry(client_key)  # raises UnknownClientError if absent
        return
    # A client_key with no registry behind it falls through to the default
    # credentials, exactly as connect() does -- see the note there.
    if _load_client_registry():
        return  # at least one multi-client entry configured, no client_key required to report "configured"
    if _load_default_override() is not None and os.environ.get("SF_USERNAME", "").strip():
        return  # Settings-tab override present, alongside the required SF_USERNAME
    if os.environ.get("SF_CONSUMER_KEY"):
        _require("SF_USERNAME", "SF_PASSWORD", "SF_CONSUMER_KEY", "SF_CONSUMER_SECRET")
    else:
        _require("SF_USERNAME", "SF_PASSWORD", "SF_SECURITY_TOKEN")


# ── Dynamic client-org registration (Postgres-backed) ───────────────────────

def registry_backend() -> str:
    """"db+env" if Postgres is provisioned, else "env-only" -- surfaced on
    /health so operators can confirm the DB is wired without hitting /admin."""
    return "db+env" if db.is_configured() else "env-only"


def register_client(client_key: str, client_id: str, client_secret: str,
                    token_url: str, instance_url: str,
                    allow_overwrite: bool = True) -> None:
    """Persist a client org's Connected App credentials to Postgres.

    allow_overwrite=False makes this create-only -- used by the self-service
    registration route (gated by MASK_API_KEY, reachable by the client
    themselves) so a resubmission can't clobber another org's already-working
    credentials, only fail loudly with ClientAlreadyRegisteredError. The
    admin route (gated by the separate, higher-privilege ADMIN_API_KEY) calls
    this with allow_overwrite=True to support credential rotation.
    """
    client_key = _safe_id(client_key, "client_key")
    missing = [n for n, v in (
        ("client_id", client_id), ("client_secret", client_secret),
        ("token_url", token_url), ("instance_url", instance_url),
    ) if not v]
    if missing:
        raise MissingCredentialsError("Missing required field(s): " + ", ".join(missing))
    if not db.is_configured():
        raise PostgresNotConfiguredError(
            "Postgres isn't provisioned on this deployment (DATABASE_URL unset) "
            "-- dynamic client registration is unavailable. Use SF_CLIENTS_JSON instead.")

    if not allow_overwrite and db.get_entry(client_key) is not None:
        raise ClientAlreadyRegisteredError(
            f"client_key '{client_key}' is already registered.")

    encrypted = crypto_util.encrypt_secret(client_secret)
    db.upsert_entry(client_key, client_id, encrypted, token_url, instance_url)
    invalidate_registry_cache()


def register_default_credentials(password: str | None, client_id: str | None, client_secret: str | None,
                                 login_host: str) -> None:
    """Persist the default (no client_key) connection's password/security-token
    (caller concatenates the token into password themselves) and optional
    Connected App Consumer Key/Secret to Postgres, encrypted.

    Used by POST /candidate/settings so the /candidate/MaskProfileIndex
    "User Settings" tab can rotate these without a Railway redeploy.
    SF_USERNAME is NOT stored here -- it stays an env var; this only
    overrides password/token/consumer-key/secret/domain.

    password/client_id/client_secret are each independently optional ON A
    RESAVE: a blank value means "keep whatever's already stored for this
    field" (resolved from the existing row, never re-sent to the browser --
    the password/secret are write-only client-side by design), so the
    Settings tab lets someone fix just the environment, or add a Connected
    App, without having to re-enter a password they already saved
    correctly. If nothing is stored yet, password is still required (there
    is nothing to "keep"). client_id/client_secret remain an all-or-nothing
    pair when explicitly provided, but blank+blank always means "keep
    existing" rather than "clear it" -- clearing the whole override is what
    DELETE /candidate/settings is for.
    """
    if not login_host:
        raise MissingCredentialsError("Missing required field: login_host")
    if bool(client_id) != bool(client_secret):
        raise MissingCredentialsError(
            "client_key and client_secret must be provided together, or both left blank.")
    if not db.is_configured():
        raise PostgresNotConfiguredError(
            "Postgres isn't provisioned on this deployment (DATABASE_URL unset) "
            "-- dynamic credential rotation is unavailable. Set SF_PASSWORD / "
            "SF_SECURITY_TOKEN (and SF_CONSUMER_KEY / SF_CONSUMER_SECRET if "
            "applicable) via Railway env instead.")

    existing = db.get_default_credentials()

    if password:
        encrypted_password = crypto_util.encrypt_secret(password)
    elif existing is not None:
        encrypted_password = existing["encrypted_password"]
    else:
        raise MissingCredentialsError("Missing required field: password (nothing saved yet to keep)")

    if client_id and client_secret:
        encrypted_client_id = crypto_util.encrypt_secret(client_id)
        encrypted_client_secret = crypto_util.encrypt_secret(client_secret)
    elif existing is not None:
        encrypted_client_id = existing["encrypted_client_id"]
        encrypted_client_secret = existing["encrypted_client_secret"]
    else:
        encrypted_client_id = None
        encrypted_client_secret = None
    db.upsert_default_credentials(encrypted_password, encrypted_client_id, encrypted_client_secret, login_host)
    invalidate_default_override_cache()


def remove_client(client_key: str) -> bool:
    """Delete a Postgres-backed client org entry. Returns whether one existed.
    Does not touch SF_CLIENTS_JSON entries -- those aren't DB-managed."""
    if not db.is_configured():
        raise PostgresNotConfiguredError(
            "Postgres isn't provisioned on this deployment (DATABASE_URL unset).")
    deleted = db.delete_entry(client_key)
    invalidate_registry_cache()
    return deleted


def default_credentials_status() -> dict:
    """Non-destructive status check for the default-connection override --
    NEVER includes the password or Consumer Secret. Backs GET
    /candidate/settings, added because there was previously no way to
    confirm whether a Settings-tab save actually persisted short of the
    destructive DELETE (which reports "existed" only by removing it)."""
    override = _load_default_override(force=True)
    if override is None:
        return {"configured": False, "login_host": None, "has_client_credentials": False}
    return {
        "configured": True,
        "login_host": override["login_host"],
        "has_client_credentials": bool(override["client_id"] and override["client_secret"]),
    }


def remove_default_credentials() -> bool:
    """Clear the default-connection override (POST /candidate/settings)
    so connect() falls back to the static SF_* env vars again. Returns
    whether an override existed. The DB override always wins over env vars
    while present, so this is the only way back to env-var-only mode short
    of hand-deleting the row -- needed the moment a bad Settings-tab save
    (wrong password, garbage Consumer Key/Secret) breaks the live
    connection until it's cleared."""
    if not db.is_configured():
        raise PostgresNotConfiguredError(
            "Postgres isn't provisioned on this deployment (DATABASE_URL unset).")
    deleted = db.delete_default_credentials()
    invalidate_default_override_cache()
    return deleted


def list_registered_clients() -> list[dict]:
    """Admin-listing view of the merged registry, secrets never included.
    [{client_key, client_id, token_url, instance_url, source: "db"|"env"}, ...]
    Additive -- does not change list_client_keys()'s existing list[str] shape."""
    env_entries = _load_env_registry()
    db_entries = {}
    if db.is_configured():
        try:
            db_entries = db.list_entries()
        except Exception:
            db_entries = {}

    out: list[dict] = []
    for key in sorted(set(env_entries) | set(db_entries)):
        source = "db" if key in db_entries else "env"
        entry = db_entries.get(key) or env_entries[key]
        out.append({
            "client_key": key,
            "client_id": entry["client_id"],
            "token_url": entry["token_url"],
            "instance_url": entry["instance_url"],
            "source": source,
        })
    return out


# ── Client (Account) resolution ─────────────────────────────────────────────

# RecruitChamp's managed package (SCSCHAMPS__) puts the client Account lookup
# directly on the Job Applicant join row (Job x Candidate) — the recruiter's
# "click Job Id -> joined requirements + eligible professionals" page already
# has this in view, so the mask button only needs to pass job_applicant_id and
# the service resolves the client itself for the per-client watermark.
_JOB_APPLICANT_OBJECT = "SCSCHAMPS__Job_Applicant__c"
_JOB_APPLICANT_ACCOUNT_FIELD = "SCSCHAMPS__Account__c"


def resolve_account_id(job_applicant_id: str, sf: Salesforce | None = None) -> str | None:
    """Look up the client Account Id from a Job Applicant record.

    Returns None (never raises) if the field is blank or the record can't be
    read — callers should fall back to the global/text watermark in that case,
    same as when no account_id is supplied at all.
    """
    job_applicant_id = _safe_id(job_applicant_id, "job_applicant_id")
    sf = sf or connect()
    try:
        res = sf.query(
            f"SELECT {_JOB_APPLICANT_ACCOUNT_FIELD} FROM {_JOB_APPLICANT_OBJECT} "
            f"WHERE Id = '{job_applicant_id}' LIMIT 1")
        recs = res.get("records", [])
        if not recs:
            return None
        return recs[0].get(_JOB_APPLICANT_ACCOUNT_FIELD) or None
    except Exception:
        return None


def fetch_job_applicant_name(job_applicant_id: str, sf: Salesforce | None = None) -> str | None:
    """Look up the Job Applicant's human-readable Name (the SCSCHAMPS
    auto-number, e.g. "JA-26469") -- display-only convenience for the
    /candidate/MaskProfileIndex results table, which otherwise only has the
    raw Salesforce Id to show. Purely additive: masking itself never uses
    this value, only job_applicant_id (the real Id) -- if this lookup fails
    or the record has no Name, the frontend falls back to showing the raw
    Id, exactly as before this existed. Never raises -- unlike resolve_account_id/
    resolve_contact_id, the Id validation is deliberately inside the try below:
    this is called unguarded at the very top of _mask_one, before job_applicant_id
    has been through fetch_resume_pdf's own InvalidIdError handling, so a
    malformed Id here must not blow up with an uncaught 500."""
    try:
        job_applicant_id = _safe_id(job_applicant_id, "job_applicant_id")
        sf = sf or connect()
        res = sf.query(f"SELECT Name FROM {_JOB_APPLICANT_OBJECT} WHERE Id = '{job_applicant_id}' LIMIT 1")
        recs = res.get("records", [])
        if not recs:
            return None
        return recs[0].get("Name") or None
    except Exception as e:
        # Deliberately still never raises (see docstring) -- but log so a
        # real, recurring cause (bad field/object name, FLS, session issue)
        # is visible in Railway logs instead of silently always falling
        # back to the raw Id with no way to tell why.
        logger.warning("fetch_job_applicant_name(%r) failed: %s: %s",
                        job_applicant_id, type(e).__name__, e)
        return None


# ── Resume PDF ──────────────────────────────────────────────────────────────

_JOB_APPLICANT_CONTACT_FIELD = "SCSCHAMPS__Contact_Talent__c"

_RESUME_EXT_PRIORITY = ("pdf", "docx", "doc")

#: upload_masked_pdf() writes its result back as "masked_<job_applicant_id>.pdf"
#: linked to the SAME Job Applicant the resume was just read from. That output
#: is a .pdf and it is newer than the source, so on the next run it wins the
#: "newest usable file" contest and gets masked instead of the real resume.
#:
#: Confirmed on live data (JA-25368, JA-25599, JA-26461): every one had the
#: masked output as its newest linked file, and re-masking redacted 0 regions
#: because the PII had already been removed from it. JA-25599 still had its
#: real resume sitting alongside; the masked copy simply outranked it by date.
#:
#: The damage is not a wasted pass. Because the pipeline no longer sees the
#: original, re-running can never repair a record: whatever the first run got
#: wrong is frozen in, and every later run reproduces it byte for byte. That
#: is what made a fixed bug look like it was still happening.
MASKED_OUTPUT_PREFIX = "masked_"


def _is_masked_output(name: str | None) -> bool:
    return str(name or "").lower().startswith(MASKED_OUTPUT_PREFIX)


def resolve_contact_id(job_applicant_id: str, sf: Salesforce | None = None) -> str | None:
    """Look up the related candidate Contact (SCSCHAMPS__Contact_Talent__c)
    from a Job Applicant record -- confirmed against live data as where the
    actual resume file usually lives (legacy Attachment), not the Job
    Applicant record itself. Returns None (never raises) if blank/unreadable."""
    job_applicant_id = _safe_id(job_applicant_id, "job_applicant_id")
    sf = sf or connect()
    try:
        res = sf.query(
            f"SELECT {_JOB_APPLICANT_CONTACT_FIELD} FROM {_JOB_APPLICANT_OBJECT} "
            f"WHERE Id = '{job_applicant_id}' LIMIT 1")
        recs = res.get("records", [])
        if not recs:
            return None
        return recs[0].get(_JOB_APPLICANT_CONTACT_FIELD) or None
    except Exception:
        return None


# Fields checked for structured PII, in this order. Confirmed against real
# candidate data: standard Phone/MobilePhone/HomePhone/OtherPhone are
# consistently blank on this org -- the actual phone number lives in the
# custom PhoneNumber__c field instead. Email is the standard field and is
# reliably populated. Included as a safety net for orgs/records that do use
# the standard fields, or an alternate-email field.
_CONTACT_PII_FIELDS = (
    "Phone", "MobilePhone", "HomePhone", "OtherPhone", "PhoneNumber__c",
    "SCSCHAMPS__PhoneNumber__c", "SCSCHAMPS__AlternatePhoneNumber__c",
    "Email", "SCSCHAMPS__AlternateEmail__c",
)


def fetch_contact_pii_strings(contact_id: str, sf: Salesforce | None = None) -> list[str]:
    """Structured PII (phone, email) from the candidate's Contact -- the
    name is no longer masked, so it is not read. Contact values come from the
    record -- far more reliable than regex-scanning the resume's extracted
    text (detect_pii() in server.py). Confirmed against real candidates: a
    resume using a template with the phone/email in a text box or Word
    content control (e.g. Microsoft's built-in "Contoso" template) can
    extract with those fields silently blank or garbled, while the
    candidate's real email/phone still sit right here on the Contact,
    completely unmasked in that scenario if this weren't checked.

    Returns [] (never raises) if the Contact can't be read or has none of
    _CONTACT_PII_FIELDS populated -- caller should still fall back to
    detect_pii() in that case, not treat this as authoritative on its own.
    """
    contact_id = _safe_id(contact_id, "contact_id")
    sf = sf or connect()
    try:
        fields = ", ".join(_CONTACT_PII_FIELDS)
        res = sf.query(f"SELECT {fields} FROM Contact WHERE Id = '{contact_id}' LIMIT 1")
        recs = res.get("records", [])
        if not recs:
            return []
        rec = recs[0]
        out: list[str] = []
        seen: set[str] = set()
        for field in _CONTACT_PII_FIELDS:
            value = rec.get(field)
            if value and value not in seen:
                seen.add(value)
                out.append(value)
        return out
    except Exception:
        return []


def fetch_contact_profile(job_applicant_id: str, fields: tuple[str, ...],
                          sf: Salesforce | None = None) -> dict:
    """The candidate Contact's `fields`, for building a resume when there is
    none on file (app/template_resume.py). Fields this org's Contact does not
    have are skipped rather than failing the query -- the list covers custom
    fields that not every org carries. Returns {} (never raises) if the
    Contact can't be resolved or read."""
    sf = sf or connect()
    contact_id = resolve_contact_id(job_applicant_id, sf=sf)
    if not contact_id:
        return {}
    try:
        available = {f["name"] for f in sf.Contact.describe()["fields"]}
        wanted = [f for f in fields if f in available]
        if not wanted:
            return {}
        res = sf.query(f"SELECT {', '.join(wanted)} FROM Contact WHERE Id = '{contact_id}' LIMIT 1")
        recs = res.get("records", [])
        if not recs:
            return {}
        return {f: recs[0].get(f) for f in wanted}
    except Exception as e:
        logger.warning("fetch_contact_profile(%r) failed: %s: %s",
                       job_applicant_id, type(e).__name__, e)
        return {}


def _pick_by_extension(records: list[dict], ext_of,
                       seen: list | None = None) -> tuple[dict, str] | None:
    """From a list of file-like records, pick the best one by
    _RESUME_EXT_PRIORITY (pdf first, then docx, then doc); anything else
    (jpg, png, etc.) is ignored -- not a resume format this service
    understands. Returns (record, extension) or None if nothing usable.
    Every file that is not this service's own output is appended to `seen`."""
    ranked = []
    for r in records:
        # Never accept this service's own output as a source resume.
        if _is_masked_output(r.get("Title") or r.get("Name")):
            continue
        if seen is not None:
            seen.append(r)
        ext = ext_of(r)
        if ext in _RESUME_EXT_PRIORITY:
            ranked.append((_RESUME_EXT_PRIORITY.index(ext), r, ext))
    if not ranked:
        return None
    ranked.sort(key=lambda t: t[0])
    _, record, ext = ranked[0]
    return record, ext


def _fetch_content_version(sf: Salesforce, parent_id: str,
                           seen: list | None = None) -> tuple[bytes, str] | None:
    """Modern Files: latest ContentVersion linked to parent_id, if any usable one exists."""
    links = sf.query(
        "SELECT ContentDocumentId FROM ContentDocumentLink "
        f"WHERE LinkedEntityId = '{parent_id}' ORDER BY SystemModstamp DESC")
    doc_ids = [r["ContentDocumentId"] for r in links.get("records", [])]
    if not doc_ids:
        return None
    in_list = ",".join(f"'{d}'" for d in doc_ids)
    versions = sf.query(
        "SELECT Id, VersionData, FileExtension, Title, ContentDocumentId, CreatedDate "
        f"FROM ContentVersion WHERE ContentDocumentId IN ({in_list}) AND IsLatest = true "
        "ORDER BY CreatedDate DESC")
    records = versions.get("records", [])
    picked = _pick_by_extension(records, lambda r: (r.get("FileExtension") or "").lower(), seen)
    if picked is None:
        return None
    record, ext = picked
    return _download_version_data(sf, record["VersionData"]), ext


def _fetch_attachment(sf: Salesforce, parent_id: str,
                      seen: list | None = None) -> tuple[bytes, str] | None:
    """Legacy Files: latest Attachment parented to parent_id, if any usable
    one exists. Confirmed against live data as where real resumes actually
    are on this org -- .Body downloads exactly like ContentVersion.VersionData
    (both are Salesforce REST sub-resource URL paths)."""
    res = sf.query(
        "SELECT Id, Name, Body, CreatedDate FROM Attachment "
        f"WHERE ParentId = '{parent_id}' ORDER BY CreatedDate DESC")
    records = res.get("records", [])

    def ext_of(r: dict) -> str:
        name = r.get("Name") or ""
        return name.rsplit(".", 1)[-1].lower() if "." in name else ""

    picked = _pick_by_extension(records, ext_of, seen)
    if picked is None:
        return None
    record, ext = picked
    return _download_version_data(sf, record["Body"]), ext


def fetch_resume_pdf(job_applicant_id: str, sf: Salesforce | None = None) -> tuple[bytes, str]:
    """Fetch the latest resume file linked to a Job Applicant record.

    Checked in priority order (first usable file wins), since real data on
    this org spans multiple storage shapes:
      1. Modern Files (ContentVersion) on the Job Applicant directly
      2. Modern Files on the related Contact (SCSCHAMPS__Contact_Talent__c)
      3. Legacy Attachment on the Job Applicant directly
      4. Legacy Attachment on the related Contact -- confirmed against live
         data as where real candidate resumes (as .docx) actually live
    Within each location, pdf > docx > doc if multiple files are present;
    anything else (images, etc.) is ignored, and so is anything named
    "masked_*" -- that is this service's own output, and re-masking it
    permanently freezes whatever the first run got wrong, because the
    original is never seen again (see MASKED_OUTPUT_PREFIX).

    Returns (file_bytes, extension) -- extension is "pdf", "docx", or "doc".
    Callers must convert non-pdf extensions before handing bytes to
    app/mask.py (PyMuPDF only opens PDFs) -- see app/docx_convert.py.
    """
    job_applicant_id = _safe_id(job_applicant_id, "job_applicant_id")
    sf = sf or connect()

    seen: list = []
    found = _fetch_content_version(sf, job_applicant_id, seen)
    if found is None:
        contact_id = resolve_contact_id(job_applicant_id, sf=sf)
        if contact_id:
            found = _fetch_content_version(sf, contact_id, seen)
        if found is None:
            found = _fetch_attachment(sf, job_applicant_id, seen)
        if found is None and contact_id:
            found = _fetch_attachment(sf, contact_id, seen)
    if found is not None:
        return found
    raise ResumeNotFoundError(f"No resume found for Job Applicant '{job_applicant_id}'.",
                              files_present=bool(seen))


# ── Watermark Image ─────────────────────────────────────────────────────────

_WATERMARK_TITLE = "ResumeWatermark"


#: Account record Ids all start with this key prefix.
_ACCOUNT_PREFIX = "001"

#: Downloaded watermark images, keyed by (instance, account_id), for this many
#: seconds. A batch for one client asks for the same logo once per resume --
#: two or three SOQL queries and a download each time. An upload through this
#: service clears the cache at once; one made directly in Salesforce is picked
#: up within the TTL.
_WATERMARK_CACHE_TTL = float(os.environ.get("WATERMARK_CACHE_TTL", "120"))
_watermark_cache: dict[tuple[str, str | None], tuple[float, tuple[bytes, str] | None]] = {}
_watermark_cache_lock = threading.Lock()


def invalidate_watermark_cache() -> None:
    with _watermark_cache_lock:
        _watermark_cache.clear()


def fetch_watermark(account_id: str | None = None,
                    sf: Salesforce | None = None) -> tuple[bytes, str] | None:
    """The watermark image for a client, and where it came from.

    Returns (image_bytes, scope) -- scope "account" for a file on the client's
    own Account, "global" for the org-wide one -- or None.

    Resolution:
      1. File titled 'ResumeWatermark' linked to the Account (per-client).
      2. The org-wide one: a 'ResumeWatermark' file linked to NO Account.

    Step 2 used to take the newest 'ResumeWatermark' file anywhere in the org.
    Every per-client upload carries that same title, so for a client with no
    watermark of its own "global" meant "whichever OTHER client uploaded
    most recently", and that client's logo was stamped on this client's
    resumes -- reported as this client's own. A file attached to any Account
    belongs to that client and is never used for anyone else.
    """
    sf = sf or connect()
    key = (str(getattr(sf, "sf_instance", "")), account_id or None)
    now = time.monotonic()
    with _watermark_cache_lock:
        cached = _watermark_cache.get(key)
    if cached and now - cached[0] < _WATERMARK_CACHE_TTL:
        return cached[1]
    found = _fetch_watermark_uncached(account_id, sf)
    with _watermark_cache_lock:
        _watermark_cache[key] = (now, found)
    return found


def _fetch_watermark_uncached(account_id: str | None, sf: Salesforce) -> tuple[bytes, str] | None:
    title = _WATERMARK_TITLE

    # 1) Per-client: the watermark file on the Account itself.
    if account_id:
        safe_id = _safe_id(account_id, "account_id")
        links = sf.query(
            "SELECT ContentDocumentId FROM ContentDocumentLink "
            f"WHERE LinkedEntityId = '{safe_id}'")
        doc_ids = [r["ContentDocumentId"] for r in links.get("records", [])]
        if doc_ids:
            in_list = ",".join(f"'{d}'" for d in doc_ids)
            res = sf.query(
                "SELECT Id, VersionData FROM ContentVersion "
                f"WHERE ContentDocumentId IN ({in_list}) AND Title = '{title}' "
                "AND IsLatest = true ORDER BY CreatedDate DESC LIMIT 1")
            recs = res.get("records", [])
            if recs:
                return _download_version_data(sf, recs[0]["VersionData"]), "account"

    # 2) Org-wide: a 'ResumeWatermark' that no client Account owns.
    res = sf.query(
        "SELECT Id, VersionData, ContentDocumentId FROM ContentVersion "
        f"WHERE Title = '{title}' AND IsLatest = true ORDER BY CreatedDate DESC LIMIT 50")
    recs = res.get("records", [])
    if not recs:
        return None
    in_list = ",".join(f"'{r['ContentDocumentId']}'" for r in recs)
    links = sf.query(
        "SELECT ContentDocumentId, LinkedEntityId FROM ContentDocumentLink "
        f"WHERE ContentDocumentId IN ({in_list})")
    owned = {l["ContentDocumentId"] for l in links.get("records", [])
             if str(l.get("LinkedEntityId") or "").startswith(_ACCOUNT_PREFIX)}
    for r in recs:
        if r["ContentDocumentId"] not in owned:
            return _download_version_data(sf, r["VersionData"]), "global"
    return None


def fetch_watermark_png(account_id: str | None = None,
                        sf: Salesforce | None = None) -> bytes | None:
    """fetch_watermark() without the scope: just the image bytes, or None."""
    found = fetch_watermark(account_id=account_id, sf=sf)
    return found[0] if found else None


def upload_watermark_image(account_id: str, image_bytes: bytes,
                           filename: str = "watermark.png",
                           sf: Salesforce | None = None) -> str:
    """Upload a custom watermark image as a Salesforce File on the Account record.

    The file is titled 'ResumeWatermark' so fetch_watermark_png() finds it.
    Upload a new version to swap the logo. Returns the new ContentVersion Id.

    Args:
        account_id: Salesforce Account Id (the watermark is per-client).
        image_bytes: PNG/JPEG bytes of the watermark image.
        filename: Display filename (default watermark.png).
        sf: Optional Salesforce connection.

    Returns:
        ContentVersion Id of the uploaded file.
    """
    sf = sf or connect()
    encoded = base64.b64encode(image_bytes).decode("ascii")
    created = sf.ContentVersion.create({
        "Title": _WATERMARK_TITLE,
        "PathOnClient": filename,
        "VersionData": encoded,
        "FirstPublishLocationId": account_id,
    })
    invalidate_watermark_cache()
    return created["id"]


# ── Masked PDF Upload ───────────────────────────────────────────────────────

def upload_masked_pdf(job_applicant_id: str, pdf_bytes: bytes, filename: str,
                      sf: Salesforce | None = None) -> str:
    """Create a new ContentVersion with the masked PDF, linked to the record."""
    sf = sf or connect()
    title = filename[:-4] if filename.lower().endswith(".pdf") else filename
    encoded = base64.b64encode(pdf_bytes).decode("ascii")
    created = sf.ContentVersion.create({
        "Title": title,
        "PathOnClient": filename,
        "VersionData": encoded,
        "FirstPublishLocationId": job_applicant_id,
    })
    return created["id"]


def masked_file_url(content_version_id: str, sf: Salesforce | None = None) -> str | None:
    """A Salesforce URL a recruiter can open to read the masked resume.

    Links to the ContentDocument rather than the ContentVersion: the document
    URL keeps working when a newer version is added, and it opens Salesforce's
    own file preview instead of forcing a download.

    Returns None (never raises) if the lookup fails -- a missing link is a
    cosmetic loss on the results table, not a reason to fail a mask that has
    already been written back to Salesforce successfully.
    """
    sf = sf or connect()
    try:
        safe_id = _safe_id(content_version_id, "content_version_id")
        res = sf.query(
            f"SELECT ContentDocumentId FROM ContentVersion WHERE Id = '{safe_id}' LIMIT 1")
        recs = res.get("records", [])
        if not recs:
            return None
        doc_id = recs[0].get("ContentDocumentId")
        if not doc_id:
            return None
        return f"https://{sf.sf_instance}/lightning/r/ContentDocument/{doc_id}/view"
    except Exception:
        return None


def watermark_configured(account_id: str | None = None,
                         sf: Salesforce | None = None) -> dict:
    """Whether a watermark image exists, and where it was found.

    Drives the frontend's watermark panel, which has to be able to say "no
    watermark configured -- masked resumes will carry none" rather than
    implying one is in use.
    """
    try:
        found = fetch_watermark(account_id=account_id, sf=sf)
        if found:
            return {"configured": True, "scope": found[1], "bytes": len(found[0])}
        return {"configured": False, "scope": "none", "bytes": 0}
    except Exception as e:
        return {"configured": False, "scope": "unknown", "bytes": 0,
                "detail": type(e).__name__}


# ── Internal ────────────────────────────────────────────────────────────────

def _download_version_data(sf: Salesforce, version_data_path: str) -> bytes:
    url = f"https://{sf.sf_instance}{version_data_path}"
    resp = sf.session.get(url, headers={"Authorization": f"Bearer {sf.session_id}"})
    # This is a raw requests call, not routed through simple_salesforce's REST
    # helpers, so a dead session surfaces as a plain 401 here instead of
    # SalesforceExpiredSession -- translate it so with_session()'s retry catches it.
    if resp.status_code == 401:
        raise SessionExpiredError(f"Session expired downloading {version_data_path}")
    resp.raise_for_status()
    return resp.content