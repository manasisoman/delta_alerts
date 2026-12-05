"""Critical-path tests for the Lambda handler end-to-end flow."""

import json
from datetime import date, datetime, timedelta

import boto3
import moto
import pytest
from moto.core import DEFAULT_ACCOUNT_ID
from moto.sns.models import sns_backends

import src.handlers.group_lambda_handler as group_mod
import src.services.alert_store as alert_store_mod
import src.services.notification_service as notif_mod
from src.handlers.lambda_handler import _compute_ttl, evaluate_itinerary, handler
from tests.conftest import make_itinerary, make_segment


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
    """Build a raw event segment dict with far-future dates."""
    seg = {
        "flight_number": "DL300",
        "origin": "ATL",
        "destination": destination,
        "departure_date": "2031-03-01",
        "arrival_date": "2031-03-02",
        "is_layover": False,
    }
    seg.update(overrides)
    return seg


def _override_event(endpoint_arn: str, overrides: dict, **profile_overrides) -> dict:
    """Event travelling to made-up country XA with a long-valid passport."""
    profile_overrides.setdefault("passport_expiry", "2040-01-01")
    event = _base_event(endpoint_arn, **profile_overrides)
    event["itinerary"]["segments"] = [_segment()]
    event["requirements_override"] = overrides
    return event


def _sns_messages(endpoint_arn: str) -> list[dict]:
    """Return decoded SNS messages published to a moto platform endpoint."""
    endpoint = sns_backends[DEFAULT_ACCOUNT_ID]["us-east-1"].platform_endpoints[endpoint_arn]
    return [json.loads(m) for m in endpoint.messages.values()]


class TestGroupDelegation:
    """Events containing a ``travelers`` key are delegated to the group handler."""

    def test_travelers_key_routes_to_group_handler(self, endpoint_arn):
        calls = []
        sentinel = {"statusCode": 200, "body": {"group": True}}

        def _fake_group_handler(event, context):
            calls.append((event, context))
            return sentinel

        event = {"travelers": [], "segments": []}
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

    def test_event_without_travelers_uses_single_flow(self, endpoint_arn):
        def _fail(event, context):
            raise AssertionError("group handler should not be called")

        event = _override_event(endpoint_arn, {"XA": {"requires_visa": False}})
        original = group_mod.group_handler
        group_mod.group_handler = _fail
        try:
            response = handler(event, None)
        finally:
            group_mod.group_handler = original

        assert response["statusCode"] == 200
        assert response["body"]["alerts_sent"] == 0


class TestRequirementsOverride:
    """``requirements_override`` entries replace or extend the default country rules."""

    def test_override_requiring_visa_triggers_visa_alert(self, endpoint_arn):
        event = _override_event(endpoint_arn, {"XA": {"requires_visa": True}})

        response = handler(event, None)

        body = response["body"]
        assert body["visa_status"] == "CRITICAL"
        assert body["passport_status"] == "OK"
        assert body["alerts_sent"] == 1
        items = alert_store_mod.table.scan()["Items"]
        assert [i["reasons"] for i in items] == [["No visa on file for XA"]]

    def test_override_visa_exempt_nationality_suppresses_alert(self, endpoint_arn):
        event = _override_event(
            endpoint_arn, {"XA": {"requires_visa": True, "visa_exempt_nationalities": ["IN"]}}
        )

        response = handler(event, None)

        assert response["body"]["visa_status"] == "OK"
        assert response["body"]["alerts_sent"] == 0

    def test_override_not_requiring_visa_suppresses_alert(self, endpoint_arn):
        event = _override_event(endpoint_arn, {"XA": {"requires_visa": False}})

        response = handler(event, None)

        assert response["body"]["visa_status"] == "OK"
        assert response["body"]["alerts_sent"] == 0

    def test_override_replaces_default_country_entry(self, endpoint_arn):
        event = _override_event(endpoint_arn, {"CN": {"requires_visa": False}})
        event["itinerary"]["segments"] = [_segment("CN")]

        response = handler(event, None)

        assert response["body"]["visa_status"] == "OK"
        assert response["body"]["alerts_sent"] == 0

    def test_empty_override_defaults_require_visa_and_six_months(self, endpoint_arn):
        event = _override_event(endpoint_arn, {"XB": {}}, passport_expiry="2031-06-01")
        event["itinerary"]["segments"] = [_segment("XB")]

        response = handler(event, None)

        body = response["body"]
        assert body["passport_status"] == "CRITICAL"
        assert body["visa_status"] == "CRITICAL"
        reasons = {i["alert_type"]: i["reasons"] for i in alert_store_mod.table.scan()["Items"]}
        assert reasons["PASSPORT"] == [
            "Passport does not meet XB's 6-month validity requirement for DL300"
        ]
        assert reasons["VISA"] == ["No visa on file for XB"]

    def test_override_shorter_validity_window_accepts_passport(self, endpoint_arn):
        event = _override_event(
            endpoint_arn,
            {"XA": {"requires_visa": False, "passport_validity_months": 3}},
            passport_expiry="2031-07-01",
        )

        response = handler(event, None)

        assert response["body"]["passport_status"] == "INFO"
        assert response["body"]["alerts_sent"] == 1

    def test_layover_without_transit_visa_requirement_skipped(self, endpoint_arn):
        event = _override_event(
            endpoint_arn, {"XA": {"requires_visa": True, "transit_visa_required": False}}
        )
        event["itinerary"]["segments"] = [_segment(is_layover=True)]

        response = handler(event, None)

        assert response["body"]["visa_status"] == "OK"
        assert response["body"]["alerts_sent"] == 0

    def test_layover_with_transit_visa_requirement_alerts(self, endpoint_arn):
        event = _override_event(
            endpoint_arn, {"XA": {"requires_visa": True, "transit_visa_required": True}}
        )
        event["itinerary"]["segments"] = [_segment(is_layover=True)]

        response = handler(event, None)

        assert response["body"]["visa_status"] == "CRITICAL"


class TestVisaRecordParsing:
    """Visa records in the event profile are parsed and used by the visa evaluator."""

    def test_valid_visa_record_clears_visa_alert(self, endpoint_arn):
        visa = {
            "country_code": "XA",
            "visa_type": "TOURIST",
            "issue_date": "2030-01-01",
            "expiry_date": "2035-01-01",
            "visa_number": "V123",
        }
        event = _override_event(endpoint_arn, {"XA": {"requires_visa": True}}, visa_records=[visa])

        response = handler(event, None)

        assert response["body"]["visa_status"] == "OK"
        assert response["body"]["alerts_sent"] == 0

    def test_expired_visa_record_triggers_critical(self, endpoint_arn):
        visa = {
            "country_code": "XA",
            "visa_type": "TOURIST",
            "issue_date": "2018-01-01",
            "expiry_date": "2020-01-01",
            "visa_number": "V123",
        }
        event = _override_event(endpoint_arn, {"XA": {"requires_visa": True}}, visa_records=[visa])

        response = handler(event, None)

        assert response["body"]["visa_status"] == "CRITICAL"
        items = alert_store_mod.table.scan()["Items"]
        assert items[0]["reasons"] == ["Visa for XA has expired"]


class TestAlertPersistenceAndNotification:
    """Each actionable evaluation persists one alert and sends one push notification."""

    def test_passport_and_visa_alerts_both_persisted_and_pushed(self, endpoint_arn):
        event = _override_event(
            endpoint_arn, {"XA": {"requires_visa": True}}, passport_expiry="2031-01-01"
        )

        response = handler(event, None)

        assert response["body"] == {
            "alerts_sent": 2,
            "passport_status": "CRITICAL",
            "visa_status": "CRITICAL",
        }
        items = alert_store_mod.table.scan()["Items"]
        assert sorted(i["alert_type"] for i in items) == ["PASSPORT", "VISA"]
        for item in items:
            assert item["skymiles_number"] == "1234567890"
            assert item["itinerary_ref"] == "DL-TEST"
            assert item["status"] == "ACTIVE"
            assert item["severity"] == "CRITICAL"

        messages = _sns_messages(endpoint_arn)
        titles = sorted(json.loads(m["GCM"])["notification"]["title"] for m in messages)
        assert titles == [
            "Delta Concierge — Passport Alert",
            "Delta Concierge — Visa Alert",
        ]
        data = [json.loads(m["GCM"])["data"] for m in messages]
        assert all(d["confirmation_number"] == "DL-TEST" for d in data)
        assert all(d["severity"] == "CRITICAL" for d in data)

    def test_notification_body_joins_reasons(self, endpoint_arn):
        event = _override_event(endpoint_arn, {"XA": {"requires_visa": True}})
        event["itinerary"]["segments"] = [
            _segment(),
            _segment(flight_number="DL301", departure_date="2031-04-01", arrival_date="2031-04-02"),
        ]
        event["requirements_override"]["XC"] = {"requires_visa": True}
        event["itinerary"]["segments"][1]["destination"] = "XC"

        handler(event, None)

        messages = _sns_messages(endpoint_arn)
        assert [m["default"] for m in messages] == [
            "No visa on file for XA; No visa on file for XC"
        ]

    def test_no_notification_when_no_alerts(self, endpoint_arn):
        event = _override_event(endpoint_arn, {"XA": {"requires_visa": False}})

        handler(event, None)

        assert _sns_messages(endpoint_arn) == []
        assert alert_store_mod.table.scan()["Items"] == []

    def test_alert_ttl_is_thirty_days_after_last_arrival(self, endpoint_arn):
        event = _override_event(endpoint_arn, {"XA": {"requires_visa": True}})
        event["itinerary"]["segments"] = [
            _segment(arrival_date="2031-03-02"),
            _segment(departure_date="2031-03-10", arrival_date="2031-03-11"),
        ]

        handler(event, None)

        expected = int(datetime(2031, 4, 10).timestamp())
        items = alert_store_mod.table.scan()["Items"]
        assert [int(i["ttl"]) for i in items] == [expected]


class TestComputeTtl:
    """TTL is 30 days after the latest arrival, or after today with no segments."""

    def test_uses_latest_arrival_across_segments(self):
        itinerary = make_itinerary(
            make_segment(departure=date(2031, 5, 1), arrival=date(2031, 5, 20)),
            make_segment(departure=date(2031, 5, 2), arrival=date(2031, 5, 3)),
        )

        ttl = _compute_ttl(itinerary)

        assert ttl == int(datetime(2031, 6, 19).timestamp())

    def test_empty_itinerary_falls_back_to_today(self):
        itinerary = make_itinerary()

        ttl = _compute_ttl(itinerary)

        expected = datetime.combine(date.today(), datetime.min.time()) + timedelta(days=30)
        assert ttl == int(expected.timestamp())


class TestEvaluateItinerary:
    """``evaluate_itinerary`` is a thin wrapper that returns the handler response."""

    def test_returns_same_response_as_handler(self, endpoint_arn):
        event = _override_event(endpoint_arn, {"XA": {"requires_visa": True}})

        response = evaluate_itinerary(event)

        assert response == {
            "statusCode": 200,
            "body": {"alerts_sent": 1, "passport_status": "OK", "visa_status": "CRITICAL"},
        }
