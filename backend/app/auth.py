from __future__ import annotations

import logging
import os
from typing import Optional

import jwt
from fastapi import Depends, HTTPException, Header
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.user import User

logger = logging.getLogger(__name__)

_jwks_client: Optional[jwt.PyJWKClient] = None


def _is_production() -> bool:
    """True when running in the deployed (non-dev) environment.

    Treats anything other than an explicit dev marker as production so a
    forgotten/unset variable fails closed (auth enforced), never open.
    """
    env = os.environ.get("APP_ENV", os.environ.get("ENV", "production")).strip().lower()
    return env not in ("dev", "development", "local", "test")


def _dev_user_id() -> Optional[str]:
    """The dev-bypass user id, honored ONLY outside production.

    Without this guard, a stray ``CLERK_DEV_USER_ID`` in the Railway prod
    environment would silently disable JWT verification for every request and
    collapse the app to a single shared user.
    """
    dev_user_id = os.environ.get("CLERK_DEV_USER_ID")
    if not dev_user_id:
        return None
    if _is_production():
        logger.error(
            "CLERK_DEV_USER_ID is set in a production environment — IGNORING it. "
            "Remove this variable from the deployed environment."
        )
        return None
    return dev_user_id


def _expected_issuer() -> Optional[str]:
    """Clerk issuer URL, from CLERK_ISSUER or derived from the JWKS URL host."""
    issuer = os.environ.get("CLERK_ISSUER", "").strip()
    if issuer:
        return issuer.rstrip("/")
    jwks_url = os.environ.get("CLERK_JWKS_URL", "").strip()
    if jwks_url:
        from urllib.parse import urlsplit

        parts = urlsplit(jwks_url)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}"
    return None


def _authorized_parties() -> set:
    """Allowed `azp` values (comma-separated CLERK_AUTHORIZED_PARTIES env)."""
    raw = os.environ.get("CLERK_AUTHORIZED_PARTIES", "")
    return {p.strip() for p in raw.split(",") if p.strip()}


def _get_jwks_client() -> jwt.PyJWKClient:
    global _jwks_client
    if _jwks_client is None:
        jwks_url = os.environ.get("CLERK_JWKS_URL", "")
        if not jwks_url:
            raise ValueError("CLERK_JWKS_URL environment variable not set")
        _jwks_client = jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=3600)
    return _jwks_client


def _upsert_user(db: Session, clerk_id: str, email: Optional[str] = None) -> User:
    user = db.query(User).filter(User.clerk_id == clerk_id).first()
    if not user:
        user = User(clerk_id=clerk_id, email=email)
        db.add(user)
        db.commit()
        db.refresh(user)
    return user


def get_current_user(
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
) -> User:
    """Verify Clerk JWT and return the local User. Raises 401 if no/invalid token."""

    # Dev bypass: honored ONLY outside production (see _dev_user_id) so it can
    # never silently disable auth on the deployed backend.
    dev_user_id = _dev_user_id()
    if dev_user_id:
        return _upsert_user(db, dev_user_id, email="dev@localhost")

    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid authorization header")

    token = authorization[len("Bearer "):]

    try:
        jwks_client = _get_jwks_client()
        signing_key = jwks_client.get_signing_key_from_jwt(token)
        decode_kwargs = {
            "algorithms": ["RS256"],
            "options": {"verify_aud": False},
        }
        # Pin the issuer to our Clerk instance so a token minted by a different
        # instance can't be replayed here.
        issuer = _expected_issuer()
        if issuer:
            decode_kwargs["issuer"] = issuer
        payload = jwt.decode(token, signing_key.key, **decode_kwargs)
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError as e:
        logger.warning("Invalid JWT: %s", e)
        raise HTTPException(status_code=401, detail="Invalid token")

    # If an authorized-party allowlist is configured, enforce it (defends
    # against tokens minted for a different app on the same Clerk instance).
    allowed_parties = _authorized_parties()
    if allowed_parties:
        azp = payload.get("azp")
        if azp and azp not in allowed_parties:
            logger.warning("JWT azp %r not in authorized parties", azp)
            raise HTTPException(status_code=401, detail="Invalid token")

    clerk_id = payload.get("sub")
    if not clerk_id:
        raise HTTPException(status_code=401, detail="Token missing subject")

    return _upsert_user(db, clerk_id, email=payload.get("email"))


def get_optional_user(
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
) -> Optional[User]:
    """Return current user if a valid token is present, else None.

    Used on endpoints that allow anonymous access (e.g. POST /score).
    """
    # Dev bypass takes precedence (non-production only)
    dev_user_id = _dev_user_id()
    if dev_user_id:
        return _upsert_user(db, dev_user_id, email="dev@localhost")

    if not authorization or not authorization.startswith("Bearer "):
        return None

    try:
        return get_current_user(authorization, db)
    except HTTPException:
        return None
