from __future__ import annotations

"""Lightweight per-route rate limiting.

Implemented as a FastAPI dependency (rather than a decorator that wraps the
route function) so it never alters a route's signature — important because the
API modules use ``from __future__ import annotations``, and a signature-rewriting
decorator (e.g. slowapi's) would leave FastAPI unable to resolve the stringized
body annotations, silently turning request bodies into query params.

Keying: requests with a Bearer token bucket per session; routes open to
anonymous callers (e.g. the public POST /score) always key on client IP. Storage is in-process
memory by default (fine for the single-instance Railway deployment); set
``RATELIMIT_STORAGE_URI`` to a Redis URL if the backend is ever scaled out.
"""

import os

from fastapi import Depends, HTTPException, Request
from limits import parse
from limits.storage import storage_from_string
from limits.strategies import FixedWindowRateLimiter

_storage = storage_from_string(os.environ.get("RATELIMIT_STORAGE_URI") or "memory://")
_limiter = FixedWindowRateLimiter(_storage)


def _client_ip(request: Request) -> str:
    """Real client IP behind Railway's edge.

    The socket peer is Railway's proxy, not the visitor, so prefer the
    ``X-Real-IP`` header the edge sets. Fall back to the right-most
    ``X-Forwarded-For`` hop (earlier hops are caller-supplied), then the peer.
    """
    real_ip = request.headers.get("x-real-ip", "").strip()
    if real_ip:
        return real_ip
    hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    if hops:
        return hops[-1]
    client = request.client
    return client.host if client else "unknown"


def _client_key(request: Request, per_ip: bool = False) -> str:
    """Per-caller bucket key: Bearer token if present, else client IP.

    The token is NOT verified here. That is only safe on routes that reject bad
    tokens. Routes open to anonymous callers must pass ``per_ip=True``, or a
    caller could send a random token each time and get a fresh bucket.
    """
    if not per_ip:
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            token = auth[len("Bearer "):]
            if token:
                return f"tok:{token[-32:]}"
    return f"ip:{_client_ip(request)}"


def rate_limit(limit: str, per_ip: bool = False):
    """Return a dependency enforcing ``limit`` (e.g. "15/minute", "10/hour").

    Set ``per_ip=True`` on routes that accept anonymous callers. Buckets are
    namespaced by route path so each endpoint's limit is independent. Returns
    HTTP 429 when the limit is exceeded.
    """
    item = parse(limit)

    def _dependency(request: Request) -> None:
        key = _client_key(request, per_ip)
        route = request.scope.get("route")
        namespace = route.path if route else request.url.path
        if not _limiter.hit(item, namespace, key):
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please slow down and try again shortly.",
            )

    return Depends(_dependency)


def reset_rate_limits() -> None:
    """Clear all rate-limit counters. Intended for test isolation."""
    reset = getattr(_storage, "reset", None)
    if callable(reset):
        reset()
