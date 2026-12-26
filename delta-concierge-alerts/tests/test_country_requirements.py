"""Tests for country-specific travel document requirements lookup and data."""

from src.data.country_requirements import (
    COUNTRY_REQUIREMENTS,
    _DEFAULT_REQUIREMENTS,
    get_requirements,
)
from src.models.types import TravelDocRequirements


class TestKnownCountryLookup:
    """Looking up a configured country returns its specific requirements."""

    def test_schengen_country_returns_3_month_validity(self):
        country_code = "DE"

        result = get_requirements(country_code)

        assert result.country_code == "DE"
        assert result.passport_validity_months == 3
        assert result.requires_visa is True
        assert result.transit_visa_required is False
        assert "US" in result.visa_exempt_nationalities

    def test_non_schengen_transit_visa_country(self):
        country_code = "CN"

        result = get_requirements(country_code)

        assert result.country_code == "CN"
        assert result.passport_validity_months == 6
        assert result.requires_visa is True
        assert result.transit_visa_required is True
        assert result.visa_exempt_nationalities == []

    def test_visa_free_destination(self):
        country_code = "CL"

        result = get_requirements(country_code)

        assert result.country_code == "CL"
        assert result.requires_visa is False
        assert result.transit_visa_required is False
        assert result.passport_validity_months == 6

    def test_country_with_portal_and_processing_metadata(self):
        country_code = "CA"

        result = get_requirements(country_code)

        assert result.country_code == "CA"
        assert result.embassy_url is not None
        assert result.evisa_portal_url is not None
        assert result.estimated_processing_days == 14

    def test_country_with_entry_form_url(self):
        country_code = "IL"

        result = get_requirements(country_code)

        assert result.country_code == "IL"
        assert result.entry_form_url is not None
        assert result.embassy_url is not None

    def test_all_registered_countries_are_returned_by_lookup(self):
        codes = list(COUNTRY_REQUIREMENTS.keys())

        results = {code: get_requirements(code) for code in codes}

        for code in codes:
            assert results[code] is COUNTRY_REQUIREMENTS[code]


class TestFallbackRequirements:
    """Unknown or unmatched country codes fall back to conservative defaults."""

    def test_unknown_country_code_returns_default(self):
        country_code = "ZZ"

        result = get_requirements(country_code)

        assert result is _DEFAULT_REQUIREMENTS
        assert result.country_code == "DEFAULT"
        assert result.requires_visa is True
        assert result.transit_visa_required is False
        assert result.passport_validity_months == 6
        assert result.visa_exempt_nationalities == []
        assert result.embassy_url is None
        assert result.evisa_portal_url is None
        assert result.entry_form_url is None
        assert result.estimated_processing_days is None

    def test_lowercase_country_code_falls_back_to_default(self):
        country_code = "de"

        result = get_requirements(country_code)

        assert result is _DEFAULT_REQUIREMENTS

    def test_empty_country_code_falls_back_to_default(self):
        country_code = ""

        result = get_requirements(country_code)

        assert result is _DEFAULT_REQUIREMENTS


class TestCountryRequirementsIntegrity:
    """Static country requirement entries satisfy structural invariants."""

    def test_every_entry_key_matches_country_code_and_type(self):
        entries = COUNTRY_REQUIREMENTS.items()

        for key, req in entries:
            assert isinstance(req, TravelDocRequirements)
            assert req.country_code == key
            assert len(key) == 2
            assert key.isupper()

    def test_passport_validity_and_exempt_nationalities_are_well_formed(self):
        entries = COUNTRY_REQUIREMENTS.values()

        for req in entries:
            assert req.passport_validity_months > 0
            assert isinstance(req.visa_exempt_nationalities, list)
            for nat in req.visa_exempt_nationalities:
                assert len(nat) == 2
                assert nat.isupper()

    def test_optional_metadata_fields_have_valid_values(self):
        entries = COUNTRY_REQUIREMENTS.values()

        for req in entries:
            if req.embassy_url is not None:
                assert req.embassy_url.startswith(("http://", "https://"))
            if req.evisa_portal_url is not None:
                assert req.evisa_portal_url.startswith(("http://", "https://"))
            if req.entry_form_url is not None:
                assert req.entry_form_url.startswith(("http://", "https://"))
            if req.estimated_processing_days is not None:
                assert req.estimated_processing_days > 0

    def test_schengen_countries_require_3_month_passport_validity(self):
        schengen_codes = ["DE", "FR", "IT", "ES", "NL", "AT", "BE", "CH", "PT", "GR"]

        results = [get_requirements(code) for code in schengen_codes]

        assert all(req.passport_validity_months == 3 for req in results)
