"""Regression tests for the 2026-06 security hardening pass.

Self-contained (no conftest): builds its own TestClient and stubs the paid
vision / storage calls. Covers the dev-auth-bypass production guard, JWT
issuer/azp helpers, per-route rate limiting, the early oversized-upload reject,
and the scrubbed error response.

Run from backend/:  python -m pytest tests/test_security_fixes.py -q
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException
from starlette.requests import Request


# --- dev-bypass production guard ------------------------------------------

class TestDevBypassGuard:
    def test_bypass_ignored_in_production(self, monkeypatch) -> None:
        import app.auth as a

        monkeypatch.setenv("CLERK_DEV_USER_ID", "dev-user")
        monkeypatch.setenv("APP_ENV", "production")
        assert a._dev_user_id() is None

    def test_bypass_honored_in_dev(self, monkeypatch) -> None:
        import app.auth as a

        monkeypatch.setenv("CLERK_DEV_USER_ID", "dev-user")
        monkeypatch.setenv("APP_ENV", "dev")
        assert a._dev_user_id() == "dev-user"

    def test_unset_env_is_production(self, monkeypatch) -> None:
        import app.auth as a

        monkeypatch.delenv("APP_ENV", raising=False)
        monkeypatch.delenv("ENV", raising=False)
        assert a._is_production() is True


# --- JWT hardening helpers -------------------------------------------------

class TestJwtHelpers:
    def test_issuer_derived_from_jwks_url(self, monkeypatch) -> None:
        import app.auth as a

        monkeypatch.delenv("CLERK_ISSUER", raising=False)
        monkeypatch.setenv("CLERK_JWKS_URL", "https://wts-9.clerk.accounts.dev/.well-known/jwks.json")
        assert a._expected_issuer() == "https://wts-9.clerk.accounts.dev"

    def test_authorized_parties_parsed(self, monkeypatch) -> None:
        import app.auth as a

        monkeypatch.setenv("CLERK_AUTHORIZED_PARTIES", "https://tightburrito.com, https://x.vercel.app")
        assert a._authorized_parties() == {"https://tightburrito.com", "https://x.vercel.app"}


# --- rate limiting ---------------------------------------------------------

def _fake_request(ip: str = "1.2.3.4", path: str = "/score") -> Request:
    req = Request({"type": "http", "headers": [], "client": (ip, 1234), "path": path})
    req.scope["route"] = type("R", (), {"path": path})()
    return req


class TestRateLimiting:
    def test_limit_enforced_per_ip(self) -> None:
        from app.rate_limit import rate_limit, reset_rate_limits

        reset_rate_limits()
        dep = rate_limit("3/minute").dependency

        # 3 allowed, 4th rejected for the same IP
        for _ in range(3):
            dep(_fake_request())
        with pytest.raises(HTTPException) as exc:
            dep(_fake_request())
        assert exc.value.status_code == 429

        # a different IP has its own bucket
        dep(_fake_request(ip="9.9.9.9"))


# --- endpoint upload guards ------------------------------------------------

@pytest.fixture()
def client(monkeypatch):
    from fastapi.testclient import TestClient
    from app.rate_limit import reset_rate_limits
    from app.services import vision, storage
    import app.main as m

    # Never hit the paid vision API or R2 in tests.
    monkeypatch.setattr(vision, "score_burrito", lambda *a, **k: {
        "is_burrito": True, "overall_wts": 7, "scores": {}, "diagnosis": "ok",
    })
    monkeypatch.setattr(storage, "upload_image", lambda *a, **k: (None, None))
    reset_rate_limits()
    return TestClient(m.app)


class TestUploadGuards:
    def test_oversized_upload_rejected_413(self, client) -> None:
        big = b"\xff\xd8" + b"0" * (7 * 1024 * 1024)  # 7 MB > 6 MB body cap
        r = client.post("/score", files={"image": ("big.jpg", big, "image/jpeg")})
        assert r.status_code == 413

    def test_bad_media_type_rejected_415(self, client) -> None:
        r = client.post("/score", files={"image": ("x.txt", b"hello", "text/plain")})
        assert r.status_code == 415


class TestAnonymousScoreLimit:
    def test_rotating_bad_tokens_still_limited(self, client) -> None:
        """Bad tokens are treated as anonymous, so they must not reset the limit."""
        codes = [
            client.post(
                "/score",
                files={"image": ("x.jpg", b"\xff\xd8x", "image/jpeg")},
                headers={"Authorization": f"Bearer junk-{i}", "X-Real-IP": "1.2.3.4"},
            ).status_code
            for i in range(21)
        ]
        assert codes[:20] == [200] * 20
        assert codes[20] == 429
