"""Caller identity: API keys and Supabase access tokens. See ``principal.py``."""

from .principal import (
    API_KEY_PREFIXES,
    Authenticator,
    AuthUnavailable,
    credential_from_headers,
)

__all__ = ["API_KEY_PREFIXES", "AuthUnavailable", "Authenticator", "credential_from_headers"]
