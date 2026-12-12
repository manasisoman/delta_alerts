"""Unit tests for country travel document requirements data and lookup."""

import src.data.country_requirements as country_req_mod
from src.data.country_requirements import (
    COUNTRY_REQUIREMENTS,
    _DEFAULT_REQUIREMENTS,
    get_requirements,
)
from src.models.types import TravelDocRequirements


def _make_requirement(
    country_code: str = "XA",
    requires_visa: bool = True,
    transit_visa_required: bool = False,
    passport_validity_months: int = 3,
    visa_exempt_nationalities: list[str] | None = None,
    embassy_url: str | None = None,
    evisa_portal_url: str | None = None,
    estimated_processing_days: int | None = None,
    entry_form_url: str | None = None,
) -> TravelDocRequirements:
    """Helper to build a TravelDocRequirements instance with sensible defaults."""
    return TravelDocRequirements(
        country_code=country_code,
        requires_visa=requires_visa,
        transit_visa_required=transit_visa_required,
        passport_validity_months=passport_validity_months,
        visa_exempt_nationalities=(
            ["US", "GB"] if visa_exempt_nationalities is None else visa_exempt_nationalities
        ),
        embassy_url=embassy_url,
        evisa_portal_url=evisa_portal_url,
        estimated_processing_days=estimated_processing_days,
        entry_form_url=entry_form_url,
    )


class TestGetRequirementsKnownCountry:
    """Looking up a known country code returns its configured requirements."""

    def test_returns_matching_requirements_from_isolated_catalog(self):
        xa_req = _make_requirement(country_code="XA", passport_validity_months=3)
        xb_req = _make_requirement(
            country_code="XB",
            transit_visa_required=True,
            passport_validity_months=6,
            visa_exempt_nationalities=[],
        )
        original = country_req_mod.COUNTRY_REQUIREMENTS
        country_req_mod.COUNTRY_REQUIREMENTS = {"XA": xa_req, "XB": xb_req}

        try:
            result = get_requirements("XA")
        finally:
            country_req_mod.COUNTRY_REQUIREMENTS = original

        assert result == xa_req
        assert result.country_code == "XA"
        assert result.passport_validity_months == 3

    def test_returns_schengen_country_requirements(self):
        result = get_requirements("DE")

        assert result is COUNTRY_REQUIREMENTS["DE"]
        assert result.country_code == "DE"
        assert result.requires_visa is True
        assert result.transit_visa_required is False
        assert result.passport_validity_months == 3
        assert "US" in result.visa_exempt_nationalities

    def test_returns_non_schengen_transit_visa_country(self):
        result = get_requirements("CN")

        assert result is COUNTRY_REQUIREMENTS["CN"]
        assert result.country_code == "CN"
        assert result.requires_visa is True
        assert result.transit_visa_required is True
        assert result.passport_validity_months == 6
        assert result.visa_exempt_nationalities == []

    def test_returns_visa_free_country(self):
        result = get_requirements("CL")

        assert result is COUNTRY_REQUIREMENTS["CL"]
        assert result.country_code == "CL"
        assert result.requires_visa is False
        assert result.transit_visa_required is False
        assert result.passport_validity_months == 6

    def test_returns_country_with_optional_metadata(self):
        ca_result = get_requirements("CA")
        il_result = get_requirements("IL")

        assert ca_result.embassy_url is not None
        assert ca_result.evisa_portal_url is not None
        assert ca_result.estimated_processing_days == 14
        assert il_result.entry_form_url is not None


class TestGetRequirementsFallback:
    """Unknown or unmatched country codes fall back to default requirements."""

    def test_unknown_country_code_returns_default_requirements(self):
        result = get_requirements("ZZ")

        assert result is _DEFAULT_REQUIREMENTS
        assert result.country_code == "DEFAULT"
        assert result.requires_visa is True
        assert result.transit_visa_required is False
        assert result.passport_validity_months == 6
        assert result.visa_exempt_nationalities == []
        assert result.embassy_url is None
        assert result.evisa_portal_url is None
        assert result.estimated_processing_days is None
        assert result.entry_form_url is None

    def test_empty_country_code_returns_default_requirements(self):
        result = get_requirements("")

        assert result is _DEFAULT_REQUIREMENTS

    def test_lowercase_country_code_falls_back_to_default(self):
        result = get_requirements("de")

        assert result is _DEFAULT_REQUIREMENTS

    def test_missing_code_in_isolated_catalog_returns_default(self):
        xa_req = _make_requirement(country_code="XA")
        original = country_req_mod.COUNTRY_REQUIREMENTS
        country_req_mod.COUNTRY_REQUIREMENTS = {"XA": xa_req}

        try:
            result = get_requirements("XB")
        finally:
            country_req_mod.COUNTRY_REQUIREMENTS = original

        assert result is _DEFAULT_REQUIREMENTS


class TestCountryRequirementsCatalogIntegrity:
    """Static catalog entries satisfy basic schema and formatting invariants."""

    def test_all_keys_match_entry_country_code(self):
        assert len(COUNTRY_REQUIREMENTS) > 0

        for code, req in COUNTRY_REQUIREMENTS.items():
            assert isinstance(req, TravelDocRequirements)
            assert len(code) == 2
            assert code.isupper()
            assert req.country_code == code

    def test_all_entries_have_positive_passport_validity(self):
        for code, req in COUNTRY_REQUIREMENTS.items():
            assert req.passport_validity_months > 0, f"{code} has non-positive validity"

    def test_all_exempt_nationalities_are_valid_codes(self):
        for code, req in COUNTRY_REQUIREMENTS.items():
            for nat in req.visa_exempt_nationalities:
                assert len(nat) == 2 and nat.isupper(), f"Invalid nationality {nat!r} in {code}"
                assert nat != code, f"{code} lists itself in visa_exempt_nationalities"

    def test_optional_processing_days_are_positive_when_set(self):
        for code, req in COUNTRY_REQUIREMENTS.items():
            if req.estimated_processing_days is not None:
                assert req.estimated_processing_days > 0, f"{code} has non-positive processing days"
