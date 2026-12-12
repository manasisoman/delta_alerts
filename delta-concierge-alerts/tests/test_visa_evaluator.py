"""Unit tests for the visa evaluator."""

from datetime import date, timedelta

from src.evaluators.visa_evaluator import evaluate_visa_requirements
from src.models.types import AlertSeverity, TravelDocRequirements, VisaRecord

from tests.conftest import make_itinerary, make_profile, make_segment


def _make_visa(
    country_code: str = "CN",
    visa_type: str = "TOURIST",
    issue_date: date = date(2028, 1, 1),
    expiry_date: date = date(2032, 1, 1),
    visa_number: str = "V100",
) -> VisaRecord:
    """Build a VisaRecord with far-future valid defaults."""
    return VisaRecord(
        country_code=country_code,
        visa_type=visa_type,
        issue_date=issue_date,
        expiry_date=expiry_date,
        visa_number=visa_number,
    )


class TestValidVisa:
    """Valid visa beyond the warning window or empty itinerary produces no alert."""

    def test_valid_visa_well_beyond_warning_window(self, base_requirements):
        visa = _make_visa(country_code="CN", expiry_date=date(2032, 1, 1))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []
        assert result.validation_errors == []
        assert result.segments_evaluated == [segment]
        assert result.profile == profile

    def test_valid_visa_one_day_after_warning_window(self, base_requirements):
        departure = date(2030, 9, 1)
        visa = _make_visa(country_code="CN", expiry_date=departure + timedelta(days=31))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=departure)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []

    def test_empty_itinerary_produces_no_alert(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        itinerary = make_itinerary()

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []
        assert result.segments_evaluated == []


class TestVisaNotRequired:
    """Destinations with requires_visa=False are skipped without alerting."""

    def test_country_not_requiring_visa_is_skipped(self):
        requirements = {
            "XA": TravelDocRequirements(
                country_code="XA",
                requires_visa=False,
                transit_visa_required=False,
                passport_validity_months=6,
                visa_exempt_nationalities=[],
            ),
        }
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="XA", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestVisaExemptNationality:
    """Travelers whose nationality is visa-exempt for the destination do not alert."""

    def test_visa_exempt_nationality_is_skipped(self, base_requirements):
        profile = make_profile(nationality="US", visa_records=[])
        segment = make_segment(destination="DE", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestMissingVisa:
    """No visa on file for a country that requires one → CRITICAL."""

    def test_no_visa_for_required_country(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "No visa on file for CN" in result.reasons

    def test_visa_for_other_country_does_not_satisfy_destination(self, base_requirements):
        visa = _make_visa(country_code="JP", expiry_date=date(2032, 1, 1))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "No visa on file for CN" in result.reasons


class TestExpiredVisa:
    """Visa on file but already expired → CRITICAL."""

    def test_visa_expired_before_today(self, base_requirements):
        visa = VisaRecord(
            country_code="CN", visa_type="TOURIST",
            issue_date=date(2020, 1, 1), expiry_date=date(2022, 1, 1),
            visa_number="V001",
        )
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "Visa for CN has expired" in result.reasons


class TestVisaExpiresBeforeTravel:
    """Visa expires before departure (but after today) → CRITICAL."""

    def test_visa_expires_before_departure(self, base_requirements):
        visa = VisaRecord(
            country_code="CN", visa_type="TOURIST",
            issue_date=date(2028, 1, 1), expiry_date=date(2030, 7, 1),
            visa_number="V002",
        )
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "Visa for CN expires before date of travel" in result.reasons


class TestVisaExpiresOnTravelDate:
    """Visa expiring on the exact departure date → WARNING."""

    def test_visa_expires_on_departure_date(self, base_requirements):
        departure = date(2030, 9, 1)
        visa = _make_visa(country_code="CN", expiry_date=departure)
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=departure)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.WARNING
        assert "Visa for CN expires on date of travel" in result.reasons


class TestVisaExpiresWithinWarningWindow:
    """Visa expiring within 30 days after departure → INFO."""

    def test_visa_expires_within_30_days_of_departure(self, base_requirements):
        departure = date(2030, 9, 1)
        visa = _make_visa(country_code="CN", expiry_date=departure + timedelta(days=15))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=departure)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.INFO
        assert "Visa for CN expires within 30 days of travel" in result.reasons

    def test_visa_expires_exactly_on_30_day_boundary(self, base_requirements):
        departure = date(2030, 9, 1)
        visa = _make_visa(country_code="CN", expiry_date=departure + timedelta(days=30))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=departure)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.INFO
        assert "Visa for CN expires within 30 days of travel" in result.reasons


class TestLayoverWithTransitVisaRequired:
    """Layovers require a visa only when transit_visa_required is True."""

    def test_layover_with_transit_visa_required(self, base_requirements):
        """China requires transit visa → layover without visa should alert."""
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1), is_layover=True)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL

    def test_layover_with_transit_visa_required_and_valid_visa_passes(self, base_requirements):
        visa = _make_visa(country_code="CN", expiry_date=date(2032, 1, 1))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1), is_layover=True)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestLayoverWithoutTransitVisaRequired:
    """Layovers in countries where transit_visa_required is False are skipped."""

    def test_layover_without_transit_visa_required_is_skipped(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="DE", departure=date(2030, 9, 1), is_layover=True)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestMultipleVisaSelection:
    """When multiple visas match a destination, the latest expiry date wins."""

    def test_latest_expiry_visa_selected_over_expired_visa(self, base_requirements):
        expired_visa = _make_visa(
            country_code="CN",
            issue_date=date(2019, 1, 1),
            expiry_date=date(2021, 1, 1),
            visa_number="V-OLD",
        )
        valid_visa = _make_visa(
            country_code="CN",
            issue_date=date(2028, 1, 1),
            expiry_date=date(2032, 1, 1),
            visa_number="V-NEW",
        )
        profile = make_profile(nationality="IN", visa_records=[expired_visa, valid_visa])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []

    def test_latest_expiry_visa_selected_regardless_of_record_order(self, base_requirements):
        valid_visa = _make_visa(
            country_code="CN",
            issue_date=date(2028, 1, 1),
            expiry_date=date(2032, 1, 1),
            visa_number="V-NEW",
        )
        expired_visa = _make_visa(
            country_code="CN",
            issue_date=date(2019, 1, 1),
            expiry_date=date(2021, 1, 1),
            visa_number="V-OLD",
        )
        profile = make_profile(nationality="IN", visa_records=[valid_visa, expired_visa])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestFallbackCountryRequirements:
    """Destinations absent from requirements fall back to default country requirements."""

    def test_unknown_destination_falls_back_to_default_visa_required(self, base_requirements):
        profile = make_profile(nationality="US", visa_records=[])
        segment = make_segment(destination="ZZ", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "No visa on file for ZZ" in result.reasons

    def test_unknown_destination_layover_uses_default_no_transit_visa(self, base_requirements):
        profile = make_profile(nationality="US", visa_records=[])
        segment = make_segment(destination="ZZ", departure=date(2030, 9, 1), is_layover=True)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestSeverityConsolidation:
    """Highest severity across multiple segments wins regardless of segment order."""

    def test_higher_severity_overrides_lower_severity(self, base_requirements):
        departure = date(2030, 9, 1)
        de_visa = _make_visa(country_code="DE", expiry_date=departure + timedelta(days=15))
        cn_visa = _make_visa(country_code="CN", expiry_date=departure)
        profile = make_profile(nationality="IN", visa_records=[de_visa, cn_visa])
        seg_de = make_segment(destination="DE", departure=departure, flight_number="DL100")
        seg_cn = make_segment(destination="CN", departure=departure, flight_number="DL200")
        itinerary = make_itinerary(seg_de, seg_cn)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.WARNING
        assert len(result.reasons) == 2

    def test_critical_overrides_warning(self, base_requirements):
        departure = date(2030, 9, 1)
        de_visa = _make_visa(country_code="DE", expiry_date=departure)
        profile = make_profile(nationality="IN", visa_records=[de_visa])
        seg_de = make_segment(destination="DE", departure=departure, flight_number="DL100")
        seg_cn = make_segment(destination="CN", departure=departure, flight_number="DL200")
        itinerary = make_itinerary(seg_de, seg_cn)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2

    def test_lower_severity_does_not_downgrade_higher_severity(self, base_requirements):
        departure = date(2030, 9, 1)
        de_visa = _make_visa(country_code="DE", expiry_date=departure + timedelta(days=10))
        profile = make_profile(nationality="IN", visa_records=[de_visa])
        seg_cn = make_segment(destination="CN", departure=departure, flight_number="DL100")
        seg_de = make_segment(destination="DE", departure=departure, flight_number="DL200")
        itinerary = make_itinerary(seg_cn, seg_de)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2


class TestItineraryChangeReevaluation:
    """Re-evaluating when a traveler's itinerary changes reflects the new travel date."""

    def test_rescheduled_later_departure_triggers_expiry_before_travel(self, base_requirements):
        visa = _make_visa(country_code="CN", expiry_date=date(2030, 8, 1))
        profile = make_profile(nationality="IN", visa_records=[visa])
        original_itinerary = make_itinerary(
            make_segment(destination="CN", departure=date(2030, 6, 1))
        )
        rescheduled_itinerary = make_itinerary(
            make_segment(destination="CN", departure=date(2030, 9, 1))
        )

        original_result = evaluate_visa_requirements(profile, original_itinerary, base_requirements)
        rescheduled_result = evaluate_visa_requirements(
            profile, rescheduled_itinerary, base_requirements
        )

        assert original_result.is_alert_required is False
        assert rescheduled_result.is_alert_required is True
        assert rescheduled_result.severity == AlertSeverity.CRITICAL
        assert "Visa for CN expires before date of travel" in rescheduled_result.reasons
