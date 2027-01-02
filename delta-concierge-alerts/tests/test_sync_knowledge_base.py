"""Tests for the Knowledge Base S3 sync handler."""

import json

import boto3
import moto
import pytest

import src.handlers.sync_knowledge_base as sync_kb_mod
from src.data.country_requirements import COUNTRY_REQUIREMENTS
from src.handlers.sync_knowledge_base import _build_document, handler
from src.models.types import TravelDocRequirements

OPTIONAL_FIELDS = {
    "embassy_url": "https://embassy.example.com",
    "evisa_portal_url": "https://evisa.example.com",
    "estimated_processing_days": 14,
    "entry_form_url": "https://entry.example.com",
}


@pytest.fixture(autouse=True)
def s3():
    """Point the handler at a moto S3 client with the knowledge base bucket."""
    with moto.mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=sync_kb_mod.KNOWLEDGE_BASE_BUCKET)

        orig_client = sync_kb_mod.s3_client
        sync_kb_mod.s3_client = client

        try:
            yield client
        finally:
            sync_kb_mod.s3_client = orig_client


def _make_requirements(**overrides) -> TravelDocRequirements:
    """Build requirements with no optional fields set unless overridden."""
    fields = {
        "country_code": "DE",
        "requires_visa": True,
        "transit_visa_required": False,
        "passport_validity_months": 3,
        "visa_exempt_nationalities": ["US", "GB"],
    }
    fields.update(overrides)
    return TravelDocRequirements(**fields)


def _list_keys(s3) -> set[str]:
    response = s3.list_objects_v2(Bucket=sync_kb_mod.KNOWLEDGE_BASE_BUCKET)
    return {obj["Key"] for obj in response.get("Contents", [])}


def _get_object(s3, country_code: str) -> dict:
    return s3.get_object(
        Bucket=sync_kb_mod.KNOWLEDGE_BASE_BUCKET,
        Key=f"country-requirements/{country_code}.json",
    )


class TestRequiredFields:
    """Every document carries the core requirements and a display name."""

    def test_maps_required_fields_and_omits_unset_optionals(self):
        doc = _build_document("DE", _make_requirements())

        assert doc == {
            "country_code": "DE",
            "country_name": "Germany",
            "visa_required": True,
            "transit_visa_required": False,
            "passport_validity_months": 3,
            "visa_exempt_nationalities": ["US", "GB"],
        }

    def test_unmapped_country_name_falls_back_to_code(self):
        doc = _build_document("XX", _make_requirements(country_code="XX"))

        assert doc["country_name"] == "XX"


class TestOptionalFields:
    """Each optional field is included independently, only when it has a value."""

    @pytest.mark.parametrize("field, value", OPTIONAL_FIELDS.items())
    def test_includes_only_the_field_that_is_set(self, field, value):
        doc = _build_document("DE", _make_requirements(**{field: value}))

        assert {k: v for k, v in doc.items() if k in OPTIONAL_FIELDS} == {field: value}

    def test_zero_processing_days_is_kept(self):
        doc = _build_document("DE", _make_requirements(estimated_processing_days=0))

        assert doc["estimated_processing_days"] == 0

    @pytest.mark.parametrize(
        "field", ["embassy_url", "evisa_portal_url", "entry_form_url"]
    )
    def test_empty_url_is_omitted(self, field):
        doc = _build_document("DE", _make_requirements(**{field: ""}))

        assert field not in doc


class TestS3Sync:
    """The handler uploads one JSON document per country and reports the count."""

    def test_uploads_every_country(self, s3):
        response = handler({}, None)

        assert response == {
            "statusCode": 200,
            "body": {"documents_synced": len(COUNTRY_REQUIREMENTS)},
        }
        assert _list_keys(s3) == {
            f"country-requirements/{code}.json" for code in COUNTRY_REQUIREMENTS
        }

    def test_uploaded_object_is_the_json_document(self, s3, monkeypatch):
        reqs = _make_requirements(**OPTIONAL_FIELDS)
        monkeypatch.setattr(sync_kb_mod, "COUNTRY_REQUIREMENTS", {"DE": reqs})

        handler({}, None)

        obj = _get_object(s3, "DE")
        assert obj["ContentType"] == "application/json"
        assert json.loads(obj["Body"].read()) == {
            "country_code": "DE",
            "country_name": "Germany",
            "visa_required": True,
            "transit_visa_required": False,
            "passport_validity_months": 3,
            "visa_exempt_nationalities": ["US", "GB"],
            **OPTIONAL_FIELDS,
        }

    def test_resync_overwrites_stale_document(self, s3, monkeypatch):
        for months in (3, 6):
            reqs = _make_requirements(passport_validity_months=months)
            monkeypatch.setattr(sync_kb_mod, "COUNTRY_REQUIREMENTS", {"DE": reqs})
            handler({}, None)

        doc = json.loads(_get_object(s3, "DE")["Body"].read())

        assert _list_keys(s3) == {"country-requirements/DE.json"}
        assert doc["passport_validity_months"] == 6

    def test_no_countries_uploads_nothing(self, s3, monkeypatch):
        monkeypatch.setattr(sync_kb_mod, "COUNTRY_REQUIREMENTS", {})

        response = handler({}, None)

        assert response == {"statusCode": 200, "body": {"documents_synced": 0}}
        assert _list_keys(s3) == set()

    def test_upload_failure_propagates(self, s3):
        """A missing bucket must fail the invocation, not report success."""
        s3.delete_bucket(Bucket=sync_kb_mod.KNOWLEDGE_BASE_BUCKET)

        with pytest.raises(s3.exceptions.NoSuchBucket):
            handler({}, None)
