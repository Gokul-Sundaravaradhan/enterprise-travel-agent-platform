"""Precedence and error handling of the app's JSON secret bundle."""

import json
import os

import pytest

from common.secrets_bundle import APP_BUNDLE_ENV, SecretBundleError, load_secret_bundle


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in (APP_BUNDLE_ENV, "DATABASE_URL", "REDIS_URL", "AUDIT_HMAC_PEPPER"):
        # setenv first so monkeypatch also removes anything the loader adds during the test.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


def test_no_bundle_changes_nothing():
    before = dict(os.environ)
    assert load_secret_bundle(APP_BUNDLE_ENV) == []
    assert dict(os.environ) == before


def test_bundle_fills_missing_settings(monkeypatch):
    monkeypatch.setenv(APP_BUNDLE_ENV, "\ufeff" + json.dumps({"DATABASE_URL": "db", "REDIS_URL": "redis"}))
    assert load_secret_bundle(APP_BUNDLE_ENV) == ["DATABASE_URL", "REDIS_URL"]
    assert os.environ["DATABASE_URL"] == "db"
    assert os.environ["REDIS_URL"] == "redis"


@pytest.mark.parametrize("explicit", ["explicit", ""])
def test_explicit_environment_variable_wins(monkeypatch, explicit):
    monkeypatch.setenv("DATABASE_URL", explicit)
    monkeypatch.setenv(APP_BUNDLE_ENV, json.dumps({"DATABASE_URL": "bundled"}))
    assert load_secret_bundle(APP_BUNDLE_ENV) == []
    assert os.environ["DATABASE_URL"] == explicit


@pytest.mark.parametrize(
    "raw",
    [
        '{"DATABASE_URL": "hunter2"',
        '["hunter2"]',
        '"hunter2"',
        '{"PATH": "hunter2"}',
        '{"DATABASE_URL": 5}',
        '{"DATABASE_URL": ""}',
        '{"DATABASE_URL": "hunter2", "REDIS_URL": null}',
    ],
)
def test_malformed_bundle_is_rejected_without_leaking(monkeypatch, raw):
    monkeypatch.setenv(APP_BUNDLE_ENV, raw)
    with pytest.raises(SecretBundleError) as raised:
        load_secret_bundle(APP_BUNDLE_ENV)
    assert APP_BUNDLE_ENV in str(raised.value)
    assert "hunter2" not in str(raised.value)
    assert raised.value.__suppress_context__ or raised.value.__context__ is None
    assert "DATABASE_URL" not in os.environ
