"""Tests for country requirement lookup and the static requirements table."""

import src.data.country_requirements as cr_mod
from src.data.country_requirements import get_requirements
from src.models.types import TravelDocRequirements


def _make_requirements(**overrides) -> TravelDocRequirements:
    defaults = dict(
        country_code="XA",
        requires_visa=True,
        transit_visa_required=False,
        passport_validity_months=3,
        visa_exempt_nationalities=["US"],
    )
    defaults.update(overrides)
    return TravelDocRequirements(**defaults)


def _with_requirements(table, fn):
    original = cr_mod.COUNTRY_REQUIREMENTS
    cr_mod.COUNTRY_REQUIREMENTS = table
    try:
        return fn()
    finally:
        cr_mod.COUNTRY_REQUIREMENTS = original


class TestKnownCountryLookup:
    """A country present in the table returns its own requirements object."""

    def test_returns_listed_entry(self):
        xa = _make_requirements(country_code="XA")
        xb = _make_requirements(country_code="XB", passport_validity_months=6)

        result = _with_requirements({"XA": xa, "XB": xb}, lambda: get_requirements("XB"))

        assert result is xb

    def test_does_not_return_default_for_listed_country(self):
        xa = _make_requirements(country_code="XA")

        result = _with_requirements({"XA": xa}, lambda: get_requirements("XA"))

        assert result is not cr_mod._DEFAULT_REQUIREMENTS

    def test_real_schengen_country_has_3_month_validity(self):
        result = get_requirements("FR")

        assert result.country_code == "FR"
        assert result.passport_validity_months == 3


class TestUnknownCountryFallback:
    """An unlisted country falls back to the default requirements."""

    def test_unlisted_code_returns_default(self):
        xa = _make_requirements(country_code="XA")

        result = _with_requirements({"XA": xa}, lambda: get_requirements("ZZ"))

        assert result is cr_mod._DEFAULT_REQUIREMENTS

    def test_empty_table_returns_default(self):
        result = _with_requirements({}, lambda: get_requirements("XA"))

        assert result is cr_mod._DEFAULT_REQUIREMENTS

    def test_lookup_is_case_sensitive(self):
        xa = _make_requirements(country_code="XA")

        result = _with_requirements({"XA": xa}, lambda: get_requirements("xa"))

        assert result is cr_mod._DEFAULT_REQUIREMENTS

    def test_default_values(self):
        result = _with_requirements({}, lambda: get_requirements("ZZ"))

        assert result.country_code == "DEFAULT"
        assert result.requires_visa is True
        assert result.transit_visa_required is False
        assert result.passport_validity_months == 6
        assert result.visa_exempt_nationalities == []


class TestRequirementsTableIntegrity:
    """Every entry in the static table is internally consistent."""

    def test_keys_match_country_codes(self):
        mismatched = [
            key for key, req in cr_mod.COUNTRY_REQUIREMENTS.items()
            if req.country_code != key
        ]

        assert mismatched == []

    def test_validity_months_are_3_or_6(self):
        invalid = [
            key for key, req in cr_mod.COUNTRY_REQUIREMENTS.items()
            if req.passport_validity_months not in (3, 6)
        ]

        assert invalid == []

    def test_country_not_exempt_from_itself(self):
        self_exempt = [
            key for key, req in cr_mod.COUNTRY_REQUIREMENTS.items()
            if key in req.visa_exempt_nationalities
        ]

        assert self_exempt == []

    def test_schengen_countries_use_3_month_rule(self):
        schengen = ["DE", "FR", "IT", "ES", "NL", "AT", "BE", "CH", "PT", "GR"]

        months = {c: get_requirements(c).passport_validity_months for c in schengen}

        assert set(months.values()) == {3}
