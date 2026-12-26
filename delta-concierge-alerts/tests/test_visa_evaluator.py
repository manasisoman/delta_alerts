"""Unit tests for the visa requirements evaluator."""

from datetime import date, timedelta

from src.evaluators.visa_evaluator import evaluate_visa_requirements
from src.models.types import AlertSeverity, TravelDocRequirements, VisaRecord

from tests.conftest import make_itinerary, make_profile, make_segment

TRAVEL_DATE = date(2030, 9, 1)
ARRIVAL_DATE = date(2030, 9, 2)


def _make_visa(
    country_code: str = "CN",
    expiry_date: date = date(2032, 1, 1),
    issue_date: date = date(2028, 1, 1),
    visa_type: str = "TOURIST",
    visa_number: str = "V001",
) -> VisaRecord:
    """Build a VisaRecord with sensible far-future defaults."""
    return VisaRecord(
        country_code=country_code,
        visa_type=visa_type,
        issue_date=issue_date,
        expiry_date=expiry_date,
        visa_number=visa_number,
    )


class TestValidVisa:
    """Valid visa well past the warning window or empty itinerary → no alert."""

    def test_valid_visa_well_after_departure_no_alert(self, base_requirements):
        visa = _make_visa(country_code="CN", expiry_date=date(2032, 1, 1))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []
        assert result.validation_errors == []
        assert result.segments_evaluated == [segment]

    def test_valid_visa_one_day_past_warning_window_no_alert(self, base_requirements):
        visa = _make_visa(country_code="CN", expiry_date=TRAVEL_DATE + timedelta(days=31))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []

    def test_empty_itinerary_no_alert(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        itinerary = make_itinerary()

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestVisaNotRequired:
    """Destinations with requires_visa=False are skipped without alerting."""

    def test_country_not_requiring_visa_skipped(self):
        reqs = {
            "CR": TravelDocRequirements(
                country_code="CR",
                requires_visa=False,
                transit_visa_required=False,
                passport_validity_months=6,
                visa_exempt_nationalities=[],
            )
        }
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="CR", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, reqs)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestVisaExemptNationality:
    """Travelers whose nationality is in visa_exempt_nationalities are skipped."""

    def test_exempt_nationality_skipped(self, base_requirements):
        profile = make_profile(nationality="US", visa_records=[])
        segment = make_segment(destination="DE", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []

    def test_non_exempt_nationality_requires_visa(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="DE", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "No visa on file for DE" in result.reasons


class TestLayoverRules:
    """Layovers skip visa checks unless the destination requires a transit visa."""

    def test_layover_without_transit_visa_required_skipped(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(
            destination="DE", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE, is_layover=True
        )
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []

    def test_layover_with_transit_visa_required(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(
            destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE, is_layover=True
        )
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "No visa on file for CN" in result.reasons

    def test_layover_with_valid_transit_visa_no_alert(self, base_requirements):
        visa = _make_visa(country_code="CN", expiry_date=date(2032, 1, 1))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(
            destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE, is_layover=True
        )
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestMissingVisa:
    """No matching visa on file for a country that requires one → CRITICAL."""

    def test_no_visa_for_required_country(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "No visa on file for CN" in result.reasons

    def test_visa_for_other_country_does_not_match(self, base_requirements):
        visa = _make_visa(country_code="DE", expiry_date=date(2032, 1, 1))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "No visa on file for CN" in result.reasons


class TestExpiredVisa:
    """Visa on file but already expired before today → CRITICAL."""

    def test_visa_expired_before_today(self, base_requirements):
        visa = _make_visa(
            country_code="CN",
            issue_date=date(2020, 1, 1),
            expiry_date=date(2022, 1, 1),
            visa_number="V001",
        )
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "Visa for CN has expired" in result.reasons


class TestVisaExpiresBeforeTravel:
    """Visa valid today but expires before departure → CRITICAL."""

    def test_visa_expires_before_departure(self, base_requirements):
        visa = _make_visa(
            country_code="CN",
            issue_date=date(2029, 1, 1),
            expiry_date=date(2030, 7, 1),
            visa_number="V002",
        )
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "Visa for CN expires before date of travel" in result.reasons


class TestVisaExpiresOnTravelDate:
    """Visa expires on the exact departure date → WARNING."""

    def test_visa_expires_on_departure_date(self, base_requirements):
        visa = _make_visa(country_code="CN", expiry_date=TRAVEL_DATE)
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.WARNING
        assert "Visa for CN expires on date of travel" in result.reasons


class TestVisaExpiringSoon:
    """Visa expires within the 30-day warning window after departure → INFO."""

    def test_visa_expires_within_warning_window(self, base_requirements):
        visa = _make_visa(country_code="CN", expiry_date=TRAVEL_DATE + timedelta(days=15))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.INFO
        assert "Visa for CN expires within 30 days of travel" in result.reasons

    def test_visa_expires_exactly_on_warning_threshold(self, base_requirements):
        visa = _make_visa(country_code="CN", expiry_date=TRAVEL_DATE + timedelta(days=30))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.INFO
        assert "Visa for CN expires within 30 days of travel" in result.reasons


class TestMultipleVisaSelection:
    """When multiple visas match a country, the one with the latest expiry wins."""

    def test_latest_expiry_selected_over_expired_visa(self, base_requirements):
        expired = _make_visa(
            country_code="CN",
            issue_date=date(2020, 1, 1),
            expiry_date=date(2022, 1, 1),
            visa_number="V-OLD",
        )
        valid = _make_visa(
            country_code="CN",
            expiry_date=date(2032, 1, 1),
            visa_number="V-NEW",
        )
        profile = make_profile(nationality="IN", visa_records=[expired, valid])
        segment = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []

    def test_latest_expiry_selected_regardless_of_record_order(self, base_requirements):
        valid = _make_visa(
            country_code="CN",
            expiry_date=date(2032, 1, 1),
            visa_number="V-NEW",
        )
        expiring_soon = _make_visa(
            country_code="CN",
            expiry_date=TRAVEL_DATE + timedelta(days=5),
            visa_number="V-SOON",
        )
        profile = make_profile(nationality="IN", visa_records=[valid, expiring_soon])
        segment = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None


class TestSeverityConsolidation:
    """Multi-segment itineraries consolidate to the highest severity across segments."""

    def test_info_upgraded_to_warning(self, base_requirements):
        visas = [
            _make_visa(country_code="DE", expiry_date=TRAVEL_DATE + timedelta(days=10), visa_number="V-DE"),
            _make_visa(country_code="CN", expiry_date=TRAVEL_DATE, visa_number="V-CN"),
        ]
        profile = make_profile(nationality="IN", visa_records=visas)
        seg_de = make_segment(destination="DE", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE, flight_number="DL100")
        seg_cn = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE, flight_number="DL200")
        itinerary = make_itinerary(seg_de, seg_cn)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.WARNING
        assert len(result.reasons) == 2

    def test_warning_upgraded_to_critical(self, base_requirements):
        visas = [_make_visa(country_code="DE", expiry_date=TRAVEL_DATE, visa_number="V-DE")]
        profile = make_profile(nationality="IN", visa_records=visas)
        seg_de = make_segment(destination="DE", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE, flight_number="DL100")
        seg_cn = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE, flight_number="DL200")
        itinerary = make_itinerary(seg_de, seg_cn)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2

    def test_critical_not_downgraded_by_info(self, base_requirements):
        visas = [_make_visa(country_code="DE", expiry_date=TRAVEL_DATE + timedelta(days=10), visa_number="V-DE")]
        profile = make_profile(nationality="IN", visa_records=visas)
        seg_cn = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE, flight_number="DL100")
        seg_de = make_segment(destination="DE", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE, flight_number="DL200")
        itinerary = make_itinerary(seg_cn, seg_de)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2

    def test_warning_not_downgraded_by_info(self, base_requirements):
        visas = [
            _make_visa(country_code="CN", expiry_date=TRAVEL_DATE, visa_number="V-CN"),
            _make_visa(country_code="DE", expiry_date=TRAVEL_DATE + timedelta(days=10), visa_number="V-DE"),
        ]
        profile = make_profile(nationality="IN", visa_records=visas)
        seg_cn = make_segment(destination="CN", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE, flight_number="DL100")
        seg_de = make_segment(destination="DE", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE, flight_number="DL200")
        itinerary = make_itinerary(seg_cn, seg_de)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.WARNING
        assert len(result.reasons) == 2


class TestRequirementsFallback:
    """Destinations absent from the passed requirements dict fall back to country_requirements."""

    def test_known_country_fallback_no_visa_required(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="CL", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []

    def test_unknown_country_fallback_requires_visa(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="ZZ", departure=TRAVEL_DATE, arrival=ARRIVAL_DATE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "No visa on file for ZZ" in result.reasons
