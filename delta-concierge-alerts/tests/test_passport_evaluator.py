"""Tests for the passport evaluator."""

from datetime import date

from src.evaluators.passport_evaluator import evaluate_passport_expiry
from src.models.types import AlertSeverity

from tests.conftest import make_itinerary, make_profile, make_segment


class TestMissingPassportInfo:
    """Missing passport number or expiry triggers CRITICAL with validation error."""

    def test_missing_passport_number(self, base_requirements):
        profile = make_profile(passport_number=None, passport_expiry=date(2034, 1, 1))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == ["Passport information is incomplete"]
        assert len(result.validation_errors) == 1
        assert result.validation_errors[0].field == "passport_number"
        assert result.validation_errors[0].code == "MISSING_PASSPORT_INFO"

    def test_missing_passport_expiry(self, base_requirements):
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

    def test_both_passport_fields_missing(self, base_requirements):
        profile = make_profile(passport_number=None, passport_expiry=None)
        segment = make_segment(destination="DE", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.validation_errors) == 1
        assert result.validation_errors[0].field == "passport_number"


class TestExpiredPassport:
    """Passport already expired before today triggers CRITICAL."""

    def test_passport_already_expired(self, base_requirements):
        profile = make_profile(passport_expiry=date(2020, 1, 1))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == ["Passport has expired"]
        assert result.validation_errors == []


class TestPassportExpiresBeforeDeparture:
    """Passport valid today but expiring before segment departure triggers CRITICAL."""

    def test_expires_before_departure_date(self, base_requirements):
        profile = make_profile(passport_expiry=date(2030, 5, 1))
        segment = make_segment(destination="DE", departure=date(2030, 6, 1), flight_number="DL100")
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == ["Passport expires before departure on DL100 to DE"]

    def test_layover_segment_expires_before_departure(self, base_requirements):
        profile = make_profile(passport_expiry=date(2030, 5, 1))
        segment = make_segment(
            destination="DE",
            departure=date(2030, 6, 1),
            flight_number="DL150",
            is_layover=True,
        )
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert any("expires before departure on DL150 to DE" in r for r in result.reasons)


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

    def test_layover_below_country_minimum(self, base_requirements):
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        segment = make_segment(
            destination="CN",
            departure=date(2030, 9, 1),
            flight_number="DL210",
            is_layover=True,
        )
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert any("does not meet CN's 6-month" in r for r in result.reasons)


class TestPassportExpiringWithinSixMonths:
    """Passport meets country minimum but expires within 6 months triggers INFO."""

    def test_valid_for_schengen_but_within_six_months_triggers_info(self, base_requirements):
        # Passport expires 4.5 months after departure to DE (meets 3-month min, < 6 months)
        profile = make_profile(passport_expiry=date(2031, 1, 15))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL100")
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.INFO
        assert any("Passport expiring within 6 months" in r and "DL100 to DE" in r for r in result.reasons)

    def test_exactly_at_3_month_minimum_triggers_info(self, base_requirements):
        # Exactly 3 months after departure meets DE's 3-month minimum, still under 6-month advisory
        profile = make_profile(passport_expiry=date(2030, 12, 1))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL100")
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.INFO
        assert any("Passport expiring within 6 months" in r for r in result.reasons)


class TestPassportValid:
    """A fully valid passport triggers no alert."""

    def test_no_alert_when_passport_is_valid(self, base_requirements):
        # Passport valid for 4+ years — well above any threshold
        profile = make_profile(passport_expiry=date(2034, 6, 1))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []

    def test_exactly_at_6_month_threshold_triggers_no_alert(self, base_requirements):
        profile = make_profile(passport_expiry=date(2031, 3, 1))
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []

    def test_empty_itinerary_triggers_no_alert(self, base_requirements):
        profile = make_profile(passport_expiry=date(2034, 6, 1))
        itinerary = make_itinerary()

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []
        assert result.segments_evaluated == []


class TestFallbackCountryRequirements:
    """Destinations absent from passed requirements fall back to country_requirements defaults."""

    def test_unknown_country_falls_back_to_default_6_month_rule(self, base_requirements):
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        segment = make_segment(destination="ZZ", departure=date(2030, 9, 1), flight_number="DL999")
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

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

    def test_critical_overrides_info_across_segments(self, base_requirements):
        # Segment 1: DE -> 4 months remaining -> INFO
        # Segment 2: CN -> 4 months remaining (needs 6) -> CRITICAL
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        seg_de = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL100")
        seg_cn = make_segment(destination="CN", departure=date(2030, 9, 1), flight_number="DL200")
        itinerary = make_itinerary(seg_de, seg_cn)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2

    def test_info_does_not_downgrade_critical_across_segments(self, base_requirements):
        # Segment 1: CN -> 4 months remaining (needs 6) -> CRITICAL
        # Segment 2: DE -> 4 months remaining -> INFO
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        seg_cn = make_segment(destination="CN", departure=date(2030, 9, 1), flight_number="DL100")
        seg_de = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL200")
        itinerary = make_itinerary(seg_cn, seg_de)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2
