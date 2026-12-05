"""Critical-path tests for the visa evaluator."""

from datetime import date

import src.data.country_requirements as country_requirements_mod
from src.config import VISA_EXPIRY_WARNING_DAYS
from src.evaluators.visa_evaluator import (
    _find_matching_visa,
    _max_severity,
    evaluate_visa_requirements,
)
from src.models.types import AlertSeverity, TravelDocRequirements, VisaRecord

from tests.conftest import make_itinerary, make_profile, make_segment


DEPARTURE = date(2030, 9, 1)


def _visa(
    country_code: str = "CN",
    expiry_date: date = date(2032, 1, 1),
    visa_number: str = "V100",
    issue_date: date = date(2025, 1, 1),
) -> VisaRecord:
    return VisaRecord(
        country_code=country_code, visa_type="TOURIST",
        issue_date=issue_date, expiry_date=expiry_date,
        visa_number=visa_number,
    )


def _reqs(
    country_code: str = "XA",
    requires_visa: bool = True,
    transit_visa_required: bool = False,
    visa_exempt_nationalities: list[str] | None = None,
) -> TravelDocRequirements:
    return TravelDocRequirements(
        country_code=country_code,
        requires_visa=requires_visa,
        transit_visa_required=transit_visa_required,
        passport_validity_months=3,
        visa_exempt_nationalities=visa_exempt_nationalities or [],
    )


class TestMissingVisa:
    """No visa on file for a country that requires one → CRITICAL."""

    def test_no_visa_for_required_country(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="CN", departure=DEPARTURE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "No visa on file for CN" in result.reasons

    def test_visa_for_other_country_does_not_match(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[_visa(country_code="JP")])
        segment = make_segment(destination="CN", departure=DEPARTURE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == ["No visa on file for CN"]


class TestExpiredVisa:
    """Visa on file but already expired → CRITICAL."""

    def test_visa_expired_before_today(self, base_requirements):
        visa = _visa(issue_date=date(2020, 1, 1), expiry_date=date(2022, 1, 1))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=DEPARTURE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "Visa for CN has expired" in result.reasons


class TestVisaExpiresBeforeTravel:
    """Visa expires before departure (but after today) → CRITICAL."""

    def test_visa_expires_before_departure(self, base_requirements):
        visa = _visa(expiry_date=date(2030, 7, 1))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=DEPARTURE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL
        assert "Visa for CN expires before date of travel" in result.reasons

    def test_visa_expires_day_before_departure(self, base_requirements):
        visa = _visa(expiry_date=date(2030, 8, 31))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=DEPARTURE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == ["Visa for CN expires before date of travel"]


class TestVisaExpiresOnTravelDate:
    """Visa expiring exactly on the departure date → WARNING."""

    def test_visa_expires_on_departure(self, base_requirements):
        visa = _visa(expiry_date=DEPARTURE)
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=DEPARTURE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.WARNING
        assert result.reasons == ["Visa for CN expires on date of travel"]


class TestVisaExpiryWarningWindow:
    """Visa expiring within VISA_EXPIRY_WARNING_DAYS after departure → INFO; beyond → no alert."""

    def test_visa_expires_day_after_departure(self, base_requirements):
        visa = _visa(expiry_date=date(2030, 9, 2))
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=DEPARTURE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.INFO
        assert result.reasons == [
            f"Visa for CN expires within {VISA_EXPIRY_WARNING_DAYS} days of travel"
        ]

    def test_visa_expires_on_warning_threshold(self, base_requirements):
        visa = _visa(expiry_date=date(2030, 10, 1))  # departure + 30 days
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=DEPARTURE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.severity == AlertSeverity.INFO
        assert len(result.reasons) == 1

    def test_visa_expires_after_warning_threshold(self, base_requirements):
        visa = _visa(expiry_date=date(2030, 10, 2))  # departure + 31 days
        profile = make_profile(nationality="IN", visa_records=[visa])
        segment = make_segment(destination="CN", departure=DEPARTURE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []


class TestValidVisaHappyPath:
    """Valid visa well beyond travel → no alert, evaluation fields populated."""

    def test_valid_visa_no_alert(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[_visa()])
        segment = make_segment(destination="CN", departure=DEPARTURE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None
        assert result.reasons == []
        assert result.validation_errors == []
        assert result.profile is profile
        assert result.segments_evaluated == itinerary.segments

    def test_empty_itinerary_no_alert(self, base_requirements):
        profile = make_profile(nationality="IN")
        itinerary = make_itinerary()

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None


class TestVisaNotRequired:
    """Destinations that do not require a visa are skipped."""

    def test_country_without_visa_requirement_skipped(self):
        requirements = {"XA": _reqs(country_code="XA", requires_visa=False)}
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="XA", departure=DEPARTURE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, requirements)

        assert result.is_alert_required is False
        assert result.severity is None


class TestVisaExemptNationality:
    """Travelers whose nationality is visa-exempt are skipped."""

    def test_exempt_nationality_skipped(self, base_requirements):
        profile = make_profile(nationality="US", visa_records=[])
        segment = make_segment(destination="DE", departure=DEPARTURE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.reasons == []

    def test_non_exempt_nationality_alerts(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="DE", departure=DEPARTURE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == ["No visa on file for DE"]


class TestLayoverWithTransitVisaRequired:
    def test_layover_with_transit_visa_required(self, base_requirements):
        """China requires transit visa → layover without visa should alert."""
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="CN", departure=DEPARTURE, is_layover=True)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is True
        assert result.severity == AlertSeverity.CRITICAL


class TestLayoverWithoutTransitVisaRequired:
    """Layovers in countries that don't require a transit visa are skipped."""

    def test_layover_skipped_when_transit_visa_not_required(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        segment = make_segment(destination="JP", departure=DEPARTURE, is_layover=True)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False
        assert result.severity is None

    def test_layover_skip_only_applies_to_layover_segment(self, base_requirements):
        profile = make_profile(nationality="IN", visa_records=[])
        layover = make_segment(destination="JP", departure=DEPARTURE, is_layover=True)
        final = make_segment(
            destination="DE", departure=date(2030, 9, 2), flight_number="DL200", origin="NRT",
        )
        itinerary = make_itinerary(layover, final)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.reasons == ["No visa on file for DE"]


class TestRequirementsFallback:
    """Destinations missing from the passed requirements fall back to get_requirements()."""

    def test_unknown_country_uses_default_requirements(self):
        saved = country_requirements_mod.COUNTRY_REQUIREMENTS
        country_requirements_mod.COUNTRY_REQUIREMENTS = {}
        try:
            profile = make_profile(nationality="IN", visa_records=[])
            segment = make_segment(destination="XA", departure=DEPARTURE)
            itinerary = make_itinerary(segment)

            result = evaluate_visa_requirements(profile, itinerary, {})
        finally:
            country_requirements_mod.COUNTRY_REQUIREMENTS = saved

        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == ["No visa on file for XA"]

    def test_fallback_uses_country_requirements_entry(self):
        saved = country_requirements_mod.COUNTRY_REQUIREMENTS
        country_requirements_mod.COUNTRY_REQUIREMENTS = {
            "XB": _reqs(country_code="XB", requires_visa=False),
        }
        try:
            profile = make_profile(nationality="IN", visa_records=[])
            segment = make_segment(destination="XB", departure=DEPARTURE)
            itinerary = make_itinerary(segment)

            result = evaluate_visa_requirements(profile, itinerary, {})
        finally:
            country_requirements_mod.COUNTRY_REQUIREMENTS = saved

        assert result.is_alert_required is False

    def test_passed_requirements_take_precedence(self):
        saved = country_requirements_mod.COUNTRY_REQUIREMENTS
        country_requirements_mod.COUNTRY_REQUIREMENTS = {
            "XB": _reqs(country_code="XB", requires_visa=False),
        }
        try:
            requirements = {"XB": _reqs(country_code="XB", requires_visa=True)}
            profile = make_profile(nationality="IN", visa_records=[])
            segment = make_segment(destination="XB", departure=DEPARTURE)
            itinerary = make_itinerary(segment)

            result = evaluate_visa_requirements(profile, itinerary, requirements)
        finally:
            country_requirements_mod.COUNTRY_REQUIREMENTS = saved

        assert result.reasons == ["No visa on file for XB"]


class TestVisaSelection:
    """When multiple visas match a country, the one with the latest expiry wins."""

    def test_valid_visa_chosen_over_expired(self, base_requirements):
        expired = _visa(expiry_date=date(2022, 1, 1), visa_number="OLD")
        valid = _visa(expiry_date=date(2032, 1, 1), visa_number="NEW")
        profile = make_profile(nationality="IN", visa_records=[expired, valid])
        segment = make_segment(destination="CN", departure=DEPARTURE)
        itinerary = make_itinerary(segment)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.is_alert_required is False

    def test_find_matching_visa_returns_latest_expiry(self):
        records = [
            _visa(expiry_date=date(2031, 1, 1), visa_number="A"),
            _visa(expiry_date=date(2033, 1, 1), visa_number="B"),
            _visa(expiry_date=date(2032, 1, 1), visa_number="C"),
            _visa(country_code="JP", expiry_date=date(2040, 1, 1), visa_number="JP"),
        ]

        match = _find_matching_visa(records, "CN")

        assert match.visa_number == "B"

    def test_find_matching_visa_none_when_no_match(self):
        records = [_visa(country_code="JP")]

        match = _find_matching_visa(records, "CN")

        assert match is None


class TestMultiSegmentSeverityConsolidation:
    """Severity is the highest across segments; reasons accumulate in segment order."""

    def test_critical_overrides_warning_and_info(self, base_requirements):
        visas = [
            _visa(country_code="JP", expiry_date=date(2030, 9, 10), visa_number="JP"),
            _visa(country_code="DE", expiry_date=date(2030, 9, 5), visa_number="DE"),
        ]
        profile = make_profile(nationality="IN", visa_records=visas)
        info_seg = make_segment(destination="JP", departure=DEPARTURE, flight_number="DL1")
        warning_seg = make_segment(
            destination="DE", departure=date(2030, 9, 5), flight_number="DL2",
        )
        critical_seg = make_segment(
            destination="CN", departure=date(2030, 9, 8), flight_number="DL3",
        )
        itinerary = make_itinerary(info_seg, warning_seg, critical_seg)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.severity == AlertSeverity.CRITICAL
        assert result.reasons == [
            f"Visa for JP expires within {VISA_EXPIRY_WARNING_DAYS} days of travel",
            "Visa for DE expires on date of travel",
            "No visa on file for CN",
        ]

    def test_later_lower_severity_does_not_downgrade(self, base_requirements):
        visas = [_visa(country_code="JP", expiry_date=date(2030, 9, 10), visa_number="JP")]
        profile = make_profile(nationality="IN", visa_records=visas)
        critical_seg = make_segment(destination="CN", departure=DEPARTURE, flight_number="DL1")
        info_seg = make_segment(destination="JP", departure=DEPARTURE, flight_number="DL2")
        itinerary = make_itinerary(critical_seg, info_seg)

        result = evaluate_visa_requirements(profile, itinerary, base_requirements)

        assert result.severity == AlertSeverity.CRITICAL
        assert len(result.reasons) == 2

    def test_itinerary_change_re_evaluation(self, base_requirements):
        """Moving departure past visa expiry flips the result from no alert to CRITICAL."""
        profile = make_profile(nationality="IN", visa_records=[_visa(expiry_date=date(2030, 12, 1))])
        original = make_itinerary(make_segment(destination="CN", departure=DEPARTURE))
        changed = make_itinerary(make_segment(destination="CN", departure=date(2030, 12, 15)))

        before = evaluate_visa_requirements(profile, original, base_requirements)
        after = evaluate_visa_requirements(profile, changed, base_requirements)

        assert before.is_alert_required is False
        assert after.severity == AlertSeverity.CRITICAL
        assert after.reasons == ["Visa for CN expires before date of travel"]


class TestMaxSeverity:
    """_max_severity returns the higher-ranked severity."""

    def test_none_current_returns_new(self):
        assert _max_severity(None, AlertSeverity.INFO) == AlertSeverity.INFO

    def test_higher_new_replaces_current(self):
        assert _max_severity(AlertSeverity.INFO, AlertSeverity.WARNING) == AlertSeverity.WARNING

    def test_lower_new_keeps_current(self):
        assert _max_severity(AlertSeverity.CRITICAL, AlertSeverity.INFO) == AlertSeverity.CRITICAL

    def test_equal_keeps_current(self):
        assert _max_severity(AlertSeverity.WARNING, AlertSeverity.WARNING) == AlertSeverity.WARNING
