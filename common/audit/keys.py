"""Ed25519 signing keys and the public key ring.

The private key comes from ``AUDIT_SIGNING_KEY`` (a PEM, or 32 raw bytes in base64). It is never logged, never put in
an error message and never written anywhere. The key ID is derived from the public key, so rotating the key changes
the ID by itself. Verification uses public key PEM files named ``audit-*.pem`` (``AUDIT_PUBLIC_KEYS_DIR``, default
``security``); keep old ones there so earlier checkpoints still verify.
"""

import base64
import binascii
import hashlib
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from common.audit.errors import AuditConfigError
from common.audit.redact import ALLOW_DEV_KEYS_ENV

SIGNING_KEY_ENV = "AUDIT_SIGNING_KEY"
PUBLIC_KEYS_DIR_ENV = "AUDIT_PUBLIC_KEYS_DIR"
DEFAULT_PUBLIC_KEYS_DIR = "security"

# Publicly known, for local runs and tests only.
_DEV_SEED = hashlib.sha256(b"dev-only-audit-signing-key-not-a-secret").digest()


def _dev_keys_allowed() -> bool:
    return os.getenv(ALLOW_DEV_KEYS_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def key_id_for(public_key: Ed25519PublicKey) -> str:
    raw = public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return "ed25519-" + hashlib.sha256(raw).hexdigest()[:16]


class SigningKey:
    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        self._private_key = private_key
        self.public_key = private_key.public_key()
        self.key_id = key_id_for(self.public_key)

    def __repr__(self) -> str:
        return f"SigningKey(key_id={self.key_id!r})"

    def sign(self, data: bytes) -> str:
        return base64.b64encode(self._private_key.sign(data)).decode("ascii")

    def public_key_pem(self) -> str:
        return self.public_key.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode("ascii")


class KeyRing:
    def __init__(self) -> None:
        self._keys: dict[str, Ed25519PublicKey] = {}

    def add(self, public_key: Ed25519PublicKey) -> str:
        key_id = key_id_for(public_key)
        self._keys[key_id] = public_key
        return key_id

    def add_pem(self, pem: bytes) -> str:
        try:
            public_key = serialization.load_pem_public_key(pem)
        except ValueError:
            raise AuditConfigError("a public key file is not a valid PEM public key") from None
        if not isinstance(public_key, Ed25519PublicKey):
            raise AuditConfigError("a public key file is not an Ed25519 key")
        return self.add(public_key)

    @property
    def key_ids(self) -> list[str]:
        return sorted(self._keys)

    def verify(self, key_id: str, data: bytes, signature: str) -> bool:
        public_key = self._keys.get(key_id)
        if public_key is None:
            return False
        try:
            public_key.verify(base64.b64decode(signature, validate=True), data)
        except (InvalidSignature, binascii.Error, ValueError):
            return False
        return True


def load_signing_key() -> SigningKey:
    value = os.getenv(SIGNING_KEY_ENV, "").strip()
    if not value:
        if _dev_keys_allowed():
            return SigningKey(Ed25519PrivateKey.from_private_bytes(_DEV_SEED))
        raise AuditConfigError(f"{SIGNING_KEY_ENV} is not set")
    try:
        if value.startswith("-----BEGIN"):
            key = serialization.load_pem_private_key(value.encode("ascii"), password=None)
        else:
            key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(value, validate=True))
    except Exception:
        # No chaining: a parser error could quote the input.
        raise AuditConfigError(f"{SIGNING_KEY_ENV} is not a valid Ed25519 private key") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise AuditConfigError(f"{SIGNING_KEY_ENV} is not an Ed25519 key")
    return SigningKey(key)


def load_keyring(paths: Optional[Iterable[str]] = None) -> KeyRing:
    """Public keys from the given PEM files, or from every ``audit-*.pem`` in the public keys directory."""
    ring = KeyRing()
    explicit = list(paths or [])
    if explicit:
        files = [Path(path) for path in explicit]
    else:
        directory = Path(os.getenv(PUBLIC_KEYS_DIR_ENV, DEFAULT_PUBLIC_KEYS_DIR))
        files = sorted(directory.glob("audit-*.pem")) if directory.is_dir() else []
        if _dev_keys_allowed():
            ring.add(Ed25519PrivateKey.from_private_bytes(_DEV_SEED).public_key())
    for path in files:
        try:
            ring.add_pem(path.read_bytes())
        except OSError:
            raise AuditConfigError(f"cannot read public key file {path}") from None
    return ring
