"""Tests for the group itinerary evaluator."""

from dataclasses import replace
from datetime import date

import src.data.country_requirements as reqs_mod
from src.evaluators.group_evaluator import evaluate_group_itinerary
from src.models.types import (
    AlertSeverity,
    GroupItinerary,
    SkyMilesProfile,
    TravelDocRequirements,
    VisaRecord,
)

from tests.conftest import make_profile, make_segment


DEPARTURE = date(2031, 6, 1)
ARRIVAL = date(2031, 6, 2)


def _requirements() -> dict[str, TravelDocRequirements]:
    """Made-up countries isolated from production COUNTRY_REQUIREMENTS."""
    return {
        "XA": TravelDocRequirements(
            country_code="XA",
            requires_visa=False,
            transit_visa_required=False,
            passport_validity_months=3,
            visa_exempt_nationalities=[],
        ),
        "XB": TravelDocRequirements(
            country_code="XB",
            requires_visa=True,
            transit_visa_required=False,
            passport_validity_months=6,
            visa_exempt_nationalities=["US"],
        ),
    }


def _traveler(
    skymiles_number: str = "1000001",
    first_name: str = "Ada",
    last_name: str = "Lovelace",
    **profile_overrides,
) -> SkyMilesProfile:
    """Clean traveler: passport valid for years, no visas needed for XA."""
    profile_overrides.setdefault("passport_expiry", date(2040, 1, 1))
    return replace(
        make_profile(**profile_overrides),
        skymiles_number=skymiles_number,
        first_name=first_name,
        last_name=last_name,
    )


def _visa(country_code: str = "XB", expiry: date = date(2040, 1, 1)) -> VisaRecord:
    return VisaRecord(
        country_code=country_code,
        visa_type="TOURIST",
        issue_date=date(2025, 1, 1),
        expiry_date=expiry,
        visa_number="V-1",
    )


def _group(
    travelers: list[SkyMilesProfile] | None = None,
    segments=None,
    confirmation_number: str = "DL-GROUP",
) -> GroupItinerary:
    travelers = travelers if travelers is not None else [_traveler()]
    segments = segments if segments is not None else [
        make_segment(destination="XA", departure=DEPARTURE, arrival=ARRIVAL)
    ]
    return GroupItinerary(
        confirmation_number=confirmation_number,
        segments=segments,
        travelers=travelers,
        primary_traveler=travelers[0].skymiles_number if travelers else "",
    )


class TestCleanGroup:
    """A group whose documents all satisfy requirements has no group severity."""

    def test_no_alerts_for_valid_group(self):
        group = _group(travelers=[_traveler("1"), _traveler("2", first_name="Bob")])

        result = evaluate_group_itinerary(group, _requirements())

        assert result.group_severity is None
        assert result.confirmation_number == "DL-GROUP"
        assert len(result.traveler_summaries) == 2
        for summary in result.traveler_summaries:
            assert summary.passport_result.is_alert_required is False
            assert summary.visa_result.is_alert_required is False

    def test_empty_traveler_list(self):
        group = _group(travelers=[])

        result = evaluate_group_itinerary(group, _requirements())

        assert result.traveler_summaries == []
        assert result.group_severity is None


class TestTravelerSummaries:
    """Each traveler gets a summary carrying identity and both results, in order."""

    def test_summary_identity_and_order(self):
        travelers = [
            _traveler("111", first_name="Ada", last_name="Lovelace"),
            _traveler("222", first_name="Grace", last_name="Hopper"),
        ]
        group = _group(travelers=travelers)

        result = evaluate_group_itinerary(group, _requirements())

        assert [s.skymiles_number for s in result.traveler_summaries] == ["111", "222"]
        assert result.traveler_summaries[1].first_name == "Grace"
        assert result.traveler_summaries[1].last_name == "Hopper"
        assert result.traveler_summaries[0].passport_result.profile is travelers[0]
        assert result.traveler_summaries[0].visa_result.profile is travelers[0]

    def test_shared_segments_evaluated_for_each_traveler(self):
        segments = [
            make_segment(destination="XA", departure=DEPARTURE, arrival=ARRIVAL),
            make_segment(destination="XB", departure=date(2031, 6, 10), arrival=date(2031, 6, 10)),
        ]
        group = _group(travelers=[_traveler("1", nationality="US"), _traveler("2", nationality="US")], segments=segments)

        result = evaluate_group_itinerary(group, _requirements())

        for summary in result.traveler_summaries:
            assert summary.passport_result.segments_evaluated == segments
            assert summary.visa_result.segments_evaluated == segments


class TestGroupSeverityAggregation:
    """Group severity is the highest severity found across all travelers."""

    def test_single_critical_traveler_makes_group_critical(self):
        bad = _traveler("2", passport_number=None)
        group = _group(travelers=[_traveler("1"), bad])

        result = evaluate_group_itinerary(group, _requirements())

        assert result.group_severity == AlertSeverity.CRITICAL
        assert result.traveler_summaries[0].passport_result.severity is None
        assert result.traveler_summaries[1].passport_result.severity == AlertSeverity.CRITICAL

    def test_info_only_group(self):
        # Passport meets XA's 3-month rule but expires within 6 months -> INFO
        info = _traveler("1", passport_expiry=date(2031, 10, 1))
        group = _group(travelers=[info])

        result = evaluate_group_itinerary(group, _requirements())

        assert result.group_severity == AlertSeverity.INFO

    def test_warning_outranks_earlier_info(self):
        # Traveler 1: visa-exempt, passport expiring within 6 months -> INFO
        # Traveler 2: visa expires on departure date -> WARNING
        info = _traveler("1", nationality="US", passport_expiry=date(2031, 10, 1))
        warning = _traveler("2", visa_records=[_visa("XB", expiry=DEPARTURE)])
        segments = [make_segment(destination="XB", departure=DEPARTURE, arrival=ARRIVAL)]
        reqs = _requirements()
        reqs["XB"] = replace(reqs["XB"], passport_validity_months=3)
        group = _group(travelers=[info, warning], segments=segments)

        result = evaluate_group_itinerary(group, reqs)

        assert result.traveler_summaries[0].passport_result.severity == AlertSeverity.INFO
        assert result.traveler_summaries[1].visa_result.severity == AlertSeverity.WARNING

        assert result.group_severity == AlertSeverity.WARNING

    def test_later_lower_severity_does_not_downgrade(self):
        critical = _traveler("1", passport_expiry=None)
        info = _traveler("2", passport_expiry=date(2031, 10, 1))
        group = _group(travelers=[critical, info])

        result = evaluate_group_itinerary(group, _requirements())

        assert result.group_severity == AlertSeverity.CRITICAL

    def test_visa_severity_outranks_passport_severity_for_same_traveler(self):
        # Passport INFO (expiring within 6 months) + visa WARNING (expires on departure)
        traveler = _traveler(
            passport_expiry=date(2031, 10, 1),
            visa_records=[_visa("XB", expiry=DEPARTURE)],
        )
        segments = [
            make_segment(destination="XA", departure=DEPARTURE, arrival=ARRIVAL),
            make_segment(destination="XB", departure=DEPARTURE, arrival=ARRIVAL),
        ]
        reqs = _requirements()
        reqs["XB"] = replace(reqs["XB"], passport_validity_months=3)
        group = _group(travelers=[traveler], segments=segments)

        result = evaluate_group_itinerary(group, reqs)

        summary = result.traveler_summaries[0]
        assert summary.passport_result.severity == AlertSeverity.INFO
        assert summary.visa_result.severity == AlertSeverity.WARNING
        assert result.group_severity == AlertSeverity.WARNING

    def test_missing_visa_makes_group_critical(self):
        segments = [make_segment(destination="XB", departure=DEPARTURE, arrival=ARRIVAL)]
        group = _group(travelers=[_traveler("1", nationality="US"), _traveler("2", nationality="IN")], segments=segments)

        result = evaluate_group_itinerary(group, _requirements())

        assert result.traveler_summaries[0].visa_result.severity is None
        assert result.traveler_summaries[1].visa_result.severity == AlertSeverity.CRITICAL
        assert "No visa on file for XB" in result.traveler_summaries[1].visa_result.reasons
        assert result.group_severity == AlertSeverity.CRITICAL


class TestLayovers:
    """Layovers in countries without transit-visa rules do not alert the group."""

    def test_layover_without_transit_visa_requirement(self):
        segments = [
            make_segment(destination="XB", departure=DEPARTURE, arrival=DEPARTURE, is_layover=True),
            make_segment(destination="XA", departure=DEPARTURE, arrival=ARRIVAL),
        ]
        group = _group(travelers=[_traveler(nationality="IN")], segments=segments)

        result = evaluate_group_itinerary(group, _requirements())

        assert result.group_severity is None

    def test_layover_with_transit_visa_requirement(self):
        reqs = _requirements()
        reqs["XB"] = replace(reqs["XB"], transit_visa_required=True)
        segments = [
            make_segment(destination="XB", departure=DEPARTURE, arrival=DEPARTURE, is_layover=True),
            make_segment(destination="XA", departure=DEPARTURE, arrival=ARRIVAL),
        ]
        group = _group(travelers=[_traveler(nationality="IN")], segments=segments)

        result = evaluate_group_itinerary(group, reqs)

        assert result.group_severity == AlertSeverity.CRITICAL


class TestItineraryChange:
    """Re-evaluating after an itinerary change reflects the new segments."""

    def test_changed_destination_introduces_alert(self):
        travelers = [_traveler(nationality="IN")]
        original = _group(travelers=travelers)
        changed = _group(
            travelers=travelers,
            segments=[make_segment(destination="XB", departure=DEPARTURE, arrival=ARRIVAL)],
        )

        before = evaluate_group_itinerary(original, _requirements())
        after = evaluate_group_itinerary(changed, _requirements())

        assert before.group_severity is None
        assert after.group_severity == AlertSeverity.CRITICAL

    def test_later_departure_pushes_passport_below_minimum(self):
        travelers = [_traveler(passport_expiry=date(2031, 10, 1))]
        changed = _group(
            travelers=travelers,
            segments=[make_segment(destination="XA", departure=date(2031, 8, 1), arrival=date(2031, 8, 2))],
        )

        result = evaluate_group_itinerary(changed, _requirements())

        assert result.group_severity == AlertSeverity.CRITICAL
        assert any("does not meet XA's 3-month" in r for r in result.traveler_summaries[0].passport_result.reasons)


class TestDefaultRequirementsLookup:
    """With requirements=None, per-destination rules come from the default data."""

    def test_uses_country_requirements_data(self):
        original = reqs_mod.COUNTRY_REQUIREMENTS
        reqs_mod.COUNTRY_REQUIREMENTS = _requirements()
        try:
            segments = [
                make_segment(destination="XA", departure=DEPARTURE, arrival=ARRIVAL),
                make_segment(destination="XA", departure=date(2031, 6, 20), arrival=date(2031, 6, 20)),
            ]
            group = _group(travelers=[_traveler(passport_expiry=date(2031, 8, 1))], segments=segments)

            result = evaluate_group_itinerary(group)
        finally:
            reqs_mod.COUNTRY_REQUIREMENTS = original

        assert result.group_severity == AlertSeverity.CRITICAL
        assert any("XA's 3-month" in r for r in result.traveler_summaries[0].passport_result.reasons)

    def test_unknown_country_falls_back_to_default(self):
        original = reqs_mod.COUNTRY_REQUIREMENTS
        reqs_mod.COUNTRY_REQUIREMENTS = {}
        try:
            segments = [make_segment(destination="ZZ", departure=DEPARTURE, arrival=ARRIVAL)]
            group = _group(travelers=[_traveler(nationality="US")], segments=segments)

            result = evaluate_group_itinerary(group)
        finally:
            reqs_mod.COUNTRY_REQUIREMENTS = original

        # Default rules require a visa with no exemptions
        assert result.group_severity == AlertSeverity.CRITICAL
        assert "No visa on file for ZZ" in result.traveler_summaries[0].visa_result.reasons
