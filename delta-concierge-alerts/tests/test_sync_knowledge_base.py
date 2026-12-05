"""Unit tests for the Bedrock Knowledge Base S3 sync handler."""

from contextlib import contextmanager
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
    """Expose the mocked S3 client created by _mock_s3."""
    return _mock_s3


def _make_requirements(**overrides) -> TravelDocRequirements:
    """Build a TravelDocRequirements instance with sensible defaults."""
    defaults = {
        "country_code": "DE",
        "requires_visa": True,
        "transit_visa_required": False,
        "passport_validity_months": 3,
        "visa_exempt_nationalities": ["US", "GB", "CA"],
        "embassy_url": None,
        "evisa_portal_url": None,
        "estimated_processing_days": None,
        "entry_form_url": None,
    }
    defaults.update(overrides)
    return TravelDocRequirements(**defaults)


@contextmanager
def _swap_country_requirements(requirements: dict[str, TravelDocRequirements]):
    """Temporarily replace sync_mod.COUNTRY_REQUIREMENTS with isolated test data."""
    orig_requirements = sync_mod.COUNTRY_REQUIREMENTS
    sync_mod.COUNTRY_REQUIREMENTS = requirements
    try:
        yield
    finally:
        sync_mod.COUNTRY_REQUIREMENTS = orig_requirements


class TestSyncToS3:
    """Handler uploads one JSON document per country to S3 and reports the count."""

    def test_uploads_each_country_document_and_returns_count(self, s3_client):
        reqs = {
            "XA": _make_requirements(
                country_code="XA",
                requires_visa=True,
                transit_visa_required=False,
                passport_validity_months=3,
                visa_exempt_nationalities=["US"],
            ),
            "XB": _make_requirements(
                country_code="XB",
                requires_visa=False,
                transit_visa_required=True,
                passport_validity_months=6,
                visa_exempt_nationalities=[],
                embassy_url="https://embassy.xb.example",
            ),
        }

        with _swap_country_requirements(reqs):
            response = handler({}, None)

        assert response == {"statusCode": 200, "body": {"documents_synced": 2}}

        obj_xa = s3_client.get_object(
            Bucket=sync_mod.KNOWLEDGE_BASE_BUCKET,
            Key=f"{sync_mod.S3_PREFIX}/XA.json",
        )
        assert obj_xa["ContentType"] == "application/json"
        doc_xa = json.loads(obj_xa["Body"].read().decode("utf-8"))
        assert doc_xa == {
            "country_code": "XA",
            "country_name": "XA",
            "visa_required": True,
            "transit_visa_required": False,
            "passport_validity_months": 3,
            "visa_exempt_nationalities": ["US"],
        }

        obj_xb = s3_client.get_object(
            Bucket=sync_mod.KNOWLEDGE_BASE_BUCKET,
            Key=f"{sync_mod.S3_PREFIX}/XB.json",
        )
        assert obj_xb["ContentType"] == "application/json"
        doc_xb = json.loads(obj_xb["Body"].read().decode("utf-8"))
        assert doc_xb["embassy_url"] == "https://embassy.xb.example"
        assert doc_xb["transit_visa_required"] is True

    def test_empty_requirements_syncs_zero_documents(self, s3_client):
        with _swap_country_requirements({}):
            response = handler({}, None)

        assert response == {"statusCode": 200, "body": {"documents_synced": 0}}
        listed = s3_client.list_objects_v2(Bucket=sync_mod.KNOWLEDGE_BASE_BUCKET)
        assert listed.get("Contents", []) == []

    def test_overwrites_existing_document_on_resync(self, s3_client):
        initial = {"XA": _make_requirements(country_code="XA", passport_validity_months=3)}
        updated = {"XA": _make_requirements(country_code="XA", passport_validity_months=6)}

        with _swap_country_requirements(initial):
            handler({}, None)
        with _swap_country_requirements(updated):
            response = handler({}, None)

        assert response["body"]["documents_synced"] == 1
        obj = s3_client.get_object(
            Bucket=sync_mod.KNOWLEDGE_BASE_BUCKET,
            Key=f"{sync_mod.S3_PREFIX}/XA.json",
        )
        doc = json.loads(obj["Body"].read().decode("utf-8"))
        assert doc["passport_validity_months"] == 6

    def test_syncs_default_country_requirements_end_to_end(self, s3_client):
        expected_count = len(sync_mod.COUNTRY_REQUIREMENTS)

        response = handler({}, None)

        assert response == {"statusCode": 200, "body": {"documents_synced": expected_count}}
        first_code = next(iter(sync_mod.COUNTRY_REQUIREMENTS))
        obj = s3_client.get_object(
            Bucket=sync_mod.KNOWLEDGE_BASE_BUCKET,
            Key=f"{sync_mod.S3_PREFIX}/{first_code}.json",
        )
        doc = json.loads(obj["Body"].read().decode("utf-8"))
        assert doc["country_code"] == first_code


class TestDocumentStructure:
    """_build_document maps required fields and resolves country display names."""

    def test_required_fields_populated_for_known_country(self):
        reqs = _make_requirements(country_code="DE")

        doc = _build_document("DE", reqs)

        assert doc == {
            "country_code": "DE",
            "country_name": "Germany",
            "visa_required": True,
            "transit_visa_required": False,
            "passport_validity_months": 3,
            "visa_exempt_nationalities": ["US", "GB", "CA"],
        }

    def test_unknown_country_code_falls_back_to_code(self):
        reqs = _make_requirements(country_code="ZZ")

        doc = _build_document("ZZ", reqs)

        assert doc["country_code"] == "ZZ"
        assert doc["country_name"] == "ZZ"


class TestOptionalDocumentFields:
    """Optional requirement fields are included only when present."""

    def test_includes_embassy_url_when_set(self):
        reqs = _make_requirements(embassy_url="https://embassy.de.example")

        doc = _build_document("DE", reqs)

        assert doc["embassy_url"] == "https://embassy.de.example"
        assert "evisa_portal_url" not in doc
        assert "estimated_processing_days" not in doc
        assert "entry_form_url" not in doc

    def test_includes_evisa_portal_url_when_set(self):
        reqs = _make_requirements(evisa_portal_url="https://evisa.de.example")

        doc = _build_document("DE", reqs)

        assert doc["evisa_portal_url"] == "https://evisa.de.example"
        assert "embassy_url" not in doc
        assert "estimated_processing_days" not in doc
        assert "entry_form_url" not in doc

    def test_includes_estimated_processing_days_when_set(self):
        reqs = _make_requirements(estimated_processing_days=14)

        doc = _build_document("DE", reqs)

        assert doc["estimated_processing_days"] == 14
        assert "embassy_url" not in doc
        assert "evisa_portal_url" not in doc
        assert "entry_form_url" not in doc

    def test_includes_zero_estimated_processing_days(self):
        reqs = _make_requirements(estimated_processing_days=0)

        doc = _build_document("DE", reqs)

        assert doc["estimated_processing_days"] == 0

    def test_includes_entry_form_url_when_set(self):
        reqs = _make_requirements(entry_form_url="https://entry.de.example")

        doc = _build_document("DE", reqs)

        assert doc["entry_form_url"] == "https://entry.de.example"
        assert "embassy_url" not in doc
        assert "evisa_portal_url" not in doc
        assert "estimated_processing_days" not in doc

    def test_omits_empty_string_optional_urls(self):
        reqs = _make_requirements(
            embassy_url="",
            evisa_portal_url="",
            entry_form_url="",
        )

        doc = _build_document("DE", reqs)

        assert "embassy_url" not in doc
        assert "evisa_portal_url" not in doc
        assert "entry_form_url" not in doc

    def test_includes_all_optional_fields_together(self):
        reqs = _make_requirements(
            embassy_url="https://embassy.de.example",
            evisa_portal_url="https://evisa.de.example",
            estimated_processing_days=5,
            entry_form_url="https://entry.de.example",
        )

        doc = _build_document("DE", reqs)

        assert doc["embassy_url"] == "https://embassy.de.example"
        assert doc["evisa_portal_url"] == "https://evisa.de.example"
        assert doc["estimated_processing_days"] == 5
        assert doc["entry_form_url"] == "https://entry.de.example"
