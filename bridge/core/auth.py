"""Unified authentication & Companion session cookie enforcement for Gemini Web Bridge."""

from __future__ import annotations

import hashlib
import hmac
import os
from typing import Any, Dict
from urllib.parse import urlparse

from fastapi import HTTPException, Request

COMPANION_COOKIE_NAME = "gwb_session"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "testclient", "testserver"}


def derive_companion_session_token(bridge_token: str) -> str:
    """Derive a deterministic HttpOnly session cookie value bound to the local bridge token."""
    return hmac.new(
        bridge_token.encode("utf-8"),
        b"gwb-companion-session-v1",
        hashlib.sha256,
    ).hexdigest()


def extract_request_token(request: Request) -> str:
    key = request.headers.get("x-goog-api-key") or ""
    if not key:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            key = auth[7:].strip()
    if not key:
        key = request.query_params.get("key") or ""
    return key.strip()


def has_valid_bridge_credentials(request: Request, expected_token: str) -> bool:
    """Return True when request carries a valid bridge API key OR Companion HttpOnly session cookie."""
    if not expected_token:
        return False
    supplied = extract_request_token(request)
    if supplied and hmac.compare_digest(supplied, expected_token):
        return True
    cookie_val = (request.cookies.get(COMPANION_COOKIE_NAME) or "").strip()
    if cookie_val:
        expected_cookie = derive_companion_session_token(expected_token)
        if hmac.compare_digest(cookie_val, expected_cookie):
            return True
    return False


def verify_bridge_auth(request: Request, expected_token: str) -> None:
    """Strictly require valid bridge token or Companion session cookie (401 on failure)."""
    if not has_valid_bridge_credentials(request, expected_token):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing bridge API key (provide x-goog-api-key, Authorization: Bearer, or valid session cookie).",
        )


def _is_loopback_client(request: Request) -> bool:
    client = request.client
    if client is None or not client.host:
        return False
    return client.host in _LOOPBACK_HOSTS


def _is_same_local_origin(request: Request) -> bool:
    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        return True
    if origin.startswith("chrome-extension://"):
        return True
    try:
        parsed = urlparse(origin)
        return (parsed.hostname or "").lower() in _LOOPBACK_HOSTS
    except Exception:
        return False


def is_strict_local_auth_enabled(config: Dict[str, Any]) -> bool:
    env_flag = os.environ.get("GWB_STRICT_API_AUTH", "").strip().lower()
    if env_flag in {"1", "true", "yes", "on"}:
        return True
    if bool(config.get("strict_local_api_auth")):
        return True
    host = str(config.get("host") or "127.0.0.1").strip().lower()
    return host not in _LOOPBACK_HOSTS


def _is_loopback_host_header(request: Request) -> bool:
    """Return True when the request was addressed to a loopback host (blocks DNS-rebinding)."""
    host = (request.headers.get("host") or "").strip().lower()
    if not host:
        return False
    if host.startswith("["):
        # IPv6 literal, e.g. [::1]:18765
        host = host[1:].split("]", 1)[0]
    else:
        host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return host in _LOOPBACK_HOSTS


def should_issue_companion_cookie(request: Request, config: Dict[str, Any]) -> bool:
    """Decide whether GET / may hand out the equivalent-of-API-key gwb_session cookie.

    The cookie is only safe to auto-issue to a genuinely local browser: the peer must be
    loopback, the Host header must be loopback (DNS-rebinding defence), and neither strict
    auth nor a non-loopback bind may be active. Otherwise the caller must authenticate with
    an explicit token first (``/api/companion/session``).
    """
    if is_strict_local_auth_enabled(config):
        return False
    return _is_loopback_client(request) and _is_loopback_host_header(request)


def enforce_read_api_auth(request: Request, expected_token: str, config: Dict[str, Any]) -> None:
    """Guard sensitive read-only /api/* endpoints in strict mode or on non-loopback binds.

    Reads still never leak across origins (the Origin middleware handles that), but in strict
    mode they must carry a token/cookie just like writes so an unauthenticated LAN client
    cannot enumerate media, files, conversation state, or live progress.
    """
    if not is_strict_local_auth_enabled(config):
        return
    if has_valid_bridge_credentials(request, expected_token):
        return
    raise HTTPException(
        status_code=401,
        detail="Bridge authentication required for /api/* read endpoints in strict mode.",
    )


def enforce_api_write_guard(request: Request, expected_token: str, config: Dict[str, Any]) -> None:
    """Guard mutating /api/* endpoints against cross-origin, non-loopback, or strict-mode unauthenticated calls."""
    if has_valid_bridge_credentials(request, expected_token):
        return
    if not _is_same_local_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin API write rejected without bridge credentials.")
    if not _is_loopback_client(request) or is_strict_local_auth_enabled(config):
        raise HTTPException(status_code=401, detail="Bridge authentication required for /api/* write endpoints.")
