# SPDX-License-Identifier: MPL-2.0
"""Unit tests for routers.projects CM sandbox/drift validation (card t_44439b6e).

Pins the pure functions validate_cm_settings() and with_cm_sandbox() in
isolation - no FastAPI app, no database. The router-level round-trip through
the mounted API is covered by tests/unit/test_projects_cm_sandbox_drift.py;
this file covers the validator's contract directly so a refactor of either
layer cannot silently change the other's behaviour.

Vocabulary pinned by migration 057 (cm_sandbox_drift_columns) and the card
spec: profiles ('container-native', 'tfstate-mirror', 'plan-only'), channels
('in-app', 'email', 'webhook', 'slack', 'teams'), cadence [1, 10080] minutes.
"""

import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from middleware.validation import (  # noqa: E402
    CM_DRIFT_CHANNELS,
    CM_DRIFT_INTERVAL_MAX_MINUTES,
    CM_SIM_PROFILES,
)
from routers.projects import validate_cm_settings, with_cm_sandbox  # noqa: E402

CM_KEYS = (
    "cm_sim_enabled",
    "cm_sim_profile",
    "cm_drift_enabled",
    "cm_drift_interval_minutes",
    "cm_drift_channels",
)


# --- vocabulary constants ----------------------------------------------------

def test_constants_match_migration_057_vocabulary() -> None:
    assert set(CM_SIM_PROFILES) == {"container-native", "tfstate-mirror", "plan-only"}
    assert set(CM_DRIFT_CHANNELS) == {"in-app", "email", "webhook", "slack", "teams"}
    assert CM_DRIFT_INTERVAL_MAX_MINUTES == 10080  # 7 days


# --- happy path ---------------------------------------------------------------

def test_valid_payload_passes_through_unchanged() -> None:
    payload = {
        "name": "proj",
        "cm_sim_enabled": True,
        "cm_sim_profile": "tfstate-mirror",
        "cm_drift_enabled": True,
        "cm_drift_interval_minutes": 30,
        "cm_drift_channels": ["email", "slack"],
    }
    result = validate_cm_settings(payload)
    assert result == payload
    # Input dict must not be mutated (partial-update semantics rely on copies).
    assert payload is not result


def test_profile_is_case_and_whitespace_normalised() -> None:
    result = validate_cm_settings({"cm_sim_profile": "  Container-Native  "})
    assert result["cm_sim_profile"] == "container-native"


@pytest.mark.parametrize("profile", sorted(CM_SIM_PROFILES))
def test_every_supported_profile_accepted(profile: str) -> None:
    assert validate_cm_settings({"cm_sim_profile": profile})["cm_sim_profile"] == profile


# --- explicit null means "no opinion" -----------------------------------------

@pytest.mark.parametrize("key", CM_KEYS)
def test_explicit_null_keys_are_dropped(key: str) -> None:
    # An explicit null must never reach the adapter: the boolean columns are
    # NOT NULL and the DB defaults should keep applying.
    result = validate_cm_settings({key: None, "name": "x"})
    assert key not in result
    assert result["name"] == "x"


def test_absent_keys_stay_absent() -> None:
    result = validate_cm_settings({"name": "x"})
    assert set(result) == {"name"}


# --- profile rejection ----------------------------------------------------------

def test_invalid_profile_raises_house_shaped_422() -> None:
    with pytest.raises(HTTPException) as excinfo:
        validate_cm_settings({"cm_sim_profile": "container_native"})
    exc = excinfo.value
    assert exc.status_code == 422
    detail = exc.detail
    assert detail["error"] == "VALIDATION_ERROR"
    assert detail["code"] == "UNSUPPORTED_CM_SIM_PROFILE"
    assert sorted(detail["supported_cm_sim_profiles"]) == sorted(CM_SIM_PROFILES)
    assert "container_native" in detail["message"]


# --- interval rejection ----------------------------------------------------------

@pytest.mark.parametrize("bad", [0, -1, 10081, 999999, True, False, "30", 3.5])
def test_invalid_interval_raises_house_shaped_422(bad) -> None:
    with pytest.raises(HTTPException) as excinfo:
        validate_cm_settings({"cm_drift_interval_minutes": bad})
    exc = excinfo.value
    assert exc.status_code == 422
    detail = exc.detail
    assert detail["error"] == "VALIDATION_ERROR"
    assert detail["code"] == "INVALID_CM_DRIFT_INTERVAL"
    assert detail["min_minutes"] == 1
    assert detail["max_minutes"] == CM_DRIFT_INTERVAL_MAX_MINUTES


@pytest.mark.parametrize("good", [1, 60, 1440, 10080])
def test_boundary_intervals_accepted(good: int) -> None:
    assert validate_cm_settings({"cm_drift_interval_minutes": good})[
        "cm_drift_interval_minutes"
    ] == good


# --- channel rejection ----------------------------------------------------------

def test_unknown_channel_raises_house_shaped_422() -> None:
    with pytest.raises(HTTPException) as excinfo:
        validate_cm_settings({"cm_drift_channels": ["email", "pagerduty"]})
    exc = excinfo.value
    assert exc.status_code == 422
    detail = exc.detail
    assert detail["code"] == "UNSUPPORTED_CM_DRIFT_CHANNEL"
    assert sorted(detail["supported_cm_drift_channels"]) == sorted(CM_DRIFT_CHANNELS)


@pytest.mark.parametrize("bad", ["email", {"email"}, ("email",), 42])
def test_non_list_channels_rejected(bad) -> None:
    with pytest.raises(HTTPException) as excinfo:
        validate_cm_settings({"cm_drift_channels": bad})
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["code"] == "UNSUPPORTED_CM_DRIFT_CHANNEL"


def test_empty_channel_list_is_a_valid_choice() -> None:
    # "Alert me nowhere" is a legitimate operator decision, distinct from
    # omitting the field (which leaves the current channels untouched).
    assert validate_cm_settings({"cm_drift_channels": []})["cm_drift_channels"] == []


# --- with_cm_sandbox read enrichment ----------------------------------------------

def test_pre_migration_row_gets_documented_defaults() -> None:
    row = {"id": "p1", "name": "old-project"}  # written before migration 057
    enriched = with_cm_sandbox(row)
    assert enriched["cm_sim_enabled"] is False
    assert enriched["cm_sim_profile"] == "container-native"
    assert enriched["cm_drift_enabled"] is False
    assert enriched["cm_drift_interval_minutes"] == 1440
    assert enriched["cm_drift_channels"] == ["in-app"]
    # Original row untouched.
    assert "cm_sim_enabled" not in row


def test_existing_values_are_never_overwritten() -> None:
    # T4 extended with_cm_sandbox to also advertise cloud_provider/cm_tool, so
    # the "already carries every election" row includes them - the invariant
    # (enrichment never overwrites a stored value) is unchanged.
    row = {
        "cm_sim_enabled": True,
        "cm_sim_profile": "plan-only",
        "cm_drift_enabled": True,
        "cm_drift_interval_minutes": 30,
        "cm_drift_channels": ["slack"],
        "cloud_provider": "gcp",
        "cm_tool": "ansible",
    }
    assert with_cm_sandbox(row) == row


def test_list_default_is_copied_not_shared() -> None:
    first = with_cm_sandbox({"id": "a"})
    second = with_cm_sandbox({"id": "b"})
    first["cm_drift_channels"].append("email")
    assert second["cm_drift_channels"] == ["in-app"]


def test_none_project_passes_through() -> None:
    assert with_cm_sandbox(None) is None