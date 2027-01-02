"""Tests for the passport evaluator."""

from datetime import date

from src.evaluators.passport_evaluator import evaluate_passport_expiry
from src.models.types import AlertSeverity

from tests.conftest import make_itinerary, make_profile, make_segment


class TestMissingPassportInfo:
    """Missing passport number or expiry triggers a CRITICAL validation alert."""

    def test_missing_passport_number(self, base_requirements):
        profile = make_profile(passport_number=None)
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
        profile = make_profile(passport_expiry=None)
        segment = make_segment(destination="DE", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == ["Passport information is incomplete"]
        assert len(result.validation_errors) == 1
        assert result.validation_errors[0].field == "passport_expiry"
        assert result.validation_errors[0].code == "MISSING_PASSPORT_INFO"


class TestExpiredPassport:
    """A passport already expired before today triggers an immediate CRITICAL alert."""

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
    """A passport valid today but expiring before segment departure triggers CRITICAL."""

    def test_expires_before_departure_date(self, base_requirements):
        profile = make_profile(passport_expiry=date(2030, 8, 1))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL100")
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert any(
            "Passport expires before departure on DL100 to DE" in r for r in result.reasons
        )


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

    def test_layover_segment_is_evaluated(self, base_requirements):
        # Layover in China still requires 6-month validity
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        segment = make_segment(
            destination="CN",
            departure=date(2030, 9, 1),
            is_layover=True,
            flight_number="DL250",
        )
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert any("does not meet CN's 6-month" in r for r in result.reasons)


class TestPassportExpiringWithinSixMonths:
    """Passport meeting country minimum but expiring within 6 months triggers INFO."""

    def test_advisory_info_when_valid_but_under_6_months(self, base_requirements):
        # Passport expires 4 months after departure to DE (meets 3-month min, under 6-month advisory)
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL100")
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.INFO
        assert any(
            "Passport expiring within 6 months" in r and "DL100 to DE" in r
            for r in result.reasons
        )

    def test_no_alert_at_exact_6_month_boundary(self, base_requirements):
        # Passport expires exactly 6 months after departure — no advisory alert
        profile = make_profile(passport_expiry=date(2031, 3, 1))
        segment = make_segment(destination="DE", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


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

    def test_empty_itinerary_triggers_no_alert(self, base_requirements):
        profile = make_profile(passport_expiry=date(2035, 6, 1))
        itinerary = make_itinerary()

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestRequirementsFallback:
    """Destinations absent from passed requirements fall back to country_requirements."""

    def test_falls_back_to_known_country_requirements(self, base_requirements):
        # FR is not in base_requirements; default data specifies 3-month Schengen validity
        profile = make_profile(passport_expiry=date(2030, 10, 15))
        segment = make_segment(destination="FR", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert any("does not meet FR's 3-month" in r for r in result.reasons)

    def test_falls_back_to_global_default_for_unknown_country(self, base_requirements):
        # ZZ is not in base_requirements or COUNTRY_REQUIREMENTS; global default is 6 months
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        segment = make_segment(destination="ZZ", departure=date(2030, 9, 1))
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

    def test_critical_overrides_info(self, base_requirements):
        # Segment 1: DE -> 4 months validity -> INFO
        # Segment 2: CN -> 4 months validity (under 6-month min) -> CRITICAL
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        seg_de = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL100")
        seg_cn = make_segment(destination="CN", departure=date(2030, 9, 5), flight_number="DL200")
        itinerary = make_itinerary(seg_de, seg_cn)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2

    def test_critical_retained_when_followed_by_info(self, base_requirements):
        # Segment 1: CN -> 4 months validity (under 6-month min) -> CRITICAL
        # Segment 2: DE -> 4 months validity -> INFO (does not downgrade CRITICAL)
        profile = make_profile(passport_expiry=date(2031, 1, 1))
        seg_cn = make_segment(destination="CN", departure=date(2030, 9, 1), flight_number="DL100")
        seg_de = make_segment(destination="DE", departure=date(2030, 9, 5), flight_number="DL200")
        itinerary = make_itinerary(seg_cn, seg_de)

        result = evaluate_passport_expiry(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2
