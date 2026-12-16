"""Unit tests for the role-tier ladder and the consistency of the shipped data. No database needed."""

import importlib.util
import re
from pathlib import Path

import pytest

from identity_api.domain import (
    DEFAULT_ROLE_TIERS,
    RoleTierLadder,
    UnknownRoleTier,
    default_ladder,
    normalize_email,
)
from identity_api.seed import DEMO_TENANT_SLUG, DEMO_USERS

MIGRATION = (
    Path(__file__).resolve().parents[1] / "identity_api" / "migrations" / "versions" / "0001_create_identity_schema.py"
)


def test_ladder_is_ordered_most_junior_first_with_gaps_for_new_tiers():
    ranks = [rank for _code, rank, _name, _description in DEFAULT_ROLE_TIERS]
    assert ranks == sorted(ranks)
    assert len(set(ranks)) == len(ranks)
    assert all(later - earlier >= 10 for earlier, later in zip(ranks, ranks[1:]))


def test_every_tier_code_matches_the_database_format():
    assert all(re.fullmatch(r"[a-z][a-z_]{1,31}", code) for code, *_rest in DEFAULT_ROLE_TIERS)


def test_at_least_is_correct_for_every_pair_of_tiers():
    ladder = default_ladder()
    codes = [code for code, *_rest in DEFAULT_ROLE_TIERS]
    for user_position, user_tier in enumerate(codes):
        for required_position, required_tier in enumerate(codes):
            assert ladder.at_least(user_tier, required_tier) is (user_position >= required_position)


def test_a_manager_may_approve_for_employees_but_not_the_other_way_round():
    ladder = default_ladder()
    assert ladder.at_least("manager", "employee")
    assert ladder.at_least("manager", "manager")
    assert not ladder.at_least("employee", "manager")
    assert not ladder.at_least("manager", "director")


def test_unknown_tiers_raise_and_never_pass():
    ladder = default_ladder()
    with pytest.raises(UnknownRoleTier):
        ladder.at_least("intern", "employee")
    with pytest.raises(UnknownRoleTier):
        ladder.at_least("employee", "superuser")


def test_a_ladder_with_an_extra_tier_orders_by_rank_not_by_name():
    ladder = RoleTierLadder({"employee": 10, "lead": 15, "manager": 20})
    assert ladder.at_least("lead", "employee")
    assert not ladder.at_least("lead", "manager")


def test_the_migration_ships_the_same_ladder_as_the_application():
    # A migration must not import application code, so it keeps its own copy; this keeps the two in step.
    spec = importlib.util.spec_from_file_location("identity_migration_0001", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert [tuple(row) for row in module.ROLE_TIERS] == [tuple(row) for row in DEFAULT_ROLE_TIERS]


def test_demo_users_are_consistent():
    codes = {code for code, *_rest in DEFAULT_ROLE_TIERS}
    ids = [user_id for user_id, *_rest in DEMO_USERS]
    emails = [email for _id, _tier, email, _name, _status in DEMO_USERS]

    assert len(set(ids)) == len(ids)
    assert len(set(emails)) == len(emails)
    assert {tier for _id, tier, *_rest in DEMO_USERS} <= codes
    # One active user per tier, plus a disabled one.
    assert {tier for _id, tier, _email, _name, status in DEMO_USERS if status == "active"} == codes
    assert any(status == "disabled" for *_rest, status in DEMO_USERS)
    # Reserved example domain only, lowercase, and never a real address.
    assert all(email == email.lower() and email.endswith(".example") for email in emails)
    assert re.fullmatch(r"[a-z0-9-]{3,40}", DEMO_TENANT_SLUG)


def test_emails_are_normalized_before_storage():
    assert normalize_email("  Person@Example.COM ") == "person@example.com"
