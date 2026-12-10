# SPDX-License-Identifier: MPL-2.0
"""F9.4 licensing service — signature, Instance-ID binding, expiry arithmetic.

The licence is the ONE artefact whose forgery buys an attacker a paid edition,
and the ONE piece of state whose loss strands a paying customer (a regenerated
instance id orphans every grant issued against the old one).  So the claims
under test are deliberately unforgiving:

  * ROUNDTRIP - a grant signed by the vendor key verifies, and ONLY that key
    verifies; altering a single byte of the payload voids the signature;
  * BINDING - a grant minted for another installation is refused
    (``WRONG_INSTANCE``) unless it is an explicit wildcard, and a grant naming a
    foreign product is refused (``WRONG_PRODUCT``);
  * ARITHMETIC - the 30-day warning window and the 14-day grace window are
    pinned at their exact boundaries, because an off-by-one there either locks a
    customer out early or lets an expired estate run forever;
  * FAIL-CLOSED STORAGE - a rejected activation writes NOTHING, so a botched
    upload can never destroy a working licence;
  * WARN-ONLY DEFAULT - with no explicit opt-in, mutations stay allowed however
    broken the licence situation is.  Community installs must never be bricked
    by a licensing subsystem that misreads its own environment.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_license_service.py -q
"""

import base64
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services import license_service as lic  # noqa: E402
from services.license_service import LicenseError  # noqa: E402

# Fixed clock for the PURE maths tests: expiry windows are asserted against a
# moment we chose, not against whatever wall-clock the suite happened to run at.
NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)

INSTANCE = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
OTHER_INSTANCE = "ffffffffffffffffffffffffffffffff"

# Knobs the host shell may have exported; every test starts from a clean slate.
LICENSE_ENV_KEYS = (
    "LICENSE_STATE_DIR",
    "LICENSE_PUBLIC_KEY",
    "LICENSE_PUBLIC_KEY_FILE",
    "LICENSE_READ_ONLY_UNTIL_ACTIVATED",
    "LICENSE_PRODUCT_NAME",
)


@pytest.fixture(scope="module")
def keypair() -> tuple:
    """One Ed25519 pair for the module - generation is the costly part."""
    return lic.generate_keypair()


@pytest.fixture
def env(tmp_path, monkeypatch, keypair) -> Dict[str, Any]:
    """Sandboxed licensing state + a configured issuer key."""
    private_pem, public_pem = keypair
    state = tmp_path / "licensing"
    for key in LICENSE_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LICENSE_STATE_DIR", str(state))
    monkeypatch.setenv("LICENSE_PUBLIC_KEY", public_pem)
    # Pin the installation identity so grants can name it up-front. Creation
    # behaviour is covered separately in TestInstanceId.
    state.mkdir(parents=True, exist_ok=True)
    (state / "instance.id").write_text(INSTANCE + "\n", encoding="utf-8")
    return {
        "private": private_pem,
        "public": public_pem,
        "state": state,
        "instance_id": lic.get_instance_id(),
    }


def payload_for(
    instance_id: str = INSTANCE,
    *,
    issued_at: Optional[datetime] = None,
    expires_at: Optional[datetime] = None,
    grace_days: int = lic.DEFAULT_GRACE_DAYS,
    **overrides: Any,
) -> Dict[str, Any]:
    """A structurally valid grant payload anchored on the fixed test clock."""
    issued = issued_at if issued_at is not None else NOW - timedelta(days=1)
    expires = expires_at if expires_at is not None else NOW + timedelta(days=365)
    body: Dict[str, Any] = {
        "license_id": "lic-test-0001",
        "product": lic.PRODUCT_NAME_DEFAULT,
        "edition": "enterprise",
        "customer": "Acme Corp",
        "instance_id": instance_id,
        "issued_at": issued.isoformat(),
        "expires_at": expires.isoformat(),
        "grace_days": grace_days,
        "features": ["ai", "gov"],
    }
    body.update(overrides)
    return body


def signed(env: Dict[str, Any], payload: Dict[str, Any]) -> str:
    return lic.sign_license_payload(payload, env["private"])


def verify(env: Dict[str, Any], text: str, **kwargs: Any) -> Dict[str, Any]:
    kwargs.setdefault("public_key_material", env["public"])
    kwargs.setdefault("expected_instance_id", env["instance_id"])
    kwargs.setdefault("now", NOW)
    return lic.verify_license(text, **kwargs)


# ===========================================================================
# Keypair + signature roundtrip
# ===========================================================================


class TestKeypairRoundtrip:
    def test_generated_pair_signs_then_verifies(self, env):
        private_pem, public_pem = lic.generate_keypair()
        assert "BEGIN PRIVATE KEY" in private_pem
        assert "BEGIN PUBLIC KEY" in public_pem

        text = lic.sign_license_payload(payload_for(), private_pem)
        payload = lic.verify_license(
            text,
            public_key_material=public_pem,
            expected_instance_id=INSTANCE,
            now=NOW,
        )
        # Verification hands back the AUTHORITATIVE payload, untouched.
        assert payload["customer"] == "Acme Corp"
        assert payload["features"] == ["ai", "gov"]
        assert payload["_issued_at"] == (NOW - timedelta(days=1)).isoformat()

    def test_signed_envelope_carries_format_and_algorithm(self, env):
        envelope = json.loads(signed(env, payload_for()))
        assert envelope["format"] == lic.FORMAT_MARKER
        assert envelope["algorithm"] == "Ed25519"
        assert envelope["format_version"] == 1
        assert base64.b64decode(envelope["signature_b64"], validate=True)

    def test_foreign_key_does_not_verify(self, env):
        _, alien_public = lic.generate_keypair()
        text = signed(env, payload_for())
        with pytest.raises(LicenseError) as excinfo:
            lic.verify_license(
                text,
                public_key_material=alien_public,
                expected_instance_id=INSTANCE,
                now=NOW,
            )
        assert excinfo.value.code == "BAD_SIGNATURE"

    @pytest.mark.parametrize(
        "field,value",
        [("edition", "ultimate"), ("customer", "Mallory Ltd"), ("grace_days", 999)],
    )
    def test_altered_payload_voids_the_signature(self, env, field, value):
        """Editing the plaintext without re-signing must be detectable."""
        envelope = json.loads(signed(env, payload_for()))
        envelope["payload"][field] = value
        with pytest.raises(LicenseError) as excinfo:
            verify(env, json.dumps(envelope))
        assert excinfo.value.code == "BAD_SIGNATURE"

    def test_extended_expiry_cannot_be_added_after_the_fact(self, env):
        envelope = json.loads(signed(env, payload_for()))
        envelope["payload"]["expires_at"] = (NOW + timedelta(days=3650)).isoformat()
        with pytest.raises(LicenseError) as excinfo:
            verify(env, json.dumps(envelope))
        assert excinfo.value.code == "BAD_SIGNATURE"

    def test_non_json_input_is_bad_format(self, env):
        with pytest.raises(LicenseError) as excinfo:
            verify(env, "not-a-license")
        assert excinfo.value.code == "BAD_FORMAT"

    def test_unknown_format_marker_is_rejected(self, env):
        envelope = json.loads(signed(env, payload_for()))
        envelope["format"] = "someone-elses-format"
        with pytest.raises(LicenseError) as excinfo:
            verify(env, json.dumps(envelope))
        assert excinfo.value.code == "BAD_FORMAT"

    def test_unsupported_algorithm_is_rejected(self, env):
        envelope = json.loads(signed(env, payload_for()))
        envelope["algorithm"] = "RSA-4096"
        with pytest.raises(LicenseError) as excinfo:
            verify(env, json.dumps(envelope))
        assert excinfo.value.code == "UNSUPPORTED_ALGORITHM"

    def test_raw_base64_public_key_is_accepted(self, env):
        """Operators sometimes ship the bare 32-byte Edwards coordinate."""
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        key = serialization.load_pem_public_key(env["public"].encode("utf-8"))
        raw_b64 = base64.b64encode(
            key.public_bytes(encoding=Encoding.Raw, format=PublicFormat.Raw)
        ).decode("ascii")

        payload = lic.verify_license(
            signed(env, payload_for()),
            public_key_material=raw_b64,
            expected_instance_id=INSTANCE,
            now=NOW,
        )
        assert payload["customer"] == "Acme Corp"

    def test_short_raw_key_is_rejected(self, env):
        bogus = base64.b64encode(b"too-short-key!!").decode("ascii")
        with pytest.raises(LicenseError) as excinfo:
            lic.verify_license(
                signed(env, payload_for()),
                public_key_material=bogus,
                expected_instance_id=INSTANCE,
                now=NOW,
            )
        assert excinfo.value.code == "BAD_PUBLIC_KEY"

    def test_missing_configuration_is_an_availability_problem(self, env, monkeypatch):
        monkeypatch.delenv("LICENSE_PUBLIC_KEY")
        monkeypatch.delenv("LICENSE_PUBLIC_KEY_FILE", raising=False)
        with pytest.raises(LicenseError) as excinfo:
            lic.verify_license(
                signed(env, payload_for()),
                expected_instance_id=env["instance_id"],
                now=NOW,
            )
        assert excinfo.value.code == "NO_PUBLIC_KEY"

    def test_fingerprint_is_stable_and_distinct_per_key(self, env):
        _, other_public = lic.generate_keypair()
        fp_self = lic.public_key_fingerprint(env["public"])
        assert fp_self == lic.public_key_fingerprint(env["public"])
        assert fp_self != lic.public_key_fingerprint(other_public)
        assert len(fp_self) == 16


# ===========================================================================
# Instance-ID binding
# ===========================================================================


class TestInstanceId:
    def test_existing_instance_id_is_read_back_verbatim(self, env):
        path = env["state"] / "instance.id"
        assert path.is_file()
        assert lic.get_instance_id() == INSTANCE
        # Repeated reads (every request hits this) must not churn the id.
        assert lic.get_instance_id() == INSTANCE
        assert path.read_text(encoding="utf-8").strip() == INSTANCE

    def test_missing_instance_id_is_regenerated_and_persisted(self, env):
        """The regeneration hazard: a lost id orphans every issued grant."""
        (env["state"] / "instance.id").unlink()
        fresh = lic.get_instance_id()
        assert fresh != INSTANCE
        assert len(fresh) == 32 and int(fresh, 16) >= 0  # uuid4().hex
        assert (env["state"] / "instance.id").read_text(encoding="utf-8").strip() == fresh
        assert lic.get_instance_id() == fresh

    def test_instance_id_matches_the_bound_grant(self, env):
        payload = lic.verify_license(
            signed(env, payload_for(env["instance_id"])),
            public_key_material=env["public"],
            expected_instance_id=env["instance_id"],
            now=NOW,
        )
        assert payload["instance_id"] == env["instance_id"]

    def test_grant_for_another_installation_is_refused(self, env):
        with pytest.raises(LicenseError) as excinfo:
            verify(env, signed(env, payload_for(OTHER_INSTANCE)))
        assert excinfo.value.code == "WRONG_INSTANCE"
        assert "different Instance ID" in excinfo.value.message

    def test_default_expectation_comes_from_this_installation(self, env):
        """Calling without an explicit id must bind to the LOCAL instance."""
        assert verify(env, signed(env, payload_for(env["instance_id"])))[
            "instance_id"
        ] == env["instance_id"]
        with pytest.raises(LicenseError) as excinfo:
            lic.verify_license(
                signed(env, payload_for(OTHER_INSTANCE)),
                public_key_material=env["public"],
                now=NOW,
            )
        assert excinfo.value.code == "WRONG_INSTANCE"

    def test_wildcard_grant_binds_to_whichever_installing_activates_it(self, env):
        payload = verify(env, signed(env, payload_for("*")))
        assert payload["instance_id"] == "*"

    def test_wrong_product_is_refused_but_wildcard_passes(self, env, monkeypatch):
        with pytest.raises(LicenseError) as excinfo:
            verify(env, signed(env, payload_for(product="competitor-suite")))
        assert excinfo.value.code == "WRONG_PRODUCT"

        assert verify(env, signed(env, payload_for(product="*")))["product"] == "*"

    def test_operator_can_rename_the_expected_product(self, env, monkeypatch):
        monkeypatch.setenv("LICENSE_PRODUCT_NAME", "iacgenie-selfhosted")
        with pytest.raises(LicenseError) as excinfo:
            verify(env, signed(env, payload_for()))
        assert excinfo.value.code == "WRONG_PRODUCT"

        renamed = verify(env, signed(env, payload_for(product="iacgenie-selfhosted")))
        assert renamed["product"] == "iacgenie-selfhosted"


# ===========================================================================
# Structural validation (runs AFTER the signature check)
# ===========================================================================


class TestPayloadValidation:
    @pytest.mark.parametrize(
        "missing",
        ["edition", "customer", "issued_at", "expires_at"],
    )
    def test_every_required_field_is_demanded(self, env, missing):
        payload = payload_for()
        del payload[missing]
        with pytest.raises(LicenseError) as excinfo:
            verify(env, signed(env, payload))
        assert excinfo.value.code == "BAD_PAYLOAD"

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_blank_binding_fields_are_refused(self, env, blank):
        """product/instance_id are checked BEFORE structure - empty fails loud."""
        with pytest.raises(LicenseError) as excinfo:
            verify(env, signed(env, payload_for(product=blank)))
        assert excinfo.value.code == "WRONG_PRODUCT"

        with pytest.raises(LicenseError) as excinfo:
            verify(env, signed(env, payload_for(blank)))
        assert excinfo.value.code == "WRONG_INSTANCE"

    def test_expiry_before_issue_date_is_nonsense(self, env):
        payload = payload_for(issued_at=NOW, expires_at=NOW - timedelta(seconds=1))
        with pytest.raises(LicenseError) as excinfo:
            verify(env, signed(env, payload))
        assert excinfo.value.code == "BAD_PAYLOAD"

    def test_implausible_future_issue_date_is_nonsense(self, env):
        payload = payload_for(issued_at=NOW + timedelta(days=2))
        with pytest.raises(LicenseError) as excinfo:
            verify(env, signed(env, payload))
        assert excinfo.value.code == "BAD_PAYLOAD"

    def test_negative_grace_window_is_nonsense(self, env):
        with pytest.raises(LicenseError) as excinfo:
            verify(env, signed(env, payload_for(grace_days=-1)))
        assert excinfo.value.code == "BAD_PAYLOAD"

    def test_timestamp_without_timezone_is_read_as_utc(self, env):
        naive = (NOW + timedelta(days=10)).replace(tzinfo=None).isoformat()
        payload = verify(env, signed(env, payload_for(expires_at=datetime.fromisoformat(naive))))
        assert payload["_expires_at"].endswith("+00:00")


# ===========================================================================
# Expiry / grace arithmetic - the boundaries that bite
# ===========================================================================


class TestExpiryBoundaries:
    def evaluate(
        self,
        env,
        *,
        expires_delta: timedelta,
        grace_days: int = lic.DEFAULT_GRACE_DAYS,
        issued_delta: timedelta = timedelta(days=-400),
    ):
        """Evaluate a grant issued ``issued_delta`` before NOW."""
        payload = lic.validate_payload_fields(
            payload_for(
                issued_at=NOW + issued_delta,
                expires_at=NOW + expires_delta,
                grace_days=grace_days,
            ),
            now=NOW,
        )
        return lic.evaluate_payload(payload, now=NOW)

    def test_long_horrow_is_valid_without_warning(self, env):
        st = self.evaluate(env, expires_delta=timedelta(days=31))
        assert st.state == lic.STATE_VALID
        assert st.days_until_expiry == 31
        assert st.warning is None

    @pytest.mark.parametrize("days", [lic.WARNING_WINDOW_DAYS, lic.WARNING_WINDOW_DAYS - 1, 1])
    def test_inside_the_thirty_day_window_we_warn(self, env, days):
        """Exactly 30 days out is ALREADY 'expiring soon' (inclusive bound)."""
        st = self.evaluate(env, expires_delta=timedelta(days=days))
        assert st.state == lic.STATE_EXPIRING_SOON
        assert st.days_until_expiry == days
        assert "renew" in (st.warning or "").lower()

    def test_one_day_past_the_window_boundary_is_plainly_valid(self, env):
        st = self.evaluate(env, expires_delta=timedelta(days=lic.WARNING_WINDOW_DAYS + 1))
        assert st.state == lic.STATE_VALID

    def test_moment_of_expiry_enters_grace(self, env):
        st = self.evaluate(env, expires_delta=timedelta(0))
        assert st.state == lic.STATE_IN_GRACE
        assert st.days_until_expiry == 0
        assert st.days_in_grace_left == lic.DEFAULT_GRACE_DAYS

    def test_hours_into_grace_report_the_remainder(self, env):
        st = self.evaluate(env, expires_delta=-timedelta(hours=6))
        assert st.state == lic.STATE_IN_GRACE
        assert st.days_in_grace_left == lic.DEFAULT_GRACE_DAYS - 1

    def test_last_moment_before_grace_ends_is_still_grace(self, env):
        almost = -(timedelta(days=lic.DEFAULT_GRACE_DAYS) - timedelta(minutes=1))
        st = self.evaluate(env, expires_delta=almost)
        assert st.state == lic.STATE_IN_GRACE
        assert st.days_in_grace_left == 0

    def test_grace_exhausted_means_expired(self, env):
        past = -(timedelta(days=lic.DEFAULT_GRACE_DAYS) + timedelta(minutes=1))
        st = self.evaluate(env, expires_delta=past)
        assert st.state == lic.STATE_EXPIRED
        assert st.days_in_grace_left == 0
        assert st.days_until_expiry < 0
        assert "grace" in (st.warning or "").lower()

    def test_zero_grace_flips_straight_to_expired(self, env):
        """grace_days=0 leaves no cushion: the deadline IS the cutoff."""
        assert self.evaluate(env, expires_delta=timedelta(0), grace_days=0).state == (
            lic.STATE_EXPIRED
        )
        assert self.evaluate(env, expires_delta=-timedelta(hours=1), grace_days=0).state == (
            lic.STATE_EXPIRED
        )
        # ...but a grant that has NOT yet lapsed is still usable, grace or not.
        assert self.evaluate(env, expires_delta=timedelta(hours=1), grace_days=0).state == (
            lic.STATE_EXPIRING_SOON
        )

    def test_custom_grace_window_is_honoured(self, env):
        st = self.evaluate(env, expires_delta=-timedelta(days=3), grace_days=30)
        assert st.state == lic.STATE_IN_GRACE
        assert st.days_in_grace_left == 27
        assert st.grace_ends_at is not None

    def test_status_payload_exposes_everything_the_ui_needs(self, env):
        st = self.evaluate(env, expires_delta=timedelta(days=5))
        dumped = st.as_dict()
        assert dumped["licensed"] is True
        assert dumped["state"] == lic.STATE_EXPIRING_SOON
        assert dumped["edition"] == "enterprise"
        assert dumped["customer"] == "Acme Corp"
        assert dumped["features"] == ["ai", "gov"]
        assert dumped["enforcement_mode"] == "warn-only"
        assert dumped["days_until_expiry"] == 5


# ===========================================================================
# Activation store (offline upload)
# ===========================================================================


class TestActivationStore:
    def test_activate_persists_and_is_reread_by_evaluate_now(self, env):
        text = signed(env, payload_for(env["instance_id"]))
        st = lic.activate_license(text, actor="usr-admin")
        assert st.licensed is True
        assert (env["state"] / "license.lic").read_text(encoding="utf-8") == text

        again = lic.evaluate_now()
        assert again.state == st.state
        assert again.customer == "Acme Corp"
        assert again.instance_id == env["instance_id"]

    def test_activation_uses_real_clock_so_recent_grants_are_live(self, env):
        now = datetime.now(timezone.utc)
        text = signed(
            env,
            payload_for(
                env["instance_id"],
                issued_at=now - timedelta(days=1),
                expires_at=now + timedelta(days=30),
            ),
        )
        assert lic.activate_license(text).state == lic.STATE_EXPIRING_SOON

    @pytest.mark.parametrize(
        "mutation",
        ["foreign-instance", "forged-signature", "garbage", "wrong-product"],
    )
    def test_rejected_activation_writes_nothing(self, env, mutation):
        good = signed(env, payload_for(env["instance_id"]))
        if mutation == "foreign-instance":
            candidate = signed(env, payload_for(OTHER_INSTANCE))
        elif mutation == "wrong-product":
            candidate = signed(env, payload_for(env["instance_id"], product="competitor"))
        elif mutation == "forged-signature":
            envelope = json.loads(good)
            envelope["signature_b64"] = base64.b64encode(b"x" * 64).decode("ascii")
            candidate = json.dumps(envelope)
        else:
            candidate = "<upload a PDF instead>"

        with pytest.raises(LicenseError):
            lic.activate_license(candidate, actor="usr-admin")
        assert not (env["state"] / "license.lic").exists()

    def test_deactivation_removes_the_file_once(self, env):
        lic.activate_license(signed(env, payload_for(env["instance_id"])))
        assert lic.clear_license(actor="usr-admin") is True
        assert not (env["state"] / "license.lic").exists()
        assert lic.clear_license(actor="usr-admin") is False
        assert lic.evaluate_now().state == lic.STATE_NO_LICENSE

    def test_corrupt_stored_file_degrades_to_unlicensed_not_crash(self, env):
        lic.activate_license(signed(env, payload_for(env["instance_id"])))
        (env["state"] / "license.lic").write_text("{ truncated", encoding="utf-8")
        st = lic.evaluate_now()
        assert st.state == lic.STATE_NO_LICENSE
        assert st.licensed is False

    def test_startup_banner_summarises_without_raising(self, env, caplog):
        with caplog.at_level(logging.INFO):
            message = lic.startup_banner()
        assert message == "licensing: state=no_license"
        assert message in caplog.text


# ===========================================================================
# Enforcement posture - warn-only must be the default, always
# ===========================================================================


class TestEnforcementPosture:
    @pytest.mark.parametrize("value", ["true", "TRUE", "1", "yes", "on", " True "])
    def test_explicit_truthy_values_enable_enforcement(self, env, monkeypatch, value):
        monkeypatch.setenv("LICENSE_READ_ONLY_UNTIL_ACTIVATED", value)
        assert lic.enforcement_enabled() is True
        assert lic.evaluate_now().enforcement_mode == "enforce"

    @pytest.mark.parametrize("value", ["false", "0", "no", "off", "", " banana ", "disabled"])
    def test_everything_else_keeps_warn_only(self, env, monkeypatch, value):
        """Including garbage: a typo must not lock anybody out."""
        monkeypatch.setenv("LICENSE_READ_ONLY_UNTIL_ACTIVATED", value)
        assert lic.enforcement_enabled() is False
        assert lic.evaluate_now().enforcement_mode == "warn-only"

    def test_absent_variable_keeps_warn_only(self, env, monkeypatch):
        monkeypatch.delenv("LICENSE_READ_ONLY_UNTIL_ACTIVATED", raising=False)
        assert lic.enforcement_enabled() is False

    def test_warn_only_allows_mutations_even_when_expired(self, env, monkeypatch):
        monkeypatch.delenv("LICENSE_READ_ONLY_UNTIL_ACTIVATED", raising=False)
        now = datetime.now(timezone.utc)
        text = signed(
            env,
            payload_for(
                env["instance_id"],
                issued_at=now - timedelta(days=400),
                expires_at=now - timedelta(days=30),
            ),
        )
        lic.activate_license(text)
        expired = lic.evaluate_now()
        assert expired.state == lic.STATE_EXPIRED
        # ...and yet the install keeps working. This is the anti-bricking rule.
        assert lic.mutations_allowed(expired) is True

    def test_enforcement_blocks_unlicensed_and_expired_only(self, env, monkeypatch):
        monkeypatch.setenv("LICENSE_READ_ONLY_UNTIL_ACTIVATED", "true")
        assert lic.mutations_allowed() is False  # no license at all

        now = datetime.now(timezone.utc)
        healthy = signed(
            env,
            payload_for(env["instance_id"], issued_at=now, expires_at=now + timedelta(days=90)),
        )
        lic.activate_license(healthy)
        assert lic.mutations_allowed() is True

        dead = signed(
            env,
            payload_for(
                env["instance_id"],
                issued_at=now - timedelta(days=400),
                expires_at=now - timedelta(days=60),
            ),
        )
        lic.activate_license(dead)
        assert lic.evaluate_now().state == lic.STATE_EXPIRED
        assert lic.mutations_allowed() is False

        # Grace still permits writes - that is the whole point of a grace window.
        in_grace = signed(
            env,
            payload_for(env["instance_id"], issued_at=now - timedelta(days=10), expires_at=now - timedelta(days=2)),
        )
        lic.activate_license(in_grace)
        assert lic.evaluate_now().state == lic.STATE_IN_GRACE
        assert lic.mutations_allowed() is True

    def test_unlicensed_state_flags_read_only_posture_in_its_warning(self, env, monkeypatch):
        monkeypatch.setenv("LICENSE_READ_ONLY_UNTIL_ACTIVATED", "true")
        st = lic.evaluate_now()
        assert st.state == lic.STATE_NO_LICENSE
        assert "READ-ONLY" in (st.warning or "")
        assert st.activations_supported is True

    def test_activations_unsupported_without_an_issuer_key(self, env, monkeypatch):
        monkeypatch.delenv("LICENSE_PUBLIC_KEY")
        assert lic.evaluate_now().activations_supported is False


# ===========================================================================
# config/license.py - the typed declaration the service rides on
# ===========================================================================


class TestLicenseSettings:
    def test_runtime_settings_track_environment_changes(self, env, monkeypatch):
        from config.license import runtime_settings

        assert runtime_settings().read_only_until_activated is False
        monkeypatch.setenv("LICENSE_READ_ONLY_UNTIL_ACTIVATED", "true")
        assert runtime_settings().read_only_until_activated is True
        monkeypatch.setenv("LICENSE_STATE_DIR", "/somewhere/else")
        assert str(runtime_settings().state_dir) == "/somewhere/else"

    def test_default_state_dir_lives_under_the_backend(self, env, monkeypatch):
        from config.license import BACKEND_ROOT, runtime_settings

        monkeypatch.delenv("LICENSE_STATE_DIR")
        assert runtime_settings().state_dir == Path(BACKEND_ROOT) / "var" / "licensing"

    def test_inline_key_wins_over_the_file(self, env, tmp_path, monkeypatch):
        from config.license import runtime_settings

        key_file = tmp_path / "issuer.pub"
        key_file.write_text("FILE-KEY", encoding="utf-8")
        monkeypatch.setenv("LICENSE_PUBLIC_KEY_FILE", str(key_file))
        monkeypatch.setenv("LICENSE_PUBLIC_KEY", "INLINE-KEY")
        assert runtime_settings().public_key_material() == "INLINE-KEY"

        monkeypatch.delenv("LICENSE_PUBLIC_KEY")
        assert runtime_settings().public_key_material() == "FILE-KEY"

    def test_missing_key_file_yields_none_not_an_exception(self, env, tmp_path, monkeypatch):
        from config.license import runtime_settings

        monkeypatch.delenv("LICENSE_PUBLIC_KEY", raising=False)
        monkeypatch.setenv("LICENSE_PUBLIC_KEY_FILE", str(tmp_path / "absent.pub"))
        assert runtime_settings().public_key_material() is None

    def test_blank_toggle_value_is_not_enforcement(self, env, monkeypatch):
        from config.license import runtime_settings

        monkeypatch.setenv("LICENSE_READ_ONLY_UNTIL_ACTIVATED", "   ")
        assert runtime_settings().read_only_until_activated is False
