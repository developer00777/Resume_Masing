"""Short-lived page tokens for the browser pages, instead of the API key.

The masking page (/candidate/MaskProfileIndex) and /popup call this service
from the browser, so whatever credential they use is readable by anyone who
can load them. They used to be handed MASK_API_KEY itself -- and both pages
are served without authentication on a public URL, so fetching either one
gave a stranger the key, and with it /watermark/upload for any client
Account (their logo on every one of that client's resumes), /candidate/settings
(the service's Salesforce credentials) and the rest.

A page now gets a token instead:

  * signed with a key derived from MASK_API_KEY, so nothing new to configure;
  * expiring (PAGE_TOKEN_TTL, default 8 hours);
  * scoped: it carries the Job Applicant Ids the page was opened for, and
    endpoints that accept it refuse records outside that selection.

Where the token comes from decides how much that buys:

  * LAUNCH token -- Salesforce asks for it server-to-server (Apex, through the
    Named Credential that already carries X-API-Key: POST /page/launch-token)
    and puts it in the page URL. Only someone Salesforce let open the page
    holds one.
  * minted on page load -- what an old Salesforce button that does not ask
    for a launch token gets. Still no API key in the page and still scoped to
    the URL's ids, but anyone can load the page and get one. Turned off with
    MASK_PAGE_REQUIRE_LAUNCH_TOKEN=1 once the updated Apex is deployed.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

PAGE_TOKEN_HEADER = "X-Page-Token"


def ttl_seconds() -> int:
    try:
        return max(60, int(os.environ.get("PAGE_TOKEN_TTL", "28800")))
    except ValueError:
        return 28800


def launch_token_required() -> bool:
    return os.environ.get("MASK_PAGE_REQUIRE_LAUNCH_TOKEN", "").strip().lower() in ("1", "true", "yes")


def _key() -> bytes | None:
    master = os.environ.get("MASK_API_KEY", "").strip()
    if not master:
        return None
    return hmac.new(master.encode(), b"resume-masking/page-token/v1", hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def mint(ids: list[str], launched: bool, ttl: int | None = None) -> str | None:
    """A token for a page opened on `ids`, or None when MASK_API_KEY is unset."""
    key = _key()
    if key is None:
        return None
    claims = {"ids": sorted({i for i in ids if i}), "launch": bool(launched),
              "exp": int(time.time()) + (ttl or ttl_seconds())}
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    sig = _b64(hmac.new(key, body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def verify(token: str | None) -> dict | None:
    """The token's claims if it is genuine and unexpired, else None."""
    key = _key()
    if key is None or not token or token.count(".") != 1:
        return None
    body, sig = token.split(".")
    want = _b64(hmac.new(key, body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(want, sig):
        return None
    try:
        claims = json.loads(_unb64(body))
    except Exception:
        return None
    if not isinstance(claims, dict) or int(claims.get("exp", 0)) < time.time():
        return None
    claims["ids"] = list(claims.get("ids") or [])
    return claims


def id_key(record_id: str) -> str:
    """Salesforce Ids compare on their first 15 characters (the 18-character
    form only adds a case-safety suffix)."""
    return (record_id or "")[:15]


def allows(claims: dict | None, record_id: str) -> bool:
    """May a page holding `claims` act on `record_id`? A token minted for a
    page opened with no selection (manual entry) carries no ids and is not
    restricted -- only possible while launch tokens are not required."""
    if claims is None:
        return True                     # authenticated with the API key itself
    ids = claims.get("ids") or []
    if not ids:
        return not claims.get("launch") and not launch_token_required()
    return id_key(record_id) in {id_key(i) for i in ids}
