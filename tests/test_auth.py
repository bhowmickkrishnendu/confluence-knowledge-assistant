"""
tests/test_auth.py
------------------
Unit tests for app/auth.py.
"""
import pytest
from unittest.mock import MagicMock, patch
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from app.auth import get_current_user, ANON_USER
from app.config import settings


def test_get_current_user_auth_disabled():
    with patch.object(settings, "auth_enabled", False):
        creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="some-token")
        user = get_current_user(creds)
        assert user == ANON_USER


def test_get_current_user_no_creds():
    with patch.object(settings, "auth_enabled", True):
        with pytest.raises(HTTPException) as exc_info:
            get_current_user(None)
        assert exc_info.value.status_code == 401
        assert "Missing bearer token" in exc_info.value.detail


@patch("jwt.get_unverified_header")
@patch("jwt.decode")
def test_get_current_user_hs256_success(mock_decode, mock_header):
    mock_header.return_value = {"alg": "HS256"}
    mock_decode.return_value = {"sub": "user-123", "email": "test@example.com"}

    with patch.object(settings, "auth_enabled", True), \
         patch.object(settings, "supabase_jwt_secret", "secret-key"):
        
        creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="hs256-token")
        user = get_current_user(creds)
        
        assert user["user_id"] == "user-123"
        assert user["email"] == "test@example.com"
        mock_decode.assert_called_once_with(
            "hs256-token",
            "secret-key",
            algorithms=["HS256"],
            audience="authenticated"
        )


@patch("jwt.get_unverified_header")
@patch("jwt.decode")
@patch("app.auth.get_jwks_client")
def test_get_current_user_rs256_success(mock_get_jwks, mock_decode, mock_header):
    mock_header.return_value = {"alg": "RS256"}
    mock_decode.return_value = {"sub": "user-456", "email": "rs256@example.com"}
    
    mock_jwks = MagicMock()
    mock_key = MagicMock()
    mock_key.key = "public-key"
    mock_jwks.get_signing_key_from_jwt.return_value = mock_key
    mock_get_jwks.return_value = mock_jwks

    with patch.object(settings, "auth_enabled", True):
        creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="rs256-token")
        user = get_current_user(creds)
        
        assert user["user_id"] == "user-456"
        assert user["email"] == "rs256@example.com"
        mock_jwks.get_signing_key_from_jwt.assert_called_once_with("rs256-token")
        mock_decode.assert_called_once_with(
            "rs256-token",
            "public-key",
            algorithms=["RS256"],
            audience="authenticated"
        )


@patch("jwt.get_unverified_header")
def test_get_current_user_unsupported_alg(mock_header):
    mock_header.return_value = {"alg": "none"}

    with patch.object(settings, "auth_enabled", True):
        creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="none-token")
        with pytest.raises(HTTPException) as exc_info:
            get_current_user(creds)
        assert exc_info.value.status_code == 401
        assert "Unsupported signing algorithm" in exc_info.value.detail
