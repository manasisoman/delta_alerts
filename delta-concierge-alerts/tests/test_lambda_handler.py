"""Critical-path tests for the Lambda handler end-to-end flow."""

from datetime import datetime

import boto3
import moto
import pytest
from moto.core import DEFAULT_ACCOUNT_ID
from moto.sns.models import sns_backends

import src.services.alert_store as alert_store_mod
import src.handlers.group_lambda_handler as group_mod
import src.services.notification_service as notif_mod
from src.handlers.lambda_handler import evaluate_itinerary, handler


@pytest.fixture(autouse=True)
def _mock_aws():
    """Activate moto mocks and set up DynamoDB table + SNS endpoint for every test."""
    with moto.mock_aws():
        # DynamoDB
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        ddb.create_table(
            TableName="ConciergeAlerts",
            KeySchema=[
                {"AttributeName": "skymiles_number", "KeyType": "HASH"},
                {"AttributeName": "alert_id", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "skymiles_number", "AttributeType": "S"},
                {"AttributeName": "alert_id", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # SNS
        sns = boto3.client("sns", region_name="us-east-1")
        app_arn = sns.create_platform_application(
            Name="TestApp", Platform="GCM",
            Attributes={"PlatformCredential": "fake"},
        )["PlatformApplicationArn"]
        endpoint_arn = sns.create_platform_endpoint(
            PlatformApplicationArn=app_arn, Token="fake-token",
        )["EndpointArn"]

        # Save original module-level boto3 clients
        orig_dynamodb = alert_store_mod.dynamodb
        orig_table = alert_store_mod.table
        orig_sns_client = notif_mod.sns_client

        # Patch module-level boto3 clients to use the moto context
        alert_store_mod.dynamodb = ddb
        alert_store_mod.table = ddb.Table("ConciergeAlerts")
        notif_mod.sns_client = sns

        try:
            yield endpoint_arn
        finally:
            # Restore original clients so other test modules aren't affected
            alert_store_mod.dynamodb = orig_dynamodb
            alert_store_mod.table = orig_table
            notif_mod.sns_client = orig_sns_client


@pytest.fixture
def endpoint_arn(_mock_aws):
    """Expose the moto SNS endpoint ARN created by _mock_aws."""
    return _mock_aws


def _base_event(endpoint_arn: str, **overrides) -> dict:
    """Build a valid Lambda event with optional field overrides."""
    event = {
        "profile": {
            "skymiles_number": "1234567890",
            "first_name": "Test",
            "last_name": "User",
            "nationality": "IN",
            "passport_number": "P999999",
            "passport_expiry": "2030-01-01",
            "endpoint_arn": endpoint_arn,
            "visa_records": [],
        },
        "itinerary": {
            "confirmation_number": "DL-TEST",
            "segments": [
                {
                    "flight_number": "DL100",
                    "origin": "JFK",
                    "destination": "CN",
                    "departure_date": "2026-09-15",
                    "arrival_date": "2026-09-16",
                    "is_layover": False,
                }
            ],
        },
        "requirements_override": None,
    }
    for key, val in overrides.items():
        if key in event["profile"]:
            event["profile"][key] = val
    return event


class TestHandlerEndToEnd:
    """Full round-trip: event → evaluations → DynamoDB + SNS → response."""

    def test_alerts_persisted_and_response_shape(self, endpoint_arn):
        """Missing visa for CN should persist alert and return CRITICAL."""
        event = _base_event(endpoint_arn)
        response = handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["visa_status"] == "CRITICAL"
        assert body["alerts_sent"] >= 1

        # Verify DynamoDB has the record
        items = alert_store_mod.table.scan()["Items"]
        visa_alerts = [i for i in items if i["alert_type"] == "VISA"]
        assert len(visa_alerts) >= 1
        assert "No visa on file for CN" in visa_alerts[0]["reasons"]

    def test_no_alerts_for_clean_traveler(self, endpoint_arn):
        """US national to DE with valid passport → no alerts."""
        event = _base_event(endpoint_arn)
        event["profile"]["nationality"] = "US"
        event["itinerary"]["segments"] = [
            {
                "flight_number": "DL200",
                "origin": "ATL",
                "destination": "DE",
                "departure_date": "2026-09-15",
                "arrival_date": "2026-09-16",
                "is_layover": False,
            }
        ]
        response = handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["passport_status"] == "OK"
        assert body["visa_status"] == "OK"
        assert body["alerts_sent"] == 0

    def test_expired_passport_triggers_critical(self, endpoint_arn):
        """Expired passport should return CRITICAL passport status."""
        event = _base_event(endpoint_arn)
        event["profile"]["passport_expiry"] = "2020-01-01"

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["passport_status"] == "CRITICAL"
        assert response["body"]["alerts_sent"] >= 1

    def test_missing_passport_triggers_critical(self, endpoint_arn):
        """Null passport fields should return CRITICAL passport status."""
        event = _base_event(endpoint_arn)
        event["profile"]["passport_number"] = None
        event["profile"]["passport_expiry"] = None

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["passport_status"] == "CRITICAL"
        assert response["body"]["alerts_sent"] >= 1


def _segment(destination: str = "XA", **overrides) -> dict:
    """Build a far-future flight segment dict with optional field overrides."""
    segment = {
        "flight_number": "DL300",
        "origin": "ATL",
        "destination": destination,
        "departure_date": "2031-01-10",
        "arrival_date": "2031-01-11",
        "is_layover": False,
    }
    segment.update(overrides)
    return segment


def _override_event(endpoint_arn: str, overrides: dict, *segments: dict) -> dict:
    """Build an event that routes to made-up country codes with a requirements override."""
    event = _base_event(endpoint_arn, passport_expiry="2033-01-01")
    event["itinerary"]["segments"] = list(segments) or [_segment()]
    event["requirements_override"] = overrides
    return event


class TestGroupDelegation:
    """Events with a ``travelers`` key are delegated to the group handler untouched."""

    def test_travelers_event_delegates_to_group_handler(self):
        """The group handler receives the event and context and its response is returned."""
        calls = []
        sentinel = {"statusCode": 200, "body": {"delegated": True}}

        def _fake_group_handler(event, context):
            calls.append((event, context))
            return sentinel

        event = {"travelers": [], "segments": [], "confirmation_number": "DL-GRP"}
        context = object()
        original = group_mod.group_handler
        group_mod.group_handler = _fake_group_handler
        try:
            response = handler(event, context)
        finally:
            group_mod.group_handler = original

        assert response is sentinel
        assert calls == [(event, context)]
        assert alert_store_mod.table.scan()["Items"] == []


class TestRequirementsOverride:
    """``requirements_override`` entries replace default country rules for evaluation."""

    def test_override_waives_visa_requirement(self, endpoint_arn):
        """An unknown country defaults to visa-required; overriding requires_visa=False clears it."""
        event = _override_event(endpoint_arn, {"XA": {"requires_visa": False}})

        response = handler(event, None)

        assert response["body"]["visa_status"] == "OK"
        assert response["body"]["alerts_sent"] == 0

    def test_override_with_no_fields_uses_visa_required_default(self, endpoint_arn):
        """An empty override entry falls back to requires_visa=True."""
        event = _override_event(endpoint_arn, {"XA": {}})

        response = handler(event, None)

        assert response["body"]["visa_status"] == "CRITICAL"
        items = alert_store_mod.table.scan()["Items"]
        assert items[0]["reasons"] == ["No visa on file for XA"]

    def test_override_exempt_nationality_skips_visa(self, endpoint_arn):
        """A nationality listed in visa_exempt_nationalities needs no visa."""
        event = _override_event(
            endpoint_arn, {"XA": {"visa_exempt_nationalities": ["IN"]}}
        )

        response = handler(event, None)

        assert response["body"]["visa_status"] == "OK"
        assert response["body"]["alerts_sent"] == 0

    def test_override_shorter_passport_validity_downgrades_to_info(self, endpoint_arn):
        """A 3-month rule met by a passport expiring within 6 months yields INFO, not CRITICAL."""
        event = _override_event(
            endpoint_arn,
            {"XA": {"requires_visa": False, "passport_validity_months": 3}},
        )
        event["profile"]["passport_expiry"] = "2031-05-10"

        response = handler(event, None)

        assert response["body"]["passport_status"] == "INFO"
        assert response["body"]["alerts_sent"] == 1

    def test_override_longer_passport_validity_triggers_critical(self, endpoint_arn):
        """The same passport fails a 6-month rule and is CRITICAL."""
        event = _override_event(
            endpoint_arn,
            {"XB": {"requires_visa": False, "passport_validity_months": 6}},
            _segment("XB"),
        )
        event["profile"]["passport_expiry"] = "2031-05-10"

        response = handler(event, None)

        assert response["body"]["passport_status"] == "CRITICAL"
        items = alert_store_mod.table.scan()["Items"]
        assert items[0]["reasons"] == [
            "Passport does not meet XB's 6-month validity requirement for DL300"
        ]


class TestLayoverTransitVisa:
    """Layovers only need a visa when the country requires a transit visa."""

    def test_layover_without_transit_requirement_has_no_visa_alert(self, endpoint_arn):
        """A layover in a visa country with transit_visa_required=False is skipped."""
        event = _override_event(
            endpoint_arn,
            {"XA": {"transit_visa_required": False}},
            _segment("XA", is_layover=True),
        )

        response = handler(event, None)

        assert response["body"]["visa_status"] == "OK"

    def test_layover_with_transit_requirement_triggers_critical(self, endpoint_arn):
        """A layover in a country requiring a transit visa raises a CRITICAL visa alert."""
        event = _override_event(
            endpoint_arn,
            {"XA": {"transit_visa_required": True}},
            _segment("XA", is_layover=True),
        )

        response = handler(event, None)

        assert response["body"]["visa_status"] == "CRITICAL"


class TestAlertPersistence:
    """Persisted alerts carry the itinerary reference, status, and arrival-based TTL."""

    def test_ttl_is_thirty_days_after_last_arrival(self, endpoint_arn):
        """TTL is derived from the latest arrival across all segments."""
        event = _override_event(
            endpoint_arn,
            {"XA": {}},
            _segment("XA"),
            _segment("XA", flight_number="DL301", departure_date="2031-02-01",
                     arrival_date="2031-02-02"),
        )

        handler(event, None)

        expected_ttl = int(datetime(2031, 3, 4).timestamp())
        item = alert_store_mod.table.scan()["Items"][0]
        assert int(item["ttl"]) == expected_ttl
        assert item["itinerary_ref"] == "DL-TEST"
        assert item["status"] == "ACTIVE"

    def test_both_alerts_send_two_push_notifications(self, endpoint_arn):
        """Passport and visa alerts each produce one push notification."""
        event = _override_event(endpoint_arn, {"XA": {}})
        event["profile"]["passport_expiry"] = "2031-01-01"

        response = handler(event, None)

        assert response["body"]["alerts_sent"] == 2
        backend = sns_backends[DEFAULT_ACCOUNT_ID]["us-east-1"]
        messages = list(backend.platform_endpoints[endpoint_arn].messages.values())
        assert len(messages) == 2


class TestItineraryChange:
    """Re-evaluating a changed itinerary reflects the new destination's rules."""

    def test_changed_destination_triggers_new_visa_alert(self, endpoint_arn):
        """Rerouting from a visa-free country to a visa-required one raises an alert."""
        overrides = {"XA": {"requires_visa": False}, "XC": {"requires_visa": True}}
        original = _override_event(endpoint_arn, overrides, _segment("XA"))
        changed = _override_event(endpoint_arn, overrides, _segment("XC"))

        first = handler(original, None)
        second = handler(changed, None)

        assert first["body"]["visa_status"] == "OK"
        assert second["body"]["visa_status"] == "CRITICAL"
        items = alert_store_mod.table.scan()["Items"]
        assert [i["reasons"] for i in items] == [["No visa on file for XC"]]


class TestEvaluateItinerary:
    """``evaluate_itinerary`` is a thin wrapper returning the handler response."""

    def test_matches_handler_response(self, endpoint_arn):
        """The wrapper returns the same body the handler would."""
        event = _override_event(endpoint_arn, {"XA": {"requires_visa": False}})

        response = evaluate_itinerary(event)

        assert response == {
            "statusCode": 200,
            "body": {"alerts_sent": 0, "passport_status": "OK", "visa_status": "OK"},
        }
