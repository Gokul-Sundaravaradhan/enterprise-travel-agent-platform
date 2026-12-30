# Audit public keys

`audit-<key_id>.pem` files here are the **public** halves of the audit signing keys, written by
`scripts/rotate_audit_key.py` and committed through review. Keep every old key: history cannot be verified without it.
Never put a private key in this directory.
