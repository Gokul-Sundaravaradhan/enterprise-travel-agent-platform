"""Service settings delivered as one JSON secret.

Cloud Run exposes the services' bundle as ``APP_SECRETS_JSON``. Loading it
fills in settings that are not already in the environment, so an explicit variable always wins and local development
and tests, which set no bundle, are unaffected. Error messages never contain any part of the bundle.
"""

import json
import os

APP_BUNDLE_ENV = "APP_SECRETS_JSON"

# Only these settings may come from a bundle, so a bad secret cannot set PATH, PYTHONPATH and the like.
ALLOWED_KEYS = {
    APP_BUNDLE_ENV: frozenset({"DATABASE_URL", "REDIS_URL", "AUDIT_HMAC_PEPPER"}),
}


class SecretBundleError(ValueError):
    """A secret bundle is not a JSON object of allowed, non-empty string settings."""


def load_secret_bundle(bundle_env: str) -> list[str]:
    """Copy the bundle in ``bundle_env`` into ``os.environ``; return the names that were set."""
    raw = os.environ.get(bundle_env, "").lstrip("\ufeff").strip()
    if not raw:
        return []
    try:
        bundle = json.loads(raw)
    except json.JSONDecodeError:
        # "from None": the decode error carries the whole document.
        raise SecretBundleError(f"{bundle_env} is not valid JSON") from None
    if not isinstance(bundle, dict):
        raise SecretBundleError(f"{bundle_env} must be a JSON object")
    if set(bundle) - ALLOWED_KEYS[bundle_env]:
        allowed = ", ".join(sorted(ALLOWED_KEYS[bundle_env]))
        raise SecretBundleError(f"{bundle_env} may only contain: {allowed}")
    if not all(isinstance(value, str) and value for value in bundle.values()):
        raise SecretBundleError(f"{bundle_env} values must be non-empty strings")

    # Validate everything before changing anything.
    added = [name for name in bundle if name not in os.environ]
    for name in added:
        os.environ[name] = bundle[name]
    return added
