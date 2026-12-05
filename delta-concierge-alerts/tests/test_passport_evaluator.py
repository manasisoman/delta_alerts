"""Tests for the passport evaluator."""

from datetime import date

import src.data.country_requirements as country_requirements_mod
from src.evaluators.passport_evaluator import evaluate_passport_expiry
from src.models.types import AlertSeverity, TravelDocRequirements

from tests.conftest import make_itinerary, make_profile, make_segment


def _requirements(code: str, months: int) -> TravelDocRequirements:
    return TravelDocRequirements(
        country_code=code,
        requires_visa=False,
        transit_visa_required=False,
        passport_validity_months=months,
        visa_exempt_nationalities=[],
    )


class TestMissingPassportInfo:
    """Missing passport number or expiry short-circuits to a CRITICAL alert."""

    def test_missing_passport_number(self, base_requirements):
        profile = make_profile(passport_number=None)
        itinerary = make_itinerary(make_segment(departure=date(2030, 9, 1)))

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == ["Passport information is incomplete"]
        assert len(result.validation_errors) == 1
        assert result.validation_errors[0].field == "passport_number"
        assert result.validation_errors[0].code == "MISSING_PASSPORT_INFO"
        assert result.segments_evaluated == itinerary.segments

    def test_missing_passport_expiry(self, base_requirements):
        profile = make_profile(passport_expiry=None)
        itinerary = make_itinerary(make_segment(departure=date(2030, 9, 1)))

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert result.validation_errors[0].field == "passport_expiry"
        assert result.validation_errors[0].code == "MISSING_PASSPORT_INFO"


class TestPassportAlreadyExpired:
    """A passport that expired before today is CRITICAL regardless of segments."""

    def test_expired_passport(self, base_requirements):
        profile = make_profile(passport_expiry=date(2020, 1, 1))
        itinerary = make_itinerary(make_segment(departure=date(2030, 9, 1)))

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == ["Passport has expired"]
        assert result.validation_errors == []


class TestPassportExpiresBeforeDeparture:
    """A passport that expires before a segment's departure is CRITICAL."""

    def test_expires_before_departure(self, base_requirements):
        profile = make_profile(passport_expiry=date(2030, 6, 1))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL300")
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == ["Passport expires before departure on DL300 to DE"]


class TestPassportBelowCountryMinimum:
    """Passport valid but under the destination's required validity window."""

    def test_below_3_month_schengen_requirement(self, base_requirements):
        # Passport expires 2 months after departure to Germany (needs 3)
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

    def test_expiry_exactly_at_threshold_meets_requirement(self, base_requirements):
        # Expiry exactly 6 months after departure satisfies CN's 6-month rule
        profile = make_profile(passport_expiry=date(2031, 3, 1))
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None


class TestPassportExpiringSoonAdvisory:
    """Meeting a short country rule but expiring within 6 months yields INFO."""

    def test_info_when_within_six_months_of_travel(self, base_requirements):
        # DE needs 3 months; passport has 4 months left at departure
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL400")
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.INFO
        assert len(result.reasons) == 1
        assert "consider renewing before DL400 to DE" in result.reasons[0]


class TestPassportValid:
    """A fully valid passport triggers no alert."""

    def test_no_alert_when_passport_is_valid(self, base_requirements):
        profile = make_profile(passport_expiry=date(2035, 6, 1))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []
        assert result.validation_errors == []

    def test_no_alert_for_empty_itinerary(self, base_requirements):
        profile = make_profile(passport_expiry=date(2035, 6, 1))
        itinerary = make_itinerary()

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None


class TestLayoverSegments:
    """Layover segments are evaluated against their country's rules too."""

    def test_layover_below_requirement_is_critical(self, base_requirements):
        # Layover in CN (6-month rule) fails; final DE leg (3-month rule) passes
        profile = make_profile(passport_expiry=date(2031, 1, 15))
        layover = make_segment(
            destination="CN", departure=date(2030, 9, 1), is_layover=True, flight_number="DL500"
        )
        final = make_segment(destination="DE", departure=date(2030, 9, 2), flight_number="DL501")
        itinerary = make_itinerary(layover, final)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.severity == AlertSeverity.CRITICAL
        assert any("does not meet CN's 6-month" in r and "DL500" in r for r in result.reasons)


class TestRequirementsFallback:
    """Destinations missing from the requirements dict fall back to get_requirements."""

    def test_falls_back_to_country_requirements_data(self):
        original = country_requirements_mod.COUNTRY_REQUIREMENTS
        country_requirements_mod.COUNTRY_REQUIREMENTS = {"XA": _requirements("XA", 3)}
        try:
            # 4 months of validity: passes XA's 3-month rule, so only INFO
            profile = make_profile(passport_expiry=date(2031, 1, 1))
            itinerary = make_itinerary(make_segment(destination="XA", departure=date(2030, 9, 1)))

            result = evaluate_passport_expiry(profile, itinerary, {})
        finally:
            country_requirements_mod.COUNTRY_REQUIREMENTS = original

        assert result.severity == AlertSeverity.INFO

    def test_unknown_country_uses_default_six_month_rule(self):
        original = country_requirements_mod.COUNTRY_REQUIREMENTS
        country_requirements_mod.COUNTRY_REQUIREMENTS = {}
        try:
            profile = make_profile(passport_expiry=date(2031, 1, 1))
            itinerary = make_itinerary(make_segment(destination="XZ", departure=date(2030, 9, 1)))

            result = evaluate_passport_expiry(profile, itinerary, {})
        finally:
            country_requirements_mod.COUNTRY_REQUIREMENTS = original

        assert result.severity == AlertSeverity.CRITICAL
        assert any("does not meet XZ's 6-month" in r for r in result.reasons)

    def test_provided_requirements_take_precedence(self):
        requirements = {"XB": _requirements("XB", 3)}
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        itinerary = make_itinerary(make_segment(destination="XB", departure=date(2030, 9, 1)))

        result = evaluate_passport_expiry(profile, itinerary, requirements)

        assert result.severity == AlertSeverity.INFO


class TestItineraryChange:
    """Re-evaluating after an itinerary change reflects the new segments."""

    def test_later_departure_turns_valid_passport_critical(self, base_requirements):
        profile = make_profile(passport_expiry=date(2031, 6, 1))
        original = make_itinerary(make_segment(destination="CN", departure=date(2030, 9, 1)))
        changed = make_itinerary(make_segment(destination="CN", departure=date(2031, 2, 1)))

        before = evaluate_passport_expiry(profile, original, base_requirements)
        after = evaluate_passport_expiry(profile, changed, base_requirements)

        assert before.is_alert_required is False
        assert after.severity == AlertSeverity.CRITICAL

    def test_destination_change_to_shorter_rule_downgrades_to_info(self, base_requirements):
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        original = make_itinerary(make_segment(destination="CN", departure=date(2030, 9, 1)))
        changed = make_itinerary(make_segment(destination="DE", departure=date(2030, 9, 1)))

        before = evaluate_passport_expiry(profile, original, base_requirements)
        after = evaluate_passport_expiry(profile, changed, base_requirements)

        assert before.severity == AlertSeverity.CRITICAL
        assert after.severity == AlertSeverity.INFO


class TestSeverityConsolidation:
    """Highest severity across multiple segments wins."""

    def test_critical_overrides_warning(self, base_requirements):
        # Segment 1: DE → passport under 3-month min → CRITICAL
        # Segment 2: CN → passport expires before departure → CRITICAL
        profile = make_profile(passport_expiry=date(2030, 10, 15))
        seg_de = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL100")
        seg_cn = make_segment(destination="CN", departure=date(2030, 11, 1), flight_number="DL200")
        itinerary = make_itinerary(seg_de, seg_cn)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2

    def test_later_critical_overrides_earlier_info(self, base_requirements):
        # Segment 1: DE → meets 3-month rule but under 6 months → INFO
        # Segment 2: CN → under 6-month rule → CRITICAL
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        seg_de = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL100")
        seg_cn = make_segment(destination="CN", departure=date(2030, 9, 5), flight_number="DL200")
        itinerary = make_itinerary(seg_de, seg_cn)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2

    def test_later_info_does_not_downgrade_earlier_critical(self, base_requirements):
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        seg_cn = make_segment(destination="CN", departure=date(2030, 9, 1), flight_number="DL200")
        seg_de = make_segment(destination="DE", departure=date(2030, 9, 5), flight_number="DL100")
        itinerary = make_itinerary(seg_cn, seg_de)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2

    def test_multiple_info_segments_stay_info(self, base_requirements):
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        seg1 = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL100")
        seg2 = make_segment(destination="DE", departure=date(2030, 9, 10), flight_number="DL101")
        itinerary = make_itinerary(seg1, seg2)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.severity == AlertSeverity.INFO
        assert len(result.reasons) == 2
