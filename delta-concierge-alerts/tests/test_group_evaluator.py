"""Unit tests for the group itinerary evaluator."""

from datetime import date

from src.evaluators.group_evaluator import evaluate_group_itinerary
from src.models.types import (
    AlertSeverity,
    FlightSegment,
    GroupItinerary,
    SkyMilesProfile,
    VisaRecord,
)

from tests.conftest import make_segment


_DEPARTURE = date(2030, 6, 1)
_ARRIVAL = date(2030, 6, 2)
_VALID_EXPIRY = date(2035, 1, 1)


def _make_traveler(
    skymiles_number: str = "1000001",
    first_name: str = "Alice",
    last_name: str = "Smith",
    nationality: str = "US",
    passport_number: str | None = "P100001",
    passport_expiry: date | None = _VALID_EXPIRY,
    visa_records: list[VisaRecord] | None = None,
) -> SkyMilesProfile:
    """Build a SkyMilesProfile with sensible defaults for group tests."""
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


def _make_group(
    travelers: list[SkyMilesProfile] | None = None,
    segments: list[FlightSegment] | None = None,
    confirmation_number: str = "DL-GRP-001",
    primary_traveler: str = "1000001",
) -> GroupItinerary:
    """Build a GroupItinerary with sensible defaults."""
    return GroupItinerary(
        confirmation_number=confirmation_number,
        segments=(
            segments
            if segments is not None
            else [make_segment(destination="DE", departure=_DEPARTURE, arrival=_ARRIVAL)]
        ),
        travelers=travelers if travelers is not None else [_make_traveler()],
        primary_traveler=primary_traveler,
    )


class TestAllTravelersClean:
    """When every traveler meets passport and visa rules, group_severity is None."""

    def test_single_clean_traveler(self, base_requirements):
        traveler = _make_traveler(skymiles_number="1000001", first_name="Alice", last_name="Smith")
        group = _make_group(travelers=[traveler], confirmation_number="DL-CLEAN-1")

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.confirmation_number == "DL-CLEAN-1"
        assert result.group_severity is None
        assert len(result.traveler_summaries) == 1
        summary = result.traveler_summaries[0]
        assert summary.skymiles_number == "1000001"
        assert summary.first_name == "Alice"
        assert summary.last_name == "Smith"
        assert summary.passport_result.is_alert_required is False
        assert summary.visa_result.is_alert_required is False

    def test_multiple_clean_travelers_preserve_order_and_identity(self, base_requirements):
        visa_de = VisaRecord(
            country_code="DE",
            visa_type="TOURIST",
            issue_date=date(2029, 1, 1),
            expiry_date=_VALID_EXPIRY,
            visa_number="V-DE-1",
        )
        t1 = _make_traveler(skymiles_number="1000001", first_name="Alice", last_name="Smith", nationality="US")
        t2 = _make_traveler(
            skymiles_number="1000002",
            first_name="Bob",
            last_name="Patel",
            nationality="IN",
            visa_records=[visa_de],
        )
        group = _make_group(travelers=[t1, t2])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity is None
        assert [s.skymiles_number for s in result.traveler_summaries] == ["1000001", "1000002"]
        assert [(s.first_name, s.last_name) for s in result.traveler_summaries] == [
            ("Alice", "Smith"),
            ("Bob", "Patel"),
        ]
        assert all(not s.passport_result.is_alert_required for s in result.traveler_summaries)
        assert all(not s.visa_result.is_alert_required for s in result.traveler_summaries)


class TestDefaultRequirementsLookup:
    """When requirements is None, destination rules are resolved from default data."""

    def test_uses_default_country_requirements_when_none(self):
        traveler = _make_traveler(nationality="IN", visa_records=[])
        group = _make_group(
            travelers=[traveler],
            segments=[make_segment(destination="CN", departure=_DEPARTURE, arrival=_ARRIVAL)],
        )

        result = evaluate_group_itinerary(group)

        assert result.group_severity == AlertSeverity.CRITICAL
        summary = result.traveler_summaries[0]
        assert summary.visa_result.is_alert_required is True
        assert "No visa on file for CN" in summary.visa_result.reasons

    def test_deduplicates_repeated_destination_segments(self):
        traveler = _make_traveler(nationality="US")
        seg1 = make_segment(destination="DE", departure=_DEPARTURE, arrival=_ARRIVAL, flight_number="DL100")
        seg2 = make_segment(
            destination="DE",
            departure=date(2030, 6, 10),
            arrival=date(2030, 6, 11),
            flight_number="DL101",
        )
        group = _make_group(travelers=[traveler], segments=[seg1, seg2])

        result = evaluate_group_itinerary(group, requirements=None)

        assert result.group_severity is None
        assert len(result.traveler_summaries[0].passport_result.segments_evaluated) == 2

    def test_unknown_country_falls_back_to_default_requirements(self):
        traveler = _make_traveler(nationality="US", visa_records=[])
        group = _make_group(
            travelers=[traveler],
            segments=[make_segment(destination="ZZ", departure=_DEPARTURE, arrival=_ARRIVAL)],
        )

        result = evaluate_group_itinerary(group, requirements=None)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert "No visa on file for ZZ" in result.traveler_summaries[0].visa_result.reasons

    def test_empty_segments_with_none_requirements_is_clean(self):
        group = _make_group(travelers=[_make_traveler()], segments=[])

        result = evaluate_group_itinerary(group, requirements=None)

        assert result.group_severity is None
        assert len(result.traveler_summaries) == 1
        assert result.traveler_summaries[0].passport_result.is_alert_required is False
        assert result.traveler_summaries[0].visa_result.is_alert_required is False


class TestGroupSeverityAggregation:
    """group_severity reflects the highest severity across all travelers and checks."""

    def test_info_severity_when_passport_within_6_months_of_schengen_trip(self, base_requirements):
        # DE requires 3 months; 4.5 months remaining triggers INFO
        traveler = _make_traveler(passport_expiry=date(2030, 10, 15))
        group = _make_group(travelers=[traveler])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity == AlertSeverity.INFO
        assert result.traveler_summaries[0].passport_result.severity == AlertSeverity.INFO
        assert result.traveler_summaries[0].visa_result.severity is None

    def test_warning_overrides_info_across_travelers(self, base_requirements):
        # Traveler 1: passport INFO (4.5 months left for DE)
        t_info = _make_traveler(skymiles_number="1000001", passport_expiry=date(2030, 10, 15))
        # Traveler 2: visa expires on departure date → WARNING
        visa_on_departure = VisaRecord(
            country_code="DE",
            visa_type="TOURIST",
            issue_date=date(2029, 1, 1),
            expiry_date=_DEPARTURE,
            visa_number="V-WARN",
        )
        t_warn = _make_traveler(
            skymiles_number="1000002",
            nationality="IN",
            visa_records=[visa_on_departure],
        )
        group = _make_group(travelers=[t_info, t_warn])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity == AlertSeverity.WARNING
        assert result.traveler_summaries[0].passport_result.severity == AlertSeverity.INFO
        assert result.traveler_summaries[1].visa_result.severity == AlertSeverity.WARNING

    def test_critical_overrides_warning_across_travelers(self, base_requirements):
        visa_on_departure = VisaRecord(
            country_code="DE",
            visa_type="TOURIST",
            issue_date=date(2029, 1, 1),
            expiry_date=_DEPARTURE,
            visa_number="V-WARN",
        )
        t_warn = _make_traveler(
            skymiles_number="1000001",
            nationality="IN",
            visa_records=[visa_on_departure],
        )
        t_crit = _make_traveler(
            skymiles_number="1000002",
            passport_expiry=date(2020, 1, 1),
        )
        group = _make_group(travelers=[t_warn, t_crit])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].visa_result.severity == AlertSeverity.WARNING
        assert result.traveler_summaries[1].passport_result.severity == AlertSeverity.CRITICAL

    def test_lower_severity_after_critical_does_not_downgrade_group_severity(self, base_requirements):
        # Traveler 1: CRITICAL (missing visa for DE)
        t_crit = _make_traveler(skymiles_number="1000001", nationality="IN", visa_records=[])
        # Traveler 2: INFO (passport expiring within 6 months)
        t_info = _make_traveler(skymiles_number="1000002", passport_expiry=date(2030, 10, 15))
        # Traveler 3: clean
        t_clean = _make_traveler(skymiles_number="1000003")
        group = _make_group(travelers=[t_crit, t_info, t_clean])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].visa_result.severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[1].passport_result.severity == AlertSeverity.INFO
        assert result.traveler_summaries[2].passport_result.severity is None
        assert result.traveler_summaries[2].visa_result.severity is None

    def test_same_severity_on_passport_and_visa_for_single_traveler(self, base_requirements):
        # Both passport (below 3-month DE min) and visa (missing) are CRITICAL
        traveler = _make_traveler(
            nationality="IN",
            passport_expiry=date(2030, 7, 15),
            visa_records=[],
        )
        group = _make_group(travelers=[traveler])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity == AlertSeverity.CRITICAL
        summary = result.traveler_summaries[0]
        assert summary.passport_result.severity == AlertSeverity.CRITICAL
        assert summary.visa_result.severity == AlertSeverity.CRITICAL


class TestLayoversAndItineraryChanges:
    """Layover transit visa rules and itinerary changes are reflected per traveler."""

    def test_layover_without_transit_visa_requirement_is_clean(self, base_requirements):
        # DE does not require a transit visa for layovers
        traveler = _make_traveler(nationality="IN", visa_records=[])
        layover_de = make_segment(
            destination="DE",
            departure=_DEPARTURE,
            arrival=_ARRIVAL,
            is_layover=True,
        )
        group = _make_group(travelers=[traveler], segments=[layover_de])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity is None
        assert result.traveler_summaries[0].visa_result.is_alert_required is False

    def test_layover_requiring_transit_visa_alerts_only_unvisaed_traveler(self, base_requirements):
        # CN requires a transit visa even on a layover
        visa_cn = VisaRecord(
            country_code="CN",
            visa_type="TRANSIT",
            issue_date=date(2029, 1, 1),
            expiry_date=_VALID_EXPIRY,
            visa_number="V-CN-1",
        )
        t_with_visa = _make_traveler(skymiles_number="1000001", nationality="US", visa_records=[visa_cn])
        t_no_visa = _make_traveler(skymiles_number="1000002", nationality="US", visa_records=[])
        layover_cn = make_segment(
            destination="CN",
            departure=_DEPARTURE,
            arrival=_ARRIVAL,
            is_layover=True,
        )
        group = _make_group(travelers=[t_with_visa, t_no_visa], segments=[layover_cn])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].visa_result.is_alert_required is False
        assert result.traveler_summaries[1].visa_result.is_alert_required is True
        assert result.traveler_summaries[1].visa_result.severity == AlertSeverity.CRITICAL

    def test_itinerary_change_to_stricter_destination_elevates_group_severity(self, base_requirements):
        # Passport valid for 4.5 months: meets DE (3-month) with INFO, fails CN (6-month) with CRITICAL
        traveler = _make_traveler(nationality="US", passport_expiry=date(2030, 10, 15))
        initial_group = _make_group(
            travelers=[traveler],
            segments=[make_segment(destination="DE", departure=_DEPARTURE, arrival=_ARRIVAL)],
        )
        updated_group = _make_group(
            travelers=[traveler],
            segments=[
                make_segment(destination="DE", departure=_DEPARTURE, arrival=_ARRIVAL, flight_number="DL100"),
                make_segment(destination="CN", departure=date(2030, 6, 5), arrival=date(2030, 6, 6), flight_number="DL200"),
            ],
        )

        initial_result = evaluate_group_itinerary(initial_group, base_requirements)
        updated_result = evaluate_group_itinerary(updated_group, base_requirements)

        assert initial_result.group_severity == AlertSeverity.INFO
        assert updated_result.group_severity == AlertSeverity.CRITICAL
        assert any("CN's 6-month" in r for r in updated_result.traveler_summaries[0].passport_result.reasons)


class TestEmptyGroup:
    """An itinerary with no travelers returns empty summaries and None severity."""

    def test_empty_travelers_list(self, base_requirements):
        group = _make_group(travelers=[], confirmation_number="DL-EMPTY")

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.confirmation_number == "DL-EMPTY"
        assert result.traveler_summaries == []
        assert result.group_severity is None
