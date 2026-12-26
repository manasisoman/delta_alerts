"""Tests for the group itinerary evaluator."""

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


def _make_traveler(
    skymiles_number: str = "1000001",
    first_name: str = "Alice",
    last_name: str = "Smith",
    nationality: str = "US",
    passport_number: str | None = "P123456",
    passport_expiry: date | None = date(2035, 1, 1),
    visa_records: list[VisaRecord] | None = None,
) -> SkyMilesProfile:
    """Build a SkyMilesProfile with sensible far-future defaults for group tests."""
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
    confirmation_number: str = "DL-GRP1",
    primary_traveler: str | None = None,
) -> GroupItinerary:
    """Build a GroupItinerary with sensible defaults."""
    resolved_travelers = [_make_traveler()] if travelers is None else travelers
    resolved_segments = (
        [
            make_segment(
                destination="DE",
                departure=date(2030, 6, 1),
                arrival=date(2030, 6, 2),
            )
        ]
        if segments is None
        else segments
    )
    resolved_primary = (
        primary_traveler
        if primary_traveler is not None
        else (resolved_travelers[0].skymiles_number if resolved_travelers else "0000000")
    )
    return GroupItinerary(
        confirmation_number=confirmation_number,
        segments=resolved_segments,
        travelers=resolved_travelers,
        primary_traveler=resolved_primary,
    )


class TestCleanGroupEvaluation:
    """All travelers have valid passports and visas, producing no alerts and None group severity."""

    def test_single_clean_traveler_returns_no_alerts(self, base_requirements):
        traveler = _make_traveler(skymiles_number="1000001", first_name="Alice", last_name="Smith")
        group = _make_group(travelers=[traveler], confirmation_number="DL-CLEAN1")

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.confirmation_number == "DL-CLEAN1"
        assert result.group_severity is None
        assert len(result.traveler_summaries) == 1
        summary = result.traveler_summaries[0]
        assert summary.skymiles_number == "1000001"
        assert summary.first_name == "Alice"
        assert summary.last_name == "Smith"
        assert summary.passport_result.is_alert_required is False
        assert summary.visa_result.is_alert_required is False

    def test_multiple_clean_travelers_returns_summary_for_each(self, base_requirements):
        alice = _make_traveler(skymiles_number="1000001", first_name="Alice", last_name="Smith", nationality="US")
        bob = _make_traveler(skymiles_number="1000002", first_name="Bob", last_name="Jones", nationality="GB")
        group = _make_group(travelers=[alice, bob])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity is None
        assert [s.skymiles_number for s in result.traveler_summaries] == ["1000001", "1000002"]
        assert all(not s.passport_result.is_alert_required for s in result.traveler_summaries)
        assert all(not s.visa_result.is_alert_required for s in result.traveler_summaries)


class TestEmptyInputs:
    """Empty traveler lists or empty segment lists are handled cleanly without errors."""

    def test_empty_travelers_returns_empty_summaries_and_none_severity(self, base_requirements):
        group = _make_group(travelers=[], confirmation_number="DL-EMPTY")

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.confirmation_number == "DL-EMPTY"
        assert result.traveler_summaries == []
        assert result.group_severity is None

    def test_empty_segments_with_default_requirements_returns_clean_results(self):
        group = _make_group(segments=[])

        result = evaluate_group_itinerary(group)

        assert result.group_severity is None
        assert len(result.traveler_summaries) == 1
        assert result.traveler_summaries[0].passport_result.is_alert_required is False
        assert result.traveler_summaries[0].visa_result.is_alert_required is False


class TestGroupSeverityAggregation:
    """Group severity equals the highest severity found across all travelers and both evaluators."""

    def test_info_severity_when_passport_within_six_months(self, base_requirements):
        traveler = _make_traveler(nationality="US", passport_expiry=date(2030, 10, 15))
        group = _make_group(travelers=[traveler])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity == AlertSeverity.INFO
        assert result.traveler_summaries[0].passport_result.severity == AlertSeverity.INFO
        assert result.traveler_summaries[0].visa_result.severity is None

    def test_warning_overrides_info_across_travelers(self, base_requirements):
        info_traveler = _make_traveler(
            skymiles_number="1000001",
            nationality="US",
            passport_expiry=date(2030, 10, 15),
        )
        warning_visa = VisaRecord(
            country_code="DE",
            visa_type="TOURIST",
            issue_date=date(2029, 1, 1),
            expiry_date=date(2030, 6, 1),
            visa_number="V-WARN",
        )
        warning_traveler = _make_traveler(
            skymiles_number="1000002",
            first_name="Bob",
            nationality="IN",
            visa_records=[warning_visa],
        )
        group = _make_group(travelers=[info_traveler, warning_traveler])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity == AlertSeverity.WARNING
        assert result.traveler_summaries[0].passport_result.severity == AlertSeverity.INFO
        assert result.traveler_summaries[1].visa_result.severity == AlertSeverity.WARNING

    def test_critical_overrides_warning_and_info_across_travelers(self, base_requirements):
        info_traveler = _make_traveler(
            skymiles_number="1000001",
            nationality="US",
            passport_expiry=date(2030, 10, 15),
        )
        warning_visa = VisaRecord(
            country_code="DE",
            visa_type="TOURIST",
            issue_date=date(2029, 1, 1),
            expiry_date=date(2030, 6, 1),
            visa_number="V-WARN",
        )
        warning_traveler = _make_traveler(
            skymiles_number="1000002",
            first_name="Bob",
            nationality="IN",
            visa_records=[warning_visa],
        )
        critical_traveler = _make_traveler(
            skymiles_number="1000003",
            first_name="Carol",
            nationality="IN",
            visa_records=[],
        )
        group = _make_group(travelers=[info_traveler, warning_traveler, critical_traveler])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].passport_result.severity == AlertSeverity.INFO
        assert result.traveler_summaries[1].visa_result.severity == AlertSeverity.WARNING
        assert result.traveler_summaries[2].visa_result.severity == AlertSeverity.CRITICAL

    def test_lower_severity_after_critical_does_not_downgrade_group_severity(self, base_requirements):
        critical_traveler = _make_traveler(
            skymiles_number="1000001",
            nationality="US",
            passport_expiry=date(2020, 1, 1),
        )
        info_traveler = _make_traveler(
            skymiles_number="1000002",
            first_name="Bob",
            nationality="US",
            passport_expiry=date(2030, 10, 15),
        )
        clean_traveler = _make_traveler(
            skymiles_number="1000003",
            first_name="Carol",
            nationality="US",
        )
        group = _make_group(travelers=[critical_traveler, info_traveler, clean_traveler])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].passport_result.severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[1].passport_result.severity == AlertSeverity.INFO
        assert result.traveler_summaries[2].passport_result.severity is None

    def test_equal_severity_across_travelers_preserves_severity(self, base_requirements):
        first = _make_traveler(skymiles_number="1000001", passport_number=None)
        second = _make_traveler(skymiles_number="1000002", first_name="Bob", nationality="IN", visa_records=[])
        group = _make_group(travelers=[first, second])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].passport_result.severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[1].visa_result.severity == AlertSeverity.CRITICAL

    def test_passport_clean_and_visa_critical_for_same_traveler(self, base_requirements):
        traveler = _make_traveler(nationality="IN", visa_records=[])
        segment = make_segment(destination="CN", departure=date(2030, 6, 1), arrival=date(2030, 6, 2))
        group = _make_group(travelers=[traveler], segments=[segment])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].passport_result.severity is None
        assert result.traveler_summaries[0].visa_result.severity == AlertSeverity.CRITICAL

    def test_passport_critical_and_visa_clean_for_same_traveler(self, base_requirements):
        traveler = _make_traveler(nationality="US", passport_expiry=date(2020, 1, 1))
        group = _make_group(travelers=[traveler])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].passport_result.severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].visa_result.severity is None


class TestDefaultRequirementsLookup:
    """When requirements is omitted or None, defaults are looked up from country_requirements."""

    def test_none_requirements_looks_up_country_defaults(self):
        traveler = _make_traveler(nationality="IN", visa_records=[])
        segment = make_segment(destination="CN", departure=date(2030, 6, 1), arrival=date(2030, 6, 2))
        group = _make_group(travelers=[traveler], segments=[segment])

        result = evaluate_group_itinerary(group)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert "No visa on file for CN" in result.traveler_summaries[0].visa_result.reasons

    def test_duplicate_destinations_deduplicated_during_default_lookup(self):
        traveler = _make_traveler(nationality="US", passport_expiry=date(2030, 8, 1))
        seg_outbound = make_segment(
            destination="DE",
            departure=date(2030, 6, 1),
            arrival=date(2030, 6, 2),
            flight_number="DL100",
        )
        seg_connecting = make_segment(
            origin="FRA",
            destination="DE",
            departure=date(2030, 6, 5),
            arrival=date(2030, 6, 5),
            flight_number="DL200",
        )
        group = _make_group(travelers=[traveler], segments=[seg_outbound, seg_connecting])

        result = evaluate_group_itinerary(group)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert len(result.traveler_summaries[0].passport_result.segments_evaluated) == 2

    def test_unknown_destination_falls_back_to_default_requirements(self):
        traveler = _make_traveler(nationality="US", visa_records=[])
        segment = make_segment(destination="ZZ", departure=date(2030, 6, 1), arrival=date(2030, 6, 2))
        group = _make_group(travelers=[traveler], segments=[segment])

        result = evaluate_group_itinerary(group)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert "No visa on file for ZZ" in result.traveler_summaries[0].visa_result.reasons


class TestLayoverAndMultiSegmentGroupItineraries:
    """Multi-segment itineraries with layovers evaluate every segment for each traveler."""

    def test_layover_requiring_transit_visa_flags_non_exempt_traveler(self, base_requirements):
        layover_cn = make_segment(
            destination="CN",
            departure=date(2030, 6, 1),
            arrival=date(2030, 6, 2),
            is_layover=True,
            flight_number="DL100",
        )
        final_de = make_segment(
            origin="PVG",
            destination="DE",
            departure=date(2030, 6, 2),
            arrival=date(2030, 6, 3),
            is_layover=False,
            flight_number="DL200",
        )
        no_visa_traveler = _make_traveler(skymiles_number="1000001", nationality="US", visa_records=[])
        cn_visa = VisaRecord(
            country_code="CN",
            visa_type="TRANSIT",
            issue_date=date(2029, 1, 1),
            expiry_date=date(2031, 1, 1),
            visa_number="V-CN1",
        )
        visa_holder = _make_traveler(
            skymiles_number="1000002",
            first_name="Bob",
            nationality="US",
            visa_records=[cn_visa],
        )
        group = _make_group(travelers=[no_visa_traveler, visa_holder], segments=[layover_cn, final_de])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].visa_result.is_alert_required is True
        assert "No visa on file for CN" in result.traveler_summaries[0].visa_result.reasons
        assert result.traveler_summaries[1].visa_result.is_alert_required is False

    def test_layover_without_transit_visa_requirement_skips_visa_alert(self, base_requirements):
        layover_de = make_segment(
            destination="DE",
            departure=date(2030, 6, 1),
            arrival=date(2030, 6, 2),
            is_layover=True,
            flight_number="DL100",
        )
        final_jp = make_segment(
            origin="FRA",
            destination="JP",
            departure=date(2030, 6, 2),
            arrival=date(2030, 6, 3),
            is_layover=False,
            flight_number="DL200",
        )
        jp_visa = VisaRecord(
            country_code="JP",
            visa_type="TOURIST",
            issue_date=date(2029, 1, 1),
            expiry_date=date(2031, 1, 1),
            visa_number="V-JP1",
        )
        traveler = _make_traveler(nationality="IN", visa_records=[jp_visa])
        group = _make_group(travelers=[traveler], segments=[layover_de, final_jp])

        result = evaluate_group_itinerary(group, base_requirements)

        assert result.group_severity is None
        assert result.traveler_summaries[0].visa_result.is_alert_required is False
        assert result.traveler_summaries[0].passport_result.is_alert_required is False
