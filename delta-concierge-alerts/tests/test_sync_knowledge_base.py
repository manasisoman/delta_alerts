"""Unit tests for the Bedrock Knowledge Base S3 sync Lambda handler."""

import json

import boto3
import moto
import pytest

import src.handlers.sync_knowledge_base as sync_mod
from src.handlers.sync_knowledge_base import _build_document, handler
from src.models.types import TravelDocRequirements


@pytest.fixture(autouse=True)
def _mock_s3():
    """Activate moto S3 mock, create the KB bucket, and patch module-level s3_client."""
    with moto.mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=sync_mod.KNOWLEDGE_BASE_BUCKET)

        orig_s3_client = sync_mod.s3_client
        sync_mod.s3_client = s3

        try:
            yield s3
        finally:
            sync_mod.s3_client = orig_s3_client


@pytest.fixture
def s3_client(_mock_s3):
    """Expose the moto S3 client created by _mock_s3."""
    return _mock_s3


def _make_requirements(**overrides) -> TravelDocRequirements:
    """Build a TravelDocRequirements instance with sensible defaults."""
    defaults = {
        "country_code": "XA",
        "requires_visa": True,
        "transit_visa_required": False,
        "passport_validity_months": 6,
        "visa_exempt_nationalities": ["US", "GB"],
        "embassy_url": None,
        "evisa_portal_url": None,
        "estimated_processing_days": None,
        "entry_form_url": None,
    }
    defaults.update(overrides)
    return TravelDocRequirements(**defaults)


class TestBuildDocumentRequiredFields:
    """_build_document maps required fields and resolves country names."""

    def test_required_fields_and_known_country_name(self):
        reqs = _make_requirements(country_code="DE", passport_validity_months=3)

        doc = _build_document("DE", reqs)

        assert doc == {
            "country_code": "DE",
            "country_name": "Germany",
            "visa_required": True,
            "transit_visa_required": False,
            "passport_validity_months": 3,
            "visa_exempt_nationalities": ["US", "GB"],
        }

    def test_unknown_country_code_falls_back_to_code(self):
        reqs = _make_requirements(country_code="XA")

        doc = _build_document("XA", reqs)

        assert doc["country_code"] == "XA"
        assert doc["country_name"] == "XA"


class TestBuildDocumentOptionalFields:
    """_build_document includes optional metadata fields only when present."""

    def test_includes_embassy_url_when_present(self):
        reqs = _make_requirements(embassy_url="https://embassy.example.com")

        doc = _build_document("XA", reqs)

        assert doc["embassy_url"] == "https://embassy.example.com"
        assert "evisa_portal_url" not in doc
        assert "estimated_processing_days" not in doc
        assert "entry_form_url" not in doc

    def test_omits_embassy_url_when_empty_string(self):
        reqs = _make_requirements(embassy_url="")

        doc = _build_document("XA", reqs)

        assert "embassy_url" not in doc

    def test_includes_evisa_portal_url_when_present(self):
        reqs = _make_requirements(evisa_portal_url="https://evisa.example.com")

        doc = _build_document("XA", reqs)

        assert doc["evisa_portal_url"] == "https://evisa.example.com"
        assert "embassy_url" not in doc

    def test_includes_estimated_processing_days_when_present(self):
        reqs = _make_requirements(estimated_processing_days=14)

        doc = _build_document("XA", reqs)

        assert doc["estimated_processing_days"] == 14

    def test_includes_estimated_processing_days_when_zero(self):
        reqs = _make_requirements(estimated_processing_days=0)

        doc = _build_document("XA", reqs)

        assert doc["estimated_processing_days"] == 0

    def test_includes_entry_form_url_when_present(self):
        reqs = _make_requirements(entry_form_url="https://entry.example.com")

        doc = _build_document("XA", reqs)

        assert doc["entry_form_url"] == "https://entry.example.com"

    def test_includes_all_optional_fields_together(self):
        reqs = _make_requirements(
            country_code="JP",
            embassy_url="https://embassy.jp.example.com",
            evisa_portal_url="https://evisa.jp.example.com",
            estimated_processing_days=5,
            entry_form_url="https://vjw.jp.example.com",
        )

        doc = _build_document("JP", reqs)

        assert doc["country_name"] == "Japan"
        assert doc["embassy_url"] == "https://embassy.jp.example.com"
        assert doc["evisa_portal_url"] == "https://evisa.jp.example.com"
        assert doc["estimated_processing_days"] == 5
        assert doc["entry_form_url"] == "https://vjw.jp.example.com"


class TestHandlerSyncToS3:
    """handler uploads JSON documents for all COUNTRY_REQUIREMENTS entries to S3."""

    def test_syncs_all_countries_and_returns_count(self, s3_client):
        custom_reqs = {
            "DE": _make_requirements(
                country_code="DE",
                passport_validity_months=3,
                embassy_url="https://germany.example.com",
            ),
            "XA": _make_requirements(
                country_code="XA",
                requires_visa=False,
                transit_visa_required=True,
                estimated_processing_days=10,
            ),
        }
        orig_reqs = sync_mod.COUNTRY_REQUIREMENTS
        sync_mod.COUNTRY_REQUIREMENTS = custom_reqs
        try:
            response = handler({}, None)
        finally:
            sync_mod.COUNTRY_REQUIREMENTS = orig_reqs

        assert response == {
            "statusCode": 200,
            "body": {"documents_synced": 2},
        }

        de_obj = s3_client.get_object(
            Bucket=sync_mod.KNOWLEDGE_BASE_BUCKET,
            Key=f"{sync_mod.S3_PREFIX}/DE.json",
        )
        assert de_obj["ContentType"] == "application/json"
        de_doc = json.loads(de_obj["Body"].read().decode("utf-8"))
        assert de_doc["country_code"] == "DE"
        assert de_doc["country_name"] == "Germany"
        assert de_doc["embassy_url"] == "https://germany.example.com"

        xa_obj = s3_client.get_object(
            Bucket=sync_mod.KNOWLEDGE_BASE_BUCKET,
            Key=f"{sync_mod.S3_PREFIX}/XA.json",
        )
        assert xa_obj["ContentType"] == "application/json"
        xa_doc = json.loads(xa_obj["Body"].read().decode("utf-8"))
        assert xa_doc["country_code"] == "XA"
        assert xa_doc["country_name"] == "XA"
        assert xa_doc["visa_required"] is False
        assert xa_doc["transit_visa_required"] is True
        assert xa_doc["estimated_processing_days"] == 10

    def test_empty_country_requirements_syncs_zero_documents(self, s3_client):
        orig_reqs = sync_mod.COUNTRY_REQUIREMENTS
        sync_mod.COUNTRY_REQUIREMENTS = {}
        try:
            response = handler({}, None)
        finally:
            sync_mod.COUNTRY_REQUIREMENTS = orig_reqs

        assert response == {
            "statusCode": 200,
            "body": {"documents_synced": 0},
        }
        listed = s3_client.list_objects_v2(Bucket=sync_mod.KNOWLEDGE_BASE_BUCKET)
        assert listed.get("KeyCount", 0) == 0

    def test_overwrites_existing_document_on_resync(self, s3_client):
        orig_reqs = sync_mod.COUNTRY_REQUIREMENTS
        try:
            sync_mod.COUNTRY_REQUIREMENTS = {
                "XA": _make_requirements(passport_validity_months=3),
            }
            handler({}, None)

            sync_mod.COUNTRY_REQUIREMENTS = {
                "XA": _make_requirements(passport_validity_months=6),
            }
            response = handler({}, None)
        finally:
            sync_mod.COUNTRY_REQUIREMENTS = orig_reqs

        assert response["body"]["documents_synced"] == 1
        obj = s3_client.get_object(
            Bucket=sync_mod.KNOWLEDGE_BASE_BUCKET,
            Key=f"{sync_mod.S3_PREFIX}/XA.json",
        )
        doc = json.loads(obj["Body"].read().decode("utf-8"))
        assert doc["passport_validity_months"] == 6

    def test_syncs_production_country_requirements(self, s3_client):
        expected_count = len(sync_mod.COUNTRY_REQUIREMENTS)

        response = handler({}, None)

        assert response == {
            "statusCode": 200,
            "body": {"documents_synced": expected_count},
        }
        listed = s3_client.list_objects_v2(
            Bucket=sync_mod.KNOWLEDGE_BASE_BUCKET,
            Prefix=f"{sync_mod.S3_PREFIX}/",
        )
        assert listed["KeyCount"] == expected_count
