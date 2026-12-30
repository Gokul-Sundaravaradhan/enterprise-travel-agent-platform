"""Ed25519 keys, the signer and the verifier, including every class of tampering."""

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key

from common.audit.cli import main
from common.audit.errors import AuditConfigError
from common.audit.keys import KeyRing, load_keyring, load_signing_key
from tests.audit.integrity_support import (
    audit_env,
    clean_trail,
    new_key,
    private_base64,
    query,
    ring_of,
    seed,
    sign,
    tamper,
    verify,
)

__all__ = ["audit_env", "clean_trail"]  # imported fixtures


# ---------------------------------------------------------------------------
# Keys (no database)
# ---------------------------------------------------------------------------
def test_a_signature_verifies_only_with_the_right_key_data_and_encoding():
    key, other = new_key(), new_key()
    ring = ring_of(key, other)
    signature = key.sign(b"payload")
    assert ring.verify(key.key_id, b"payload", signature)
    assert not ring.verify(key.key_id, b"payload!", signature)
    assert not ring.verify(other.key_id, b"payload", signature)
    assert not ring.verify(key.key_id, b"payload", "not base64 !!")
    assert not ring.verify(key.key_id, b"payload", "")
    assert not ring.verify("ed25519-unknown", b"payload", signature)


def test_the_key_id_is_derived_from_the_public_key(monkeypatch):
    private = Ed25519PrivateKey.generate()
    pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode("ascii")
    ids = set()
    for value in (private_base64(private), pem):
        monkeypatch.setenv("AUDIT_SIGNING_KEY", value)
        key = load_signing_key()
        ids.add(key.key_id)
        assert repr(key) == f"SigningKey(key_id='{key.key_id}')"
    assert len(ids) == 1
    assert KeyRing().add_pem(key.public_key_pem().encode("ascii")) == key.key_id
    assert key.key_id.startswith("ed25519-") and key.key_id != new_key().key_id


def test_a_bad_private_key_is_refused_without_echoing_it(monkeypatch):
    monkeypatch.setenv("AUDIT_SIGNING_KEY", "super-secret-but-broken")
    with pytest.raises(AuditConfigError) as error:
        load_signing_key()
    assert "super-secret" not in str(error.value)


def test_a_missing_key_is_refused_unless_dev_keys_are_allowed(monkeypatch):
    monkeypatch.delenv("AUDIT_SIGNING_KEY", raising=False)
    monkeypatch.delenv("AUDIT_ALLOW_DEV_KEYS", raising=False)
    with pytest.raises(AuditConfigError):
        load_signing_key()


def test_only_ed25519_public_keys_are_accepted():
    rsa_pem = (
        generate_private_key(public_exponent=65537, key_size=2048)
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    for pem in (rsa_pem, b"garbage"):
        with pytest.raises(AuditConfigError):
            KeyRing().add_pem(pem)


# ---------------------------------------------------------------------------
# Signing, verification and rotation
# ---------------------------------------------------------------------------
@pytest.mark.db
def test_an_intact_trail_verifies_and_a_second_run_is_idle(audit_env, clean_trail, runtime_url, signer_url):
    key = new_key()
    seed(runtime_url, audit_env / "spool")
    first = sign(signer_url, key)
    assert not first.idle and first.seals == 1 and not first.problems
    assert {c["document"]["stream"] for c in first.checkpoints} == {"booking", "toolcall"}
    assert sign(signer_url, key).idle
    report = verify(signer_url, ring_of(key))
    assert report.problems == []
    assert report.seals_checked == 1 and report.checkpoints_checked == 2


@pytest.mark.db
def test_checkpoints_signed_by_a_retired_key_still_verify(audit_env, clean_trail, runtime_url, signer_url):
    old, new = new_key(), new_key()
    for key in (old, new):
        seed(runtime_url, audit_env / "spool", count=1)
        sign(signer_url, key)
    directory = audit_env / "security"
    directory.mkdir()
    (directory / "audit-old.pem").write_text(old.public_key_pem())
    (directory / "audit-new.pem").write_text(new.public_key_pem())
    ring = load_keyring()
    assert {old.key_id, new.key_id} <= set(ring.key_ids)
    assert verify(signer_url, ring).ok

    without_old = verify(signer_url, ring_of(new))
    assert {p.code for p in without_old.problems} == {"bad_checkpoint_signature"}


def _verified_events(owner_url):
    return query(owner_url, "SELECT outcome FROM audit.events WHERE event_type = 'audit.verified' ORDER BY seq")


@pytest.mark.db
def test_the_cli_records_each_verification_unless_told_not_to(audit_env, clean_trail, owner_url, runtime_url):
    seed(runtime_url, audit_env / "spool")
    assert main(["sign", "--once"]) == 0
    assert main(["verify", "--no-record"]) == 0
    assert _verified_events(owner_url) == []
    assert main(["verify"]) == 0
    assert _verified_events(owner_url) == [{"outcome": "success"}]
    tamper(owner_url, "DELETE FROM audit.events WHERE stream = 'booking' AND seq = 2")
    assert main(["verify"]) == 1
    assert _verified_events(owner_url)[-1] == {"outcome": "failed"}


_WRONG = "repeat('a', 64)"


@pytest.mark.db
@pytest.mark.parametrize(
    "statement,stream,code",
    [
        pytest.param(
            "UPDATE audit.events SET correlation = jsonb_set(correlation, '{request_id}', '\"forged\"') "
            "WHERE stream = 'booking' AND seq = 2",
            "booking",
            "record_hash_mismatch",
            id="modified-payload",
        ),
        pytest.param(
            "DELETE FROM audit.events WHERE stream = 'booking' AND seq = 2",
            "booking",
            "missing_row",
            id="deleted-chained-row",
        ),
        pytest.param(
            "DELETE FROM audit.events WHERE stream = 'booking' AND seq = 3",
            "booking",
            "stream_head_mismatch",
            id="truncated-tail",
        ),
        pytest.param(
            f"UPDATE audit.events SET prev_hash = {_WRONG} WHERE stream = 'booking' AND seq = 2",
            "booking",
            "chain_break",
            id="broken-prev-hash",
        ),
        pytest.param(
            f"UPDATE audit.seals SET merkle_root = {_WRONG} WHERE stream = 'toolcall'",
            "toolcall",
            "merkle_root_mismatch",
            id="altered-seal",
        ),
        pytest.param(
            "DELETE FROM audit.events WHERE stream = 'toolcall' AND seq = "
            "(SELECT min(seq) FROM audit.events WHERE stream = 'toolcall')",
            "toolcall",
            "sealed_row_count_mismatch",
            id="deleted-sealed-row",
        ),
        pytest.param(
            "UPDATE audit.checkpoints SET signature = repeat('A', 86) || '==' WHERE stream = 'booking'",
            "booking",
            "bad_checkpoint_signature",
            id="corrupted-signature",
        ),
    ],
)
def test_every_class_of_tampering_is_detected(
    audit_env, clean_trail, owner_url, runtime_url, signer_url, statement, stream, code
):
    key = new_key()
    seed(runtime_url, audit_env / "spool")
    sign(signer_url, key)
    assert verify(signer_url, ring_of(key)).ok
    tamper(owner_url, statement)
    report = verify(signer_url, ring_of(key))
    assert (stream, code) in {(p.stream, p.code) for p in report.problems}
