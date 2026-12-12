"""Unit tests for the group itinerary evaluator."""

from datetime import date

import src.data.country_requirements as country_reqs_mod
from src.evaluators.group_evaluator import evaluate_group_itinerary
from src.models.types import (
    AlertSeverity,
    FlightSegment,
    GroupItinerary,
    SkyMilesProfile,
    TravelDocRequirements,
    VisaRecord,
)


def _make_requirements() -> dict[str, TravelDocRequirements]:
    """Build isolated country requirements using synthetic country codes."""
    return {
        "XA": TravelDocRequirements(
            country_code="XA",
            requires_visa=True,
            transit_visa_required=False,
            passport_validity_months=3,
            visa_exempt_nationalities=["US", "GB"],
        ),
        "XB": TravelDocRequirements(
            country_code="XB",
            requires_visa=True,
            transit_visa_required=True,
            passport_validity_months=6,
            visa_exempt_nationalities=[],
        ),
    }


def _make_traveler(
    skymiles_number: str = "1000001",
    first_name: str = "Alice",
    last_name: str = "Smith",
    nationality: str = "US",
    passport_number: str | None = "P100001",
    passport_expiry: date | None = date(2035, 1, 1),
    visa_records: list[VisaRecord] | None = None,
) -> SkyMilesProfile:
    """Build a valid SkyMilesProfile with far-future defaults."""
    return SkyMilesProfile(
        skymiles_number=skymiles_number,
        first_name=first_name,
        last_name=last_name,
        nationality=nationality,
        passport_number=passport_number,
        passport_expiry=passport_expiry,
        visa_records=visa_records or [],
        endpoint_arn=f"arn:aws:sns:us-east-1:000:endpoint/{skymiles_number}",
    )


def _make_segment(
    destination: str = "XA",
    departure: date = date(2030, 6, 1),
    arrival: date = date(2030, 6, 2),
    is_layover: bool = False,
    flight_number: str = "DL100",
    origin: str = "ATL",
) -> FlightSegment:
    """Build a FlightSegment with far-future defaults."""
    return FlightSegment(
        flight_number=flight_number,
        origin=origin,
        destination=destination,
        departure_date=departure,
        arrival_date=arrival,
        is_layover=is_layover,
    )


def _make_group(
    travelers: list[SkyMilesProfile] | None = None,
    segments: list[FlightSegment] | None = None,
    confirmation_number: str = "DL-GRP-001",
    primary_traveler: str = "1000001",
) -> GroupItinerary:
    """Build a GroupItinerary with sensible defaults."""
    return GroupItinerary(
        confirmation_number=confirmation_number,
        segments=[_make_segment()] if segments is None else segments,
        travelers=[_make_traveler()] if travelers is None else travelers,
        primary_traveler=primary_traveler,
    )


class TestCleanGroupItinerary:
    """Compliant group itineraries produce no alerts and None group severity."""

    def test_all_travelers_compliant_returns_none_group_severity(self):
        reqs = _make_requirements()
        traveler_a = _make_traveler(skymiles_number="1001", first_name="Alice", last_name="Adams")
        traveler_b = _make_traveler(
            skymiles_number="1002",
            first_name="Bob",
            last_name="Brown",
            nationality="IN",
            visa_records=[
                VisaRecord(
                    country_code="XA",
                    visa_type="TOURIST",
                    issue_date=date(2030, 1, 1),
                    expiry_date=date(2032, 1, 1),
                    visa_number="V-XA-01",
                )
            ],
        )
        group = _make_group(
            travelers=[traveler_a, traveler_b],
            confirmation_number="DL-CLEAN-99",
        )

        result = evaluate_group_itinerary(group, requirements=reqs)

        assert result.confirmation_number == "DL-CLEAN-99"
        assert result.group_severity is None
        assert len(result.traveler_summaries) == 2
        assert result.traveler_summaries[0].skymiles_number == "1001"
        assert result.traveler_summaries[0].first_name == "Alice"
        assert result.traveler_summaries[0].last_name == "Adams"
        assert result.traveler_summaries[0].passport_result.is_alert_required is False
        assert result.traveler_summaries[0].visa_result.is_alert_required is False
        assert result.traveler_summaries[1].skymiles_number == "1002"
        assert result.traveler_summaries[1].passport_result.is_alert_required is False
        assert result.traveler_summaries[1].visa_result.is_alert_required is False

    def test_empty_travelers_list_returns_empty_summaries(self):
        reqs = _make_requirements()
        group = _make_group(travelers=[])

        result = evaluate_group_itinerary(group, requirements=reqs)

        assert result.traveler_summaries == []
        assert result.group_severity is None

    def test_empty_segments_returns_no_alerts_for_valid_travelers(self):
        reqs = _make_requirements()
        group = _make_group(segments=[])

        result = evaluate_group_itinerary(group, requirements=reqs)

        assert len(result.traveler_summaries) == 1
        assert result.group_severity is None
        assert result.traveler_summaries[0].passport_result.is_alert_required is False
        assert result.traveler_summaries[0].visa_result.is_alert_required is False


class TestSeverityAggregation:
    """Group severity equals the highest severity across all travelers and checks."""

    def test_single_traveler_passport_info_sets_group_severity_info(self):
        reqs = _make_requirements()
        # XA requires 3 months; 4 months remaining triggers INFO (within 6-month advisory)
        traveler = _make_traveler(passport_expiry=date(2030, 10, 15))
        group = _make_group(travelers=[traveler])

        result = evaluate_group_itinerary(group, requirements=reqs)

        assert result.group_severity == AlertSeverity.INFO
        assert result.traveler_summaries[0].passport_result.severity == AlertSeverity.INFO
        assert result.traveler_summaries[0].visa_result.severity is None

    def test_visa_warning_overrides_passport_info_for_same_traveler(self):
        reqs = _make_requirements()
        traveler = _make_traveler(
            nationality="IN",
            passport_expiry=date(2030, 10, 15),
            visa_records=[
                VisaRecord(
                    country_code="XA",
                    visa_type="TOURIST",
                    issue_date=date(2030, 1, 1),
                    expiry_date=date(2030, 6, 1),
                    visa_number="V-WARN",
                )
            ],
        )
        group = _make_group(travelers=[traveler])

        result = evaluate_group_itinerary(group, requirements=reqs)

        assert result.traveler_summaries[0].passport_result.severity == AlertSeverity.INFO
        assert result.traveler_summaries[0].visa_result.severity == AlertSeverity.WARNING
        assert result.group_severity == AlertSeverity.WARNING

    def test_critical_overrides_lower_severities_across_travelers(self):
        reqs = _make_requirements()
        info_traveler = _make_traveler(
            skymiles_number="2001",
            passport_expiry=date(2030, 10, 15),
        )
        warning_traveler = _make_traveler(
            skymiles_number="2002",
            nationality="IN",
            visa_records=[
                VisaRecord(
                    country_code="XA",
                    visa_type="TOURIST",
                    issue_date=date(2030, 1, 1),
                    expiry_date=date(2030, 6, 1),
                    visa_number="V-WARN-2",
                )
            ],
        )
        critical_traveler = _make_traveler(
            skymiles_number="2003",
            passport_number=None,
        )
        group = _make_group(travelers=[info_traveler, warning_traveler, critical_traveler])

        result = evaluate_group_itinerary(group, requirements=reqs)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].passport_result.severity == AlertSeverity.INFO
        assert result.traveler_summaries[1].visa_result.severity == AlertSeverity.WARNING
        assert result.traveler_summaries[2].passport_result.severity == AlertSeverity.CRITICAL

    def test_lower_severity_after_critical_does_not_downgrade_group_severity(self):
        reqs = _make_requirements()
        critical_traveler = _make_traveler(
            skymiles_number="3001",
            passport_expiry=date(2020, 1, 1),
        )
        warning_traveler = _make_traveler(
            skymiles_number="3002",
            nationality="IN",
            visa_records=[
                VisaRecord(
                    country_code="XA",
                    visa_type="TOURIST",
                    issue_date=date(2030, 1, 1),
                    expiry_date=date(2030, 6, 1),
                    visa_number="V-WARN-3",
                )
            ],
        )
        clean_traveler = _make_traveler(skymiles_number="3003")
        group = _make_group(travelers=[critical_traveler, warning_traveler, clean_traveler])

        result = evaluate_group_itinerary(group, requirements=reqs)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].passport_result.severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[1].visa_result.severity == AlertSeverity.WARNING
        assert result.traveler_summaries[2].passport_result.severity is None
        assert result.traveler_summaries[2].visa_result.severity is None

    def test_equal_severity_across_travelers_preserves_severity(self):
        reqs = _make_requirements()
        traveler_1 = _make_traveler(skymiles_number="4001", nationality="IN", visa_records=[])
        traveler_2 = _make_traveler(skymiles_number="4002", nationality="IN", visa_records=[])
        group = _make_group(travelers=[traveler_1, traveler_2])

        result = evaluate_group_itinerary(group, requirements=reqs)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].visa_result.severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[1].visa_result.severity == AlertSeverity.CRITICAL

    def test_visa_critical_sets_group_severity_when_passport_is_clean(self):
        reqs = _make_requirements()
        traveler = _make_traveler(nationality="IN", visa_records=[])
        group = _make_group(travelers=[traveler])

        result = evaluate_group_itinerary(group, requirements=reqs)

        assert result.traveler_summaries[0].passport_result.severity is None
        assert result.traveler_summaries[0].visa_result.severity == AlertSeverity.CRITICAL
        assert result.group_severity == AlertSeverity.CRITICAL


class TestDefaultRequirementsLookup:
    """When requirements is None, destinations are resolved via get_requirements."""

    def test_requirements_none_loads_from_country_requirements(self):
        original = country_reqs_mod.COUNTRY_REQUIREMENTS
        country_reqs_mod.COUNTRY_REQUIREMENTS = _make_requirements()
        try:
            traveler = _make_traveler(nationality="IN", visa_records=[])
            group = _make_group(travelers=[traveler], segments=[_make_segment(destination="XA")])

            result = evaluate_group_itinerary(group, requirements=None)
        finally:
            country_reqs_mod.COUNTRY_REQUIREMENTS = original

        assert result.group_severity == AlertSeverity.CRITICAL
        assert "No visa on file for XA" in result.traveler_summaries[0].visa_result.reasons

    def test_requirements_none_deduplicates_repeated_destinations(self):
        original = country_reqs_mod.COUNTRY_REQUIREMENTS
        country_reqs_mod.COUNTRY_REQUIREMENTS = _make_requirements()
        try:
            seg_1 = _make_segment(destination="XA", departure=date(2030, 6, 1), flight_number="DL100")
            seg_2 = _make_segment(destination="XA", departure=date(2030, 6, 10), flight_number="DL101")
            traveler = _make_traveler(nationality="US")
            group = _make_group(travelers=[traveler], segments=[seg_1, seg_2])

            result = evaluate_group_itinerary(group, requirements=None)
        finally:
            country_reqs_mod.COUNTRY_REQUIREMENTS = original

        assert result.group_severity is None
        assert len(result.traveler_summaries[0].passport_result.segments_evaluated) == 2

    def test_requirements_none_with_empty_segments(self):
        original = country_reqs_mod.COUNTRY_REQUIREMENTS
        country_reqs_mod.COUNTRY_REQUIREMENTS = _make_requirements()
        try:
            group = _make_group(segments=[])

            result = evaluate_group_itinerary(group, requirements=None)
        finally:
            country_reqs_mod.COUNTRY_REQUIREMENTS = original

        assert result.group_severity is None
        assert len(result.traveler_summaries) == 1


class TestLayoverAndCountryRequirements:
    """Group evaluation respects layover transit rules and country validity limits."""

    def test_layover_without_transit_visa_required_produces_no_visa_alert(self):
        reqs = _make_requirements()
        traveler = _make_traveler(nationality="IN", visa_records=[])
        layover = _make_segment(destination="XA", is_layover=True)
        group = _make_group(travelers=[traveler], segments=[layover])

        result = evaluate_group_itinerary(group, requirements=reqs)

        assert result.group_severity is None
        assert result.traveler_summaries[0].visa_result.is_alert_required is False

    def test_layover_with_transit_visa_required_alerts_unvisaed_traveler(self):
        reqs = _make_requirements()
        unvisaed = _make_traveler(skymiles_number="5001", nationality="IN", visa_records=[])
        visaed = _make_traveler(
            skymiles_number="5002",
            nationality="IN",
            visa_records=[
                VisaRecord(
                    country_code="XB",
                    visa_type="TRANSIT",
                    issue_date=date(2030, 1, 1),
                    expiry_date=date(2032, 1, 1),
                    visa_number="V-XB-01",
                )
            ],
        )
        layover = _make_segment(destination="XB", is_layover=True)
        group = _make_group(travelers=[unvisaed, visaed], segments=[layover])

        result = evaluate_group_itinerary(group, requirements=reqs)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].visa_result.severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[1].visa_result.is_alert_required is False

    def test_passport_below_country_validity_limit_triggers_critical(self):
        reqs = _make_requirements()
        # XB requires 6-month passport validity; 4 months remaining is CRITICAL
        short_passport = _make_traveler(
            skymiles_number="6001",
            passport_expiry=date(2030, 10, 1),
            visa_records=[
                VisaRecord(
                    country_code="XB",
                    visa_type="TOURIST",
                    issue_date=date(2030, 1, 1),
                    expiry_date=date(2032, 1, 1),
                    visa_number="V-XB-02",
                )
            ],
        )
        valid_passport = _make_traveler(
            skymiles_number="6002",
            passport_expiry=date(2035, 1, 1),
            visa_records=[
                VisaRecord(
                    country_code="XB",
                    visa_type="TOURIST",
                    issue_date=date(2030, 1, 1),
                    expiry_date=date(2032, 1, 1),
                    visa_number="V-XB-03",
                )
            ],
        )
        group = _make_group(
            travelers=[short_passport, valid_passport],
            segments=[_make_segment(destination="XB")],
        )

        result = evaluate_group_itinerary(group, requirements=reqs)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].passport_result.severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[1].passport_result.is_alert_required is False

    def test_visa_expiring_within_warning_window_triggers_info(self):
        reqs = _make_requirements()
        traveler = _make_traveler(
            nationality="IN",
            visa_records=[
                VisaRecord(
                    country_code="XA",
                    visa_type="TOURIST",
                    issue_date=date(2030, 1, 1),
                    expiry_date=date(2030, 6, 15),
                    visa_number="V-XA-SOON",
                )
            ],
        )
        group = _make_group(travelers=[traveler])

        result = evaluate_group_itinerary(group, requirements=reqs)

        assert result.group_severity == AlertSeverity.INFO
        assert result.traveler_summaries[0].visa_result.severity == AlertSeverity.INFO


class TestItineraryChanges:
    """Re-evaluating a group after itinerary changes reflects the new risk level."""

    def test_adding_stricter_destination_segment_escalates_group_severity(self):
        reqs = _make_requirements()
        traveler = _make_traveler(nationality="US", passport_expiry=date(2035, 1, 1))
        initial_group = _make_group(
            travelers=[traveler],
            segments=[_make_segment(destination="XA", flight_number="DL100")],
        )
        updated_group = _make_group(
            travelers=[traveler],
            segments=[
                _make_segment(destination="XA", flight_number="DL100"),
                _make_segment(destination="XB", departure=date(2030, 6, 5), flight_number="DL200"),
            ],
        )

        initial_result = evaluate_group_itinerary(initial_group, requirements=reqs)
        updated_result = evaluate_group_itinerary(updated_group, requirements=reqs)

        assert initial_result.group_severity is None
        assert updated_result.group_severity == AlertSeverity.CRITICAL
        assert "No visa on file for XB" in updated_result.traveler_summaries[0].visa_result.reasons

    def test_shifting_departure_to_visa_expiry_escalates_to_warning(self):
        reqs = _make_requirements()
        traveler = _make_traveler(
            nationality="IN",
            visa_records=[
                VisaRecord(
                    country_code="XA",
                    visa_type="TOURIST",
                    issue_date=date(2030, 1, 1),
                    expiry_date=date(2030, 8, 1),
                    visa_number="V-XA-CHG",
                )
            ],
        )
        initial_group = _make_group(
            travelers=[traveler],
            segments=[_make_segment(destination="XA", departure=date(2030, 6, 1))],
        )
        rescheduled_group = _make_group(
            travelers=[traveler],
            segments=[_make_segment(destination="XA", departure=date(2030, 8, 1))],
        )

        initial_result = evaluate_group_itinerary(initial_group, requirements=reqs)
        rescheduled_result = evaluate_group_itinerary(rescheduled_group, requirements=reqs)

        assert initial_result.group_severity is None
        assert rescheduled_result.group_severity == AlertSeverity.WARNING
