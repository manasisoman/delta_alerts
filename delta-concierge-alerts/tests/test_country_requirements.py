"""Tests for country-specific travel document requirements."""

import pytest

from src.data.country_requirements import (
    COUNTRY_REQUIREMENTS,
    _DEFAULT_REQUIREMENTS,
    get_requirements,
)
from src.models.types import TravelDocRequirements


class TestKnownCountryLookup:
    """Looking up a configured country returns its TravelDocRequirements entry."""

    def test_schengen_country_returns_3_month_validity(self):
        country_code = "DE"

        result = get_requirements(country_code)

        assert result is COUNTRY_REQUIREMENTS["DE"]
        assert result.country_code == "DE"
        assert result.requires_visa is True
        assert result.transit_visa_required is False
        assert result.passport_validity_months == 3
        assert "US" in result.visa_exempt_nationalities

    def test_non_schengen_country_with_transit_visa(self):
        country_code = "CN"

        result = get_requirements(country_code)

        assert result is COUNTRY_REQUIREMENTS["CN"]
        assert result.country_code == "CN"
        assert result.requires_visa is True
        assert result.transit_visa_required is True
        assert result.passport_validity_months == 6
        assert result.visa_exempt_nationalities == []

    def test_visa_free_destination_country(self):
        country_code = "CL"

        result = get_requirements(country_code)

        assert result is COUNTRY_REQUIREMENTS["CL"]
        assert result.requires_visa is False
        assert result.transit_visa_required is False
        assert result.passport_validity_months == 6

    def test_country_with_portal_urls_and_processing_days(self):
        country_code = "CA"

        result = get_requirements(country_code)

        assert result.embassy_url is not None
        assert result.evisa_portal_url is not None
        assert result.estimated_processing_days == 14

    def test_country_with_entry_form_url(self):
        country_code = "IL"

        result = get_requirements(country_code)

        assert result.entry_form_url is not None
        assert result.embassy_url is not None
        assert result.estimated_processing_days == 14


class TestFallbackDefaultRequirements:
    """Unrecognized country codes fall back to conservative default requirements."""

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

    def test_lowercase_code_falls_back_to_default(self):
        country_code = "de"

        result = get_requirements(country_code)

        assert result is _DEFAULT_REQUIREMENTS

    def test_empty_string_falls_back_to_default(self):
        country_code = ""

        result = get_requirements(country_code)

        assert result is _DEFAULT_REQUIREMENTS


class TestCountryRequirementsDataIntegrity:
    """All configured entries in COUNTRY_REQUIREMENTS satisfy schema invariants."""

    def test_keys_match_country_code_and_are_iso_alpha2(self):
        entries = COUNTRY_REQUIREMENTS.items()

        for key, req in entries:
            assert isinstance(req, TravelDocRequirements)
            assert key == req.country_code
            assert len(key) == 2 and key.isalpha() and key.isupper()

    def test_validity_windows_and_exempt_nationalities_are_well_formed(self):
        requirements = COUNTRY_REQUIREMENTS.values()

        for req in requirements:
            assert req.passport_validity_months in (3, 6)
            for nat in req.visa_exempt_nationalities:
                assert len(nat) == 2 and nat.isalpha() and nat.isupper()

    def test_optional_metadata_fields_are_valid_when_present(self):
        requirements = COUNTRY_REQUIREMENTS.values()

        for req in requirements:
            if req.estimated_processing_days is not None:
                assert req.estimated_processing_days > 0
            for url in (req.embassy_url, req.evisa_portal_url, req.entry_form_url):
                if url is not None:
                    assert url.startswith(("http://", "https://"))

    @pytest.mark.parametrize("code", ["DE", "FR", "IT", "ES", "NL", "AT", "BE", "CH", "PT", "GR"])
    def test_schengen_countries_require_3_month_validity_and_no_transit_visa(self, code):
        result = get_requirements(code)

        assert result.passport_validity_months == 3
        assert result.transit_visa_required is False
