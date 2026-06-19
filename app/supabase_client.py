"""
app/supabase_client.py
----------------------
Lazily-constructed Supabase clients.

Two clients are used:
  - Service-role client  -> backend DB access (conversations, messages,
    feedback, query logs, analytics). Bypasses Row Level Security, so it is
    only ever used server-side and the service-role key must stay secret.
  - Anon client          -> used only for password login (sign_in_with_password).

Both are optional: if Supabase isn't configured the factories return None and
callers degrade gracefully (persistence/auth features simply do nothing).

The `supabase` package is imported lazily so the app can start (and unit tests
can run) even when it isn't installed / Supabase isn't configured.
"""

from typing import Optional

from app.config import settings
from app.logger import logger

_service_client = None   # type: ignore
_auth_client = None      # type: ignore


def get_supabase():
    """Return the service-role client, or None if Supabase isn't configured."""
    global _service_client
    if not settings.supabase_configured:
        return None
    if _service_client is None:
        from supabase import create_client
        _service_client = create_client(
            settings.supabase_url,
            settings.supabase_service_role_key,
        )
        logger.info("Supabase service client initialised")
    return _service_client


def get_auth_client():
    """Return the anon client used for login, or None if not configured."""
    global _auth_client
    if not (settings.supabase_url and settings.supabase_anon_key):
        return None
    if _auth_client is None:
        from supabase import create_client
        _auth_client = create_client(
            settings.supabase_url,
            settings.supabase_anon_key,
        )
        logger.info("Supabase auth client initialised")
    return _auth_client
