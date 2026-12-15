"""Feature 11: tool credentials. Stored encrypted, decrypted only to send an attempt, and scrubbed
from whatever the tool answers, so it never reaches a reply, a log line or the audit log."""
import base64
import hashlib
import re
from typing import Any

import asyncpg
from cryptography.fernet import Fernet, InvalidToken

SHOWN_AS = "[credential]"
VALID = re.compile(r"[!-~]{1,4096}")    # visible ASCII, no spaces: it is sent in an HTTP header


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
    """Replace the tool's credential in one UPDATE. False if there is no such tool."""
    return await pool.execute("UPDATE tools SET credential_enc = $2 WHERE name = $1", tool, token) == "UPDATE 1"


async def load(pool: asyncpg.Pool, key: bytes, tool: str) -> str | None:
    """The tool's credential, or None if it has none. Read for every attempt, so a replaced credential
    applies to the next request sent, and a request already sent keeps the one it carried."""
    token = await pool.fetchval("SELECT credential_enc FROM tools WHERE name = $1", tool)
    return None if token is None else decrypt(key, token)
