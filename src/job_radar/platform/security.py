import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import tempfile
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PASSWORDS = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2)
DUMMY_HASH = PASSWORDS.hash(secrets.token_urlsafe(24))
SECRET_KINDS = {"anthropic", "telegram", "freehire"}
APP_SECRET_KINDS = {"shared_telegram_bot"}
APP_SECRET_OWNER = "__app__"
TELEGRAM_TOKEN_SAFE_RE = re.compile(r"^[A-Za-z0-9:_-]{1,4000}$")
TELEGRAM_TOKEN_STRICT_RE = re.compile(r"^[0-9]{1,20}:[A-Za-z0-9_-]{20,200}$")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def is_safe_secret_value(kind: str, value: str) -> bool:
    """Reject empty, oversized, control, whitespace, or URL-delimiter characters in credentials."""
    if not isinstance(value, str) or not 1 <= len(value) <= 4000:
        return False
    if kind in {"telegram", "shared_telegram_bot"}:
        return bool(TELEGRAM_TOKEN_SAFE_RE.fullmatch(value))
    return all(33 <= ord(ch) <= 126 for ch in value)


def is_valid_telegram_token(value: str) -> bool:
    """Strict Telegram @BotFather token format check."""
    return isinstance(value, str) and bool(TELEGRAM_TOKEN_STRICT_RE.fullmatch(value))


def password_hash(password: str) -> str:
    if not 12 <= len(password) <= 256:
        raise ValueError("Use a password of 12–256 characters")
    return PASSWORDS.hash(password)


def password_matches(encoded: str, password: str) -> bool:
    if len(password) > 256:
        return False
    try:
        return PASSWORDS.verify(encoded, password)
    except (VerificationError, InvalidHashError):
        return False


class Vault:
    """Authenticated encryption with tenant/purpose binding and a persistent local key."""

    def __init__(self, key_file: str | Path):
        path = Path(key_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            # Publish only a fully durable key. link() elects one creator
            # without ever replacing another process's key or a symlink.
            temporary_fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
            try:
                with os.fdopen(temporary_fd, 'wb') as stream:
                    stream.write(Fernet.generate_key())
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    pass
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                os.unlink(temporary)
            fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            if stat.S_IMODE(os.fstat(stream.fileno()).st_mode) & 0o077:
                raise ValueError("Master key permissions must be 0600")
            master_raw = stream.read().strip()
            self.fernet = Fernet(master_raw)
            self._telemetry_hmac_key = HKDF(
                algorithm=hashes.SHA256(),
                length=32,
                salt=None,
                info=b"job-radar:telemetry-hmac-v1",
            ).derive(master_raw)
            unsub_raw = HKDF(
                algorithm=hashes.SHA256(),
                length=32,
                salt=None,
                info=b"job-radar:unsubscribe-v1",
            ).derive(master_raw)
            self.unsubscribe_fernet = Fernet(base64.urlsafe_b64encode(unsub_raw))
            self._oauth_client_key = HKDF(
                algorithm=hashes.SHA256(),
                length=32,
                salt=None,
                info=b"job-radar:mcp-oauth-client-secret-v1",
            ).derive(master_raw)

    def oauth_client_secret(self, client_id: str) -> str:
        """Derive a confidential MCP OAuth client's secret; it is never stored (ADR 0133)."""
        return hmac.new(self._oauth_client_key, b"client:" + client_id.encode(), hashlib.sha256).hexdigest()

    def telemetry_hmac_digest(self, data: bytes) -> str:
        """Compute keyed HMAC-SHA256 hex digest using the HKDF-derived telemetry subkey."""
        return hmac.new(self._telemetry_hmac_key, data, hashlib.sha256).hexdigest()

    def encrypt(self, user_id: str, kind: str, value: str) -> str:
        if user_id == APP_SECRET_OWNER or kind not in SECRET_KINDS or not is_safe_secret_value(kind, value):
            raise ValueError("Invalid credential")
        return self.fernet.encrypt(json.dumps([user_id, kind, value]).encode()).decode()

    def decrypt(self, user_id: str, kind: str, encrypted: str) -> str:
        try:
            owner, purpose, value = json.loads(self.fernet.decrypt(encrypted.encode()))
            if owner != user_id or owner == APP_SECRET_OWNER or purpose != kind:
                raise ValueError
            return value
        except (InvalidToken, ValueError, TypeError):
            raise ValueError("Credential could not be unlocked") from None

    def encrypt_app(self, kind: str, value: str) -> str:
        if kind not in APP_SECRET_KINDS or not is_safe_secret_value(kind, value):
            raise ValueError("Invalid credential")
        return self.fernet.encrypt(json.dumps([APP_SECRET_OWNER, kind, value]).encode()).decode()

    def decrypt_app(self, kind: str, encrypted: str) -> str:
        try:
            owner, purpose, value = json.loads(self.fernet.decrypt(encrypted.encode()))
            if owner != APP_SECRET_OWNER or purpose != kind:
                raise ValueError
            return value
        except (InvalidToken, ValueError, TypeError):
            raise ValueError("Credential could not be unlocked") from None
