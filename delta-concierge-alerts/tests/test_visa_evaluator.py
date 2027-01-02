"""Unit tests for the visa evaluator."""

from datetime import date

from src.evaluators.visa_evaluator import evaluate_visa_requirements
from src.models.types import AlertSeverity, TravelDocRequirements, VisaRecord

from tests.conftest import make_itinerary, make_profile, make_segment


class TestValidVisa:
    """A valid visa expiring beyond the 30-day warning window triggers no alert."""

    def test_valid_visa_beyond_warning_window(self, base_requirements):
        visa = VisaRecord(
            country_code="CN", visa_type="TOURIST",
            issue_date=date(2029, 1, 1), expiry_date=date(2031, 6, 1),
            visa_number="V100",
        )
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []
        assert result.segments_evaluated == [segment]
        assert result.validation_errors == []

    def test_visa_expiring_31_days_after_departure_no_alert(self, base_requirements):
        visa = VisaRecord(
            country_code="CN", visa_type="TOURIST",
            issue_date=date(2029, 1, 1), expiry_date=date(2030, 10, 2),
            visa_number="V101",
        )
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestVisaNotRequired:
    """Destinations that do not require a visa are skipped without alerting."""

    def test_destination_with_requires_visa_false_skipped(self):
        requirements = {
            "CL": TravelDocRequirements(
                country_code="CL",
                requires_visa=False,
                transit_visa_required=False,
                passport_validity_months=6,
                visa_exempt_nationalities=[],
            ),
        }
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="CL", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestVisaExemptNationality:
    """Travelers whose nationality is visa-exempt for the destination are skipped."""

    def test_exempt_nationality_skips_visa_check(self, base_requirements):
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

    def test_visa_only_for_different_country_alerts(self, base_requirements):
        visa = VisaRecord(
            country_code="JP", visa_type="TOURIST",
            issue_date=date(2029, 1, 1), expiry_date=date(2031, 6, 1),
            visa_number="V102",
        )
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
            issue_date=date(2029, 1, 1), expiry_date=date(2030, 7, 1),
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
        visa = VisaRecord(
            country_code="CN", visa_type="TOURIST",
            issue_date=date(2029, 1, 1), expiry_date=date(2030, 9, 1),
            visa_number="V003",
        )
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.WARNING
        assert "Visa for CN expires on date of travel" in result.reasons


class TestVisaExpiringWithinWarningWindow:
    """Visa expiring within 30 days after departure → INFO."""

    def test_visa_expires_within_30_days_of_departure(self, base_requirements):
        visa = VisaRecord(
            country_code="CN", visa_type="TOURIST",
            issue_date=date(2029, 1, 1), expiry_date=date(2030, 9, 15),
            visa_number="V004",
        )
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.INFO
        assert "Visa for CN expires within 30 days of travel" in result.reasons

    def test_visa_expires_at_exact_30_day_boundary(self, base_requirements):
        visa = VisaRecord(
            country_code="CN", visa_type="TOURIST",
            issue_date=date(2029, 1, 1), expiry_date=date(2030, 10, 1),
            visa_number="V005",
        )
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.INFO
        assert "Visa for CN expires within 30 days of travel" in result.reasons


class TestLayoverWithTransitVisaRequired:
    """Layovers require a visa only when the destination mandates a transit visa."""

    def test_layover_with_transit_visa_required(self, base_requirements):
        """China requires transit visa → layover without visa should alert."""
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1), is_layover=True)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL

    def test_layover_without_transit_visa_required_skipped(self, base_requirements):
        """Germany does not require transit visa → layover without visa is skipped."""
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="DE", departure=date(2030, 9, 1), is_layover=True)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestMultipleVisaSelection:
    """When multiple visa records match a country, the latest expiry date wins."""

    def test_valid_visa_selected_over_expired_visa(self, base_requirements):
        expired_visa = VisaRecord(
            country_code="CN", visa_type="TOURIST",
            issue_date=date(2020, 1, 1), expiry_date=date(2022, 1, 1),
            visa_number="V-OLD",
        )
        valid_visa = VisaRecord(
            country_code="CN", visa_type="BUSINESS",
            issue_date=date(2029, 1, 1), expiry_date=date(2031, 6, 1),
            visa_number="V-NEW",
        )
        profile = make_profile(nationality="IN", visa_records=[expired_visa, valid_visa])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []

    def test_longer_validity_visa_selected_over_soon_expiring_visa(self, base_requirements):
        soon_expiring = VisaRecord(
            country_code="CN", visa_type="TOURIST",
            issue_date=date(2029, 1, 1), expiry_date=date(2030, 9, 10),
            visa_number="V-SOON",
        )
        long_validity = VisaRecord(
            country_code="CN", visa_type="TOURIST",
            issue_date=date(2029, 6, 1), expiry_date=date(2032, 1, 1),
            visa_number="V-LONG",
        )
        profile = make_profile(nationality="IN", visa_records=[soon_expiring, long_validity])
        segment = make_segment(destination="CN", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestSeverityConsolidation:
    """Consolidated severity is the highest across all segments (CRITICAL > WARNING > INFO)."""

    def test_higher_severity_overrides_lower(self, base_requirements):
        # Segment 1 (DE): visa expires within 30 days → INFO
        # Segment 2 (JP): visa expires on travel date → WARNING
        # Segment 3 (CN): no visa on file → CRITICAL
        visa_de = VisaRecord(
            country_code="DE", visa_type="SCHENGEN",
            issue_date=date(2029, 1, 1), expiry_date=date(2030, 9, 15),
            visa_number="V-DE",
        )
        visa_jp = VisaRecord(
            country_code="JP", visa_type="TOURIST",
            issue_date=date(2029, 1, 1), expiry_date=date(2030, 9, 5),
            visa_number="V-JP",
        )
        profile = make_profile(nationality="IN", visa_records=[visa_de, visa_jp])
        seg_de = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL100")
        seg_jp = make_segment(destination="JP", departure=date(2030, 9, 5), flight_number="DL200")
        seg_cn = make_segment(destination="CN", departure=date(2030, 9, 10), flight_number="DL300")
        itinerary = make_itinerary(seg_de, seg_jp, seg_cn)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 3

    def test_lower_severity_does_not_downgrade_higher(self, base_requirements):
        # Segment 1 (CN): no visa on file → CRITICAL
        # Segment 2 (DE): visa expires within 30 days → INFO
        visa_de = VisaRecord(
            country_code="DE", visa_type="SCHENGEN",
            issue_date=date(2029, 1, 1), expiry_date=date(2030, 9, 15),
            visa_number="V-DE",
        )
        profile = make_profile(nationality="IN", visa_records=[visa_de])
        seg_cn = make_segment(destination="CN", departure=date(2030, 9, 1), flight_number="DL100")
        seg_de = make_segment(destination="DE", departure=date(2030, 9, 5), flight_number="DL200")
        itinerary = make_itinerary(seg_cn, seg_de)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2

    def test_warning_overrides_info_without_critical(self, base_requirements):
        # Segment 1 (DE): visa expires within 30 days → INFO
        # Segment 2 (JP): visa expires on travel date → WARNING
        visa_de = VisaRecord(
            country_code="DE", visa_type="SCHENGEN",
            issue_date=date(2029, 1, 1), expiry_date=date(2030, 9, 15),
            visa_number="V-DE",
        )
        visa_jp = VisaRecord(
            country_code="JP", visa_type="TOURIST",
            issue_date=date(2029, 1, 1), expiry_date=date(2030, 9, 5),
            visa_number="V-JP",
        )
        profile = make_profile(nationality="IN", visa_records=[visa_de, visa_jp])
        seg_de = make_segment(destination="DE", departure=date(2030, 9, 1), flight_number="DL100")
        seg_jp = make_segment(destination="JP", departure=date(2030, 9, 5), flight_number="DL200")
        itinerary = make_itinerary(seg_de, seg_jp)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.WARNING
        assert len(result.reasons) == 2


class TestFallbackAndEdgeCases:
    """Fallback to default country requirements and empty itinerary handling."""

    def test_missing_destination_falls_back_to_country_requirements(self):
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="ZZ", departure=date(2030, 9, 1))
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, {})

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "No visa on file for ZZ" in result.reasons

    def test_empty_itinerary_produces_no_alert(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        itinerary = make_itinerary()

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []
        assert result.segments_evaluated == []
