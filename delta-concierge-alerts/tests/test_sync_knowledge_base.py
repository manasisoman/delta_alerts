"""Tests for the Knowledge Base S3 sync Lambda handler."""

import json

import boto3
import moto
import pytest

import src.handlers.sync_knowledge_base as sync_kb_mod
from src.data.country_requirements import COUNTRY_REQUIREMENTS
from src.handlers.sync_knowledge_base import _build_document, handler
from src.models.types import TravelDocRequirements


# ------------------------------------------------------------------
# Fixtures & Helpers
# ------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_aws():
    """Activate moto S3 mock and create the knowledge base bucket for every test."""
    with moto.mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=sync_kb_mod.KNOWLEDGE_BASE_BUCKET)

        orig_s3_client = sync_kb_mod.s3_client
        sync_kb_mod.s3_client = s3

        try:
            yield s3
        finally:
            sync_kb_mod.s3_client = orig_s3_client


@pytest.fixture
def s3_client(_mock_aws):
    """Expose the mocked S3 client."""
    return _mock_aws


def _make_requirements(**overrides) -> TravelDocRequirements:
    """Build a TravelDocRequirements instance with sensible defaults."""
    defaults = {
        "country_code": "DE",
        "requires_visa": True,
        "transit_visa_required": False,
        "passport_validity_months": 3,
        "visa_exempt_nationalities": ["US", "GB"],
        "embassy_url": None,
        "evisa_portal_url": None,
        "estimated_processing_days": None,
        "entry_form_url": None,
    }
    defaults.update(overrides)
    return TravelDocRequirements(**defaults)


# ------------------------------------------------------------------
# Document Construction Tests
# ------------------------------------------------------------------


class TestBuildDocumentRequiredFields:
    """Required fields and country name resolution in _build_document."""

    def test_builds_required_fields_with_known_country_name(self):
        """Known country code resolves to full name and includes all required fields."""
        reqs = _make_requirements(country_code="DE")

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
        """Unmapped country code falls back to the code itself as country_name."""
        reqs = _make_requirements(country_code="XX")

        doc = _build_document("XX", reqs)

        assert doc["country_code"] == "XX"
        assert doc["country_name"] == "XX"


class TestBuildDocumentOptionalFields:
    """Optional fields are included only when present on TravelDocRequirements."""

    def test_includes_embassy_url_when_set(self):
        """Non-empty embassy_url is added to the document."""
        reqs = _make_requirements(embassy_url="https://embassy.example.com")

        doc = _build_document("DE", reqs)

        assert doc["embassy_url"] == "https://embassy.example.com"

    def test_includes_evisa_portal_url_when_set(self):
        """Non-empty evisa_portal_url is added to the document."""
        reqs = _make_requirements(evisa_portal_url="https://evisa.example.com")

        doc = _build_document("DE", reqs)

        assert doc["evisa_portal_url"] == "https://evisa.example.com"

    def test_includes_estimated_processing_days_when_set(self):
        """Non-None estimated_processing_days is added to the document."""
        reqs = _make_requirements(estimated_processing_days=14)

        doc = _build_document("DE", reqs)

        assert doc["estimated_processing_days"] == 14

    def test_includes_zero_estimated_processing_days(self):
        """Zero estimated_processing_days is preserved since it is not None."""
        reqs = _make_requirements(estimated_processing_days=0)

        doc = _build_document("DE", reqs)

        assert doc["estimated_processing_days"] == 0

    def test_includes_entry_form_url_when_set(self):
        """Non-empty entry_form_url is added to the document."""
        reqs = _make_requirements(entry_form_url="https://entry.example.com")

        doc = _build_document("DE", reqs)

        assert doc["entry_form_url"] == "https://entry.example.com"

    def test_omits_optional_fields_when_unset(self):
        """Optional keys are excluded when their values are None or empty."""
        reqs = _make_requirements(
            embassy_url="",
            evisa_portal_url="",
            estimated_processing_days=None,
            entry_form_url="",
        )

        doc = _build_document("DE", reqs)

        assert "embassy_url" not in doc
        assert "evisa_portal_url" not in doc
        assert "estimated_processing_days" not in doc
        assert "entry_form_url" not in doc


# ------------------------------------------------------------------
# Handler End-to-End S3 Sync Tests
# ------------------------------------------------------------------


class TestHandlerSyncToS3:
    """End-to-end S3 upload behavior of the sync_knowledge_base handler."""

    def test_syncs_all_country_requirements_to_s3(self, s3_client):
        """Every entry in COUNTRY_REQUIREMENTS is uploaded as JSON under S3_PREFIX."""
        response = handler({}, None)

        assert response == {
            "statusCode": 200,
            "body": {"documents_synced": len(COUNTRY_REQUIREMENTS)},
        }

        listed = s3_client.list_objects_v2(
            Bucket=sync_kb_mod.KNOWLEDGE_BASE_BUCKET,
            Prefix=f"{sync_kb_mod.S3_PREFIX}/",
        )
        uploaded_keys = {obj["Key"] for obj in listed.get("Contents", [])}
        expected_keys = {
            f"{sync_kb_mod.S3_PREFIX}/{code}.json" for code in COUNTRY_REQUIREMENTS
        }
        assert uploaded_keys == expected_keys

        sample_obj = s3_client.get_object(
            Bucket=sync_kb_mod.KNOWLEDGE_BASE_BUCKET,
            Key=f"{sync_kb_mod.S3_PREFIX}/DE.json",
        )
        assert sample_obj["ContentType"] == "application/json"
        parsed = json.loads(sample_obj["Body"].read().decode("utf-8"))
        assert parsed["country_code"] == "DE"
        assert parsed["country_name"] == "Germany"

    def test_uploads_optional_fields_in_s3_document(self, s3_client):
        """Uploaded JSON preserves all optional fields when populated."""
        custom_reqs = {
            "IN": _make_requirements(
                country_code="IN",
                requires_visa=True,
                transit_visa_required=False,
                passport_validity_months=6,
                visa_exempt_nationalities=[],
                embassy_url="https://embassy.in.example.com",
                evisa_portal_url="https://evisa.in.example.com",
                estimated_processing_days=5,
                entry_form_url="https://entry.in.example.com",
            )
        }
        orig_reqs = sync_kb_mod.COUNTRY_REQUIREMENTS
        sync_kb_mod.COUNTRY_REQUIREMENTS = custom_reqs

        try:
            response = handler({}, None)
        finally:
            sync_kb_mod.COUNTRY_REQUIREMENTS = orig_reqs

        assert response == {
            "statusCode": 200,
            "body": {"documents_synced": 1},
        }
        obj = s3_client.get_object(
            Bucket=sync_kb_mod.KNOWLEDGE_BASE_BUCKET,
            Key=f"{sync_kb_mod.S3_PREFIX}/IN.json",
        )
        parsed = json.loads(obj["Body"].read().decode("utf-8"))
        assert parsed == {
            "country_code": "IN",
            "country_name": "India",
            "visa_required": True,
            "transit_visa_required": False,
            "passport_validity_months": 6,
            "visa_exempt_nationalities": [],
            "embassy_url": "https://embassy.in.example.com",
            "evisa_portal_url": "https://evisa.in.example.com",
            "estimated_processing_days": 5,
            "entry_form_url": "https://entry.in.example.com",
        }

    def test_empty_country_requirements_syncs_zero_documents(self, s3_client):
        """Empty COUNTRY_REQUIREMENTS returns 200 with zero documents synced."""
        orig_reqs = sync_kb_mod.COUNTRY_REQUIREMENTS
        sync_kb_mod.COUNTRY_REQUIREMENTS = {}

        try:
            response = handler({}, None)
        finally:
            sync_kb_mod.COUNTRY_REQUIREMENTS = orig_reqs

        assert response == {
            "statusCode": 200,
            "body": {"documents_synced": 0},
        }
        listed = s3_client.list_objects_v2(
            Bucket=sync_kb_mod.KNOWLEDGE_BASE_BUCKET,
            Prefix=f"{sync_kb_mod.S3_PREFIX}/",
        )
        assert listed.get("KeyCount", 0) == 0

    def test_ignores_event_and_context_payloads(self, s3_client):
        """Arbitrary event and context inputs do not affect sync execution."""
        custom_reqs = {"JP": _make_requirements(country_code="JP")}
        orig_reqs = sync_kb_mod.COUNTRY_REQUIREMENTS
        sync_kb_mod.COUNTRY_REQUIREMENTS = custom_reqs

        try:
            response = handler({"source": "aws.events", "detail": {}}, object())
        finally:
            sync_kb_mod.COUNTRY_REQUIREMENTS = orig_reqs

        assert response == {
            "statusCode": 200,
            "body": {"documents_synced": 1},
        }
