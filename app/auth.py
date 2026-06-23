"""
app/auth.py
-----------
Supabase-backed authentication (login only - no self sign-up).

- login(email, password): exchanges credentials for a Supabase session
  (access + refresh token) via the anon client.
- get_current_user: FastAPI dependency that validates the Bearer access token
  on every protected request by verifying the Supabase JWT locally (HS256,
  using SUPABASE_JWT_SECRET). No network call per request.

When AUTH_ENABLED is false (e.g. local dev / unit tests) the dependency returns
an anonymous user and skips verification entirely.

Users are provisioned in the Supabase dashboard (Authentication -> Users); this
service intentionally exposes no public sign-up endpoint.
"""

from typing import Optional, Dict, Any

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

from app.config import settings
from app.logger import logger
from app.supabase_client import get_auth_client

_bearer = HTTPBearer(auto_error=False)

ANON_USER: Dict[str, Any] = {"user_id": None, "email": "anonymous", "claims": {}}

_jwks_client = None


def get_jwks_client():
    """Return a module-level cached PyJWKClient instance if settings.supabase_url is configured."""
    global _jwks_client
    if _jwks_client is None and settings.supabase_url:
        from jwt import PyJWKClient
        jwks_url = f"{settings.supabase_url.rstrip('/')}/auth/v1/.well-known/jwks.json"
        _jwks_client = PyJWKClient(jwks_url)
    return _jwks_client


def get_current_user(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> Dict[str, Any]:
    """Validate the Bearer token and return the authenticated user.

    Raises 401 when the token is missing/invalid, 500 when auth is enabled but
    misconfigured. Returns an anonymous user when AUTH_ENABLED is false.
    """
    if not settings.auth_enabled:
        return ANON_USER

    if creds is None or not creds.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token. Log in via POST /auth/login.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    import jwt  # lazy import so the module loads without PyJWT installed

    try:
        unverified_header = jwt.get_unverified_header(creds.credentials)
        alg = unverified_header.get("alg")
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid or expired token: {e}",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if alg == "HS256":
        if not settings.supabase_jwt_secret:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Authentication is enabled with HS256 but SUPABASE_JWT_SECRET is not set.",
            )
        try:
            payload = jwt.decode(
                creds.credentials,
                settings.supabase_jwt_secret,
                algorithms=["HS256"],
                audience="authenticated",
            )
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Invalid or expired token: {e}",
                headers={"WWW-Authenticate": "Bearer"},
            )
    elif alg in ("RS256", "ES256"):
        jwks_client = get_jwks_client()
        if not jwks_client:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Supabase URL is not configured. Cannot verify asymmetric token.",
            )
        try:
            signing_key = jwks_client.get_signing_key_from_jwt(creds.credentials)
            payload = jwt.decode(
                creds.credentials,
                signing_key.key,
                algorithms=[alg],
                audience="authenticated",
            )
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Invalid or expired token: {e}",
                headers={"WWW-Authenticate": "Bearer"},
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid or expired token: Unsupported signing algorithm: {alg}",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return {
        "user_id": payload.get("sub"),
        "email":   payload.get("email"),
        "claims":  payload,
    }


def login(email: str, password: str) -> Dict[str, Any]:
    """Exchange email + password for a Supabase session.

    Returns a dict with access_token, refresh_token, expiry and basic user info.
    Raises 503 if Supabase auth isn't configured, 401 on bad credentials.
    """
    client = get_auth_client()
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Supabase auth is not configured (set SUPABASE_URL + SUPABASE_ANON_KEY).",
        )

    try:
        res = client.auth.sign_in_with_password({"email": email, "password": password})
    except Exception as e:
        logger.warning(f"Login failed for '{email}': {e}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    session = getattr(res, "session", None)
    user = getattr(res, "user", None)
    if session is None or not getattr(session, "access_token", None):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    return {
        "access_token":  session.access_token,
        "refresh_token": getattr(session, "refresh_token", None),
        "token_type":    "bearer",
        "expires_at":    getattr(session, "expires_at", None),
        "expires_in":    getattr(session, "expires_in", None),
        "user": {
            "id":    getattr(user, "id", None),
            "email": getattr(user, "email", None),
        },
    }
