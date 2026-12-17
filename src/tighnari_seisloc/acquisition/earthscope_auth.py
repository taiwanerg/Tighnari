"""EarthScope account tokens for FDSN downloads.

From 2026-12-15 EarthScope caps anonymous dataselect at 1 GB/day per IP; a signed-in
account gets 1 TB/day. The refresh token comes from ``es login`` then
``es user get-refresh-token`` and lives only in ``TIGHNARI_EARTHSCOPE_REFRESH_TOKEN``
in .env. Neither token is ever logged. Without a token, or if refreshing fails,
downloads continue anonymously.
"""

import logging
import threading
import time
from urllib.parse import urlparse

LOG = logging.getLogger(__name__)
TOKEN_URL = "https://login.earthscope.org/oauth/token"
# Public client id of EarthScope's own CLI/SDK (earthscope-sdk 1.11 default).
CLIENT_ID = "b9DtAFBd6QvMg761vI3YhYquNZbJX5G0"
HOSTS = {"service.earthscope.org", "service.iris.edu"}
MARGIN_S = 600
RETRY_S = 300

_lock = threading.Lock()
_state = dict(refresh=None, access=None, expires=0.0, failed_at=None)


def configure(refresh_token):
    with _lock:
        _state.update(refresh=(refresh_token or "").strip() or None, access=None, expires=0.0)
        _state["failed_at"] = None


def access_token(post=None, now=None):
    """A valid access token, refreshed ahead of expiry; None if unavailable."""
    now = time.time() if now is None else now
    with _lock:
        if not _state["refresh"]:
            return None
        if _state["access"] and now < _state["expires"] - MARGIN_S:
            return _state["access"]
        if _state["failed_at"] is not None and now - _state["failed_at"] < RETRY_S:
            return _state["access"] if now < _state["expires"] else None
        if post is None:
            import httpx

            post = httpx.post
        try:
            response = post(
                TOKEN_URL,
                data=dict(
                    grant_type="refresh_token",
                    client_id=CLIENT_ID,
                    refresh_token=_state["refresh"],
                ),
                timeout=20,
            )
            response.raise_for_status()
            body = response.json()
            _state.update(
                access=body["access_token"],
                expires=now + float(body.get("expires_in", 3600)),
                failed_at=None,
            )
            if body.get("refresh_token"):
                _state["refresh"] = body["refresh_token"]
        except Exception as exc:
            # The exception text can echo the request; log only its type and status.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            LOG.warning(
                "EarthScope 權杖更新失敗（%s%s），改以匿名下載",
                type(exc).__name__,
                f" HTTP {status}" if status else "",
            )
            _state["failed_at"] = now
            return _state["access"] if now < _state["expires"] else None
        return _state["access"]


def authorize(client):
    """Add the account token to an ObsPy FDSN client that talks to EarthScope."""
    base = getattr(client, "base_url", None)
    if not isinstance(base, str) or urlparse(base).hostname not in HOSTS:
        return client
    token = access_token()
    if token:
        client.request_headers["Authorization"] = "Bearer " + token
    return client

