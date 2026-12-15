"""Feature 11: tool credentials. Stored encrypted, decrypted only to send an attempt, and scrubbed
from whatever the tool answers, so it never reaches a reply, a log line or the audit log."""
import base64
import hashlib
import re
from typing import Any

import asyncpg
from cryptography.fernet import Fernet, InvalidToken

SHOWN_AS = "[credential]"
# Token characters only, so JSON or URL escaping can't change how an echoed credential is written (the scrub
# matches exact text), and at least 16, so the scrub can't mangle ordinary output or confirm a short guess.
VALID = re.compile(r"[A-Za-z0-9._~+/=-]{16,4096}")


def _fernet(key: bytes) -> Fernet:
    # Fernet (AES-128-CBC plus HMAC-SHA256) wants a 32-byte key; SHA-256 makes one from any CREDENTIAL_KEY.
    # Production would keep this key in a KMS instead of an environment variable.
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key).digest()))


def encrypt(key: bytes, credential: str) -> bytes:
    return _fernet(key).encrypt(credential.encode())


def decrypt(key: bytes, token: bytes) -> str:
    """Raises InvalidToken if CREDENTIAL_KEY changed or the stored value was altered."""
    return _fernet(key).decrypt(token).decode()


def scrub(value: Any, credential: str) -> Any:
    """The value with every occurrence of the credential replaced, keys included, at any depth."""
    if isinstance(value, str):
        return value.replace(credential, SHOWN_AS)
    if isinstance(value, dict):
        return {scrub(key, credential): scrub(item, credential) for key, item in value.items()}
    if isinstance(value, list):
        return [scrub(item, credential) for item in value]
    return value


async def save(pool: asyncpg.Pool, tool: str, token: bytes) -> bool:
    """Replace the tool's credential in one UPDATE: calls already running keep the one they loaded,
    new calls get this one. False if there is no such tool."""
    return await pool.execute("UPDATE tools SET credential_enc = $2 WHERE name = $1", tool, token) == "UPDATE 1"
