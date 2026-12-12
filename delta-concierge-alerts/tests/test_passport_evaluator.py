"""Tests for the passport evaluator."""

from datetime import date

import src.data.country_requirements as country_reqs_mod
from src.evaluators.passport_evaluator import evaluate_passport_expiry
from src.models.types import AlertSeverity, TravelDocRequirements

from tests.conftest import make_itinerary, make_profile, make_segment


class TestMissingPassportInfo:
    """Missing passport number or expiry triggers a CRITICAL alert with a validation error."""

    def test_missing_passport_number_returns_critical(self, base_requirements):
        profile = make_profile(passport_number=None, passport_expiry=date(2035, 1, 1))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == ["Passport information is incomplete"]
        assert len(result.validation_errors) == 1
        assert result.validation_errors[0].field == "passport_number"
        assert result.validation_errors[0].code == "MISSING_PASSPORT_INFO"

    def test_missing_passport_expiry_returns_critical(self, base_requirements):
        profile = make_profile(passport_number="P123456", passport_expiry=None)
        segment = make_segment(destination="DE", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == ["Passport information is incomplete"]
        assert len(result.validation_errors) == 1
        assert result.validation_errors[0].field == "passport_expiry"
        assert result.validation_errors[0].code == "MISSING_PASSPORT_INFO"

    def test_missing_both_passport_fields_reports_passport_number(self, base_requirements):
        profile = make_profile(passport_number=None, passport_expiry=None)
        segment = make_segment(destination="DE", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert result.validation_errors[0].field == "passport_number"
        assert result.validation_errors[0].code == "MISSING_PASSPORT_INFO"


class TestExpiredPassport:
    """A passport already expired relative to today triggers a CRITICAL alert."""

    def test_already_expired_passport_returns_critical(self, base_requirements):
        profile = make_profile(passport_expiry=date(2020, 1, 1))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == ["Passport has expired"]
        assert result.validation_errors == []


class TestPassportExpiresBeforeDeparture:
    """A passport not yet expired today but expiring before segment departure is CRITICAL."""

    def test_expires_before_departure_returns_critical(self, base_requirements):
        profile = make_profile(passport_expiry=date(2030, 8, 1))
        segment = make_segment(
            destination="DE", departure=date(2030, 9, 1), flight_number="DL100"
        )
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == [
            "Passport expires before departure on DL100 to DE"
        ]

    def test_expires_on_departure_date_triggers_validity_requirement(self, base_requirements):
        profile = make_profile(passport_expiry=date(2030, 9, 1))
        segment = make_segment(
            destination="DE", departure=date(2030, 9, 1), flight_number="DL100"
        )
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert any("does not meet DE's 3-month" in r for r in result.reasons)


class TestPassportBelowCountryMinimum:
    """Passport valid but under the destination's required validity window."""

    def test_below_3_month_schengen_requirement(self, base_requirements):
        # Passport expires 1.5 months after departure to Germany (needs 3)
        profile = make_profile(passport_expiry=date(2030, 10, 15))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert any("does not meet DE's 3-month" in r for r in result.reasons)

    def test_below_6_month_requirement(self, base_requirements):
        # Passport expires 4 months after departure to China (needs 6)
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert any("does not meet CN's 6-month" in r for r in result.reasons)


class TestPassportExpiringWithinSixMonths:
    """Passport meets destination minimum (< 6 months) but expires within 6 months triggers INFO."""

    def test_meets_3_month_minimum_but_under_6_months_returns_info(self, base_requirements):
        # 4.5 months remaining at departure: satisfies DE's 3-month rule, triggers 6-month advisory
        profile = make_profile(passport_expiry=date(2031, 1, 15))
        segment = make_segment(
            destination="DE", departure=date(2030, 9, 1), flight_number="DL100"
        )
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.INFO
        assert any(
            "Passport expiring within 6 months" in r and "DL100" in r and "DE" in r
            for r in result.reasons
        )

    def test_exactly_3_months_validity_for_schengen_returns_info(self, base_requirements):
        # Boundary: exactly 3 months after departure meets DE's 3-month min, still < 6 months
        profile = make_profile(passport_expiry=date(2030, 12, 1))
        segment = make_segment(
            destination="DE", departure=date(2030, 9, 1), flight_number="DL100"
        )
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.INFO
        assert any("Passport expiring within 6 months" in r for r in result.reasons)


class TestPassportValid:
    """A fully valid passport triggers no alert."""

    def test_no_alert_when_passport_is_valid(self, base_requirements):
        # Passport valid for 4+ years — well above any threshold
        profile = make_profile(passport_expiry=date(2035, 6, 1))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []

    def test_exactly_6_months_validity_triggers_no_alert(self, base_requirements):
        # Boundary: exactly 6 months after departure meets both 6-month minimum and advisory threshold
        profile = make_profile(passport_expiry=date(2031, 3, 1))
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []

    def test_empty_itinerary_triggers_no_alert(self, base_requirements):
        profile = make_profile(passport_expiry=date(2035, 6, 1))
        itinerary = make_itinerary()

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []
        assert result.segments_evaluated == []


class TestLayoverSegments:
    """Layover segments are still evaluated for passport validity."""

    def test_layover_segment_is_evaluated_for_passport_validity(self, base_requirements):
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        layover = make_segment(
            destination="CN",
            departure=date(2030, 9, 1),
            is_layover=True,
            flight_number="DL300",
        )
        itinerary = make_itinerary(layover)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert any("does not meet CN's 6-month" in r and "DL300" in r for r in result.reasons)


class TestRequirementsFallback:
    """Destinations omitted from the requirements dict fall back to get_requirements()."""

    def test_destination_missing_from_requirements_uses_country_requirements(self):
        original = country_reqs_mod.COUNTRY_REQUIREMENTS
        country_reqs_mod.COUNTRY_REQUIREMENTS = {
            "XA": TravelDocRequirements(
                country_code="XA",
                requires_visa=False,
                transit_visa_required=False,
                passport_validity_months=3,
                visa_exempt_nationalities=[],
            )
        }
        try:
            profile = make_profile(passport_expiry=date(2030, 10, 15))
            segment = make_segment(destination="XA", departure=date(2030, 9, 1))
            itinerary = make_itinerary(segment)

            result = evaluate_passport_expiry(profile, itinerary, {})
        finally:
            country_reqs_mod.COUNTRY_REQUIREMENTS = original

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert any("does not meet XA's 3-month" in r for r in result.reasons)

    def test_unknown_country_falls_back_to_default_6_month_requirement(self):
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        segment = make_segment(destination="ZZ", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, {})

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert any("does not meet ZZ's 6-month" in r for r in result.reasons)


class TestSeverityConsolidation:
    """Highest severity across multiple segments wins."""

    def test_critical_overrides_warning(self, base_requirements):
        # Segment 1: DE -> passport under 3-month min -> CRITICAL
        # Segment 2: CN -> passport expires before departure -> CRITICAL
        profile = make_profile(passport_expiry=date(2030, 10, 15))
        seg_de = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL100")
        seg_cn = make_segment(destination="CN", departure=date(2030, 11, 1), flight_number="DL200")
        itinerary = make_itinerary(seg_de, seg_cn)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2

    def test_critical_overrides_info_when_info_comes_first(self, base_requirements):
        # Segment 1: DE -> 4 months validity -> INFO
        # Segment 2: CN -> 4 months validity (< 6-month min) -> CRITICAL
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        seg_de = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL100")
        seg_cn = make_segment(destination="CN", departure=date(2030, 9, 1), flight_number="DL200")
        itinerary = make_itinerary(seg_de, seg_cn)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2
        assert any("Passport expiring within 6 months" in r for r in result.reasons)
        assert any("does not meet CN's 6-month" in r for r in result.reasons)

    def test_critical_retained_when_info_follows_critical(self, base_requirements):
        # Segment 1: CN -> under 6-month min -> CRITICAL
        # Segment 2: DE -> 4 months validity -> INFO (should not downgrade CRITICAL)
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        seg_cn = make_segment(destination="CN", departure=date(2030, 9, 1), flight_number="DL100")
        seg_de = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL200")
        itinerary = make_itinerary(seg_cn, seg_de)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2

    def test_itinerary_change_to_stricter_destination_escalates_severity(self, base_requirements):
        # Original itinerary to DE (3-month min) yields INFO; updated itinerary to CN (6-month min) yields CRITICAL
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        original = make_itinerary(
            make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL100")
        )
        updated = make_itinerary(
            make_segment(destination="CN", departure=date(2030, 9, 1), flight_number="DL200")
        )

        original_result = evaluate_passport_expiry(profile, original, base_requirements)
        updated_result = evaluate_passport_expiry(profile, updated, base_requirements)

        assert original_result.severity == AlertSeverity.INFO
        assert updated_result.severity == AlertSeverity.CRITICAL
