"""User API keys: the credential a user uses to upload their own signals.

The SHA-256 hash authenticates a key. The settings page keeps the secret
returned at creation in the owner's browser so it can be copied again after a
page reload while the server remains hash-only.

The key replaces the old shared ingestion secret. Where that secret granted
one shared writer, a key names its owner, so an upload is attributed to the
user who created the key.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets

#: Every key starts with this, so master can recognise a key without a
#: database round trip and a JWT is never mistaken for one.
API_KEY_PREFIX = "na_"

#: Random bytes behind a key. 24 bytes is 192 bits, far beyond what a guessable
#: upload credential needs.
KEY_BYTES = 24

#: Longest name a user may give a key.
MAX_NAME_LENGTH = 64

#: How many keys one user may keep. A key is meant for one client, not for a
#: fleet of short-lived ones.
MAX_KEYS_PER_USER = 20



def generate_api_key() -> str:
    """A fresh secret: the prefix plus 48 hexadecimal characters."""
    return f"{API_KEY_PREFIX}{secrets.token_hex(KEY_BYTES)}"


def hash_api_key(secret: str) -> str:
    """The stored form of a key: a SHA-256 hex digest."""
    return hashlib.sha256(str(secret or "").encode("utf-8")).hexdigest()


def looks_like_api_key(secret: str) -> bool:
    """Whether a bearer token is shaped like a user API key."""
    return str(secret or "").startswith(API_KEY_PREFIX)


def display_prefix(secret: str) -> str:
    """The part of a key that is safe to show in a list."""
    text = str(secret or "")
    if not text:
        return ""
    return text[:6]


def display_suffix(secret: str) -> str:
    """The last six characters of a key, safe to show in a list."""
    text = str(secret or "")
    return text[-6:] if text else ""


def matches(secret: str, expected_hash: str) -> bool:
    """Constant-time comparison of a secret against a stored hash."""
    if not secret or not expected_hash:
        return False
    return hmac.compare_digest(hash_api_key(secret), expected_hash)


def valid_key_name(name: str) -> bool:
    """Whether a user-given key name is acceptable."""
    text = str(name or "").strip()
    if not text or len(text) > MAX_NAME_LENGTH:
        return False
    return not any(char in text for char in "\r\n\t")


__all__ = [
    "API_KEY_PREFIX",
    "KEY_BYTES",
    "MAX_KEYS_PER_USER",
    "MAX_NAME_LENGTH",
    "display_prefix",
    "display_suffix",
    "generate_api_key",
    "hash_api_key",
    "looks_like_api_key",
    "matches",
    "valid_key_name",
]
