"""Critical-path tests for the Lambda handler end-to-end flow."""

from datetime import date, datetime, timedelta

import boto3
import moto
import pytest

import src.services.alert_store as alert_store_mod
import src.services.notification_service as notif_mod
from src.handlers.lambda_handler import (
    _compute_ttl,
    _parse_itinerary,
    evaluate_itinerary,
    handler,
)
from src.models.types import FlightSegment, Itinerary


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


class TestGroupDelegation:
    """Events containing a `travelers` key delegate to the group handler."""

    def test_delegates_to_group_handler_when_travelers_present(self, endpoint_arn):
        """Group payload routes through group_handler and persists alerts per traveler."""
        event = {
            "confirmation_number": "DL-GRP-1",
            "primary_traveler": "1111111111",
            "segments": [
                {
                    "flight_number": "DL300",
                    "origin": "ATL",
                    "destination": "CN",
                    "departure_date": "2030-06-10",
                    "arrival_date": "2030-06-11",
                    "is_layover": False,
                }
            ],
            "travelers": [
                {
                    "skymiles_number": "1111111111",
                    "first_name": "Alice",
                    "last_name": "Smith",
                    "nationality": "IN",
                    "passport_number": "P100001",
                    "passport_expiry": "2032-01-01",
                    "endpoint_arn": endpoint_arn,
                    "visa_records": [
                        {
                            "country_code": "CN",
                            "visa_type": "TOURIST",
                            "issue_date": "2029-01-01",
                            "expiry_date": "2031-01-01",
                            "visa_number": "V-CN-01",
                        }
                    ],
                },
                {
                    "skymiles_number": "2222222222",
                    "first_name": "Bob",
                    "last_name": "Smith",
                    "nationality": "IN",
                    "passport_number": "P100002",
                    "passport_expiry": "2032-01-01",
                    "endpoint_arn": endpoint_arn,
                    "visa_records": [],
                },
            ],
        }

        response = handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["confirmation_number"] == "DL-GRP-1"
        assert body["group_severity"] == "CRITICAL"
        assert body["total_alerts_sent"] == 1
        assert len(body["traveler_results"]) == 2

        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 1
        assert items[0]["skymiles_number"] == "2222222222"
        assert items[0]["alert_type"] == "VISA"


class TestRequirementsOverride:
    """`requirements_override` merges custom country rules over defaults."""

    def test_override_waives_visa_requirement(self, endpoint_arn):
        """Overriding CN with requires_visa=False suppresses the visa alert."""
        event = _base_event(endpoint_arn, passport_expiry="2032-01-01")
        event["itinerary"]["segments"][0]["departure_date"] = "2030-06-15"
        event["itinerary"]["segments"][0]["arrival_date"] = "2030-06-16"
        event["requirements_override"] = {
            "CN": {
                "country_code": "CN",
                "requires_visa": False,
                "transit_visa_required": False,
                "passport_validity_months": 6,
                "visa_exempt_nationalities": [],
            }
        }

        response = handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["passport_status"] == "OK"
        assert body["visa_status"] == "OK"
        assert body["alerts_sent"] == 0

    def test_override_adds_custom_country_with_defaults(self, endpoint_arn):
        """Omitting optional override keys applies TravelDocRequirements defaults."""
        event = _base_event(endpoint_arn, passport_expiry="2032-01-01")
        event["itinerary"]["segments"] = [
            {
                "flight_number": "DL400",
                "origin": "JFK",
                "destination": "XX",
                "departure_date": "2030-07-01",
                "arrival_date": "2030-07-02",
                "is_layover": False,
            }
        ]
        event["requirements_override"] = {"XX": {}}

        response = handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["passport_status"] == "OK"
        assert body["visa_status"] == "CRITICAL"
        assert body["alerts_sent"] == 1

    def test_override_enforces_transit_visa_on_layover(self, endpoint_arn):
        """Layover country overridden with transit_visa_required=True triggers alert."""
        event = _base_event(
            endpoint_arn,
            nationality="US",
            passport_expiry="2032-01-01",
        )
        event["itinerary"]["segments"] = [
            {
                "flight_number": "DL501",
                "origin": "ATL",
                "destination": "DE",
                "departure_date": "2030-08-01",
                "arrival_date": "2030-08-02",
                "is_layover": True,
            },
            {
                "flight_number": "DL502",
                "origin": "DE",
                "destination": "JP",
                "departure_date": "2030-08-02",
                "arrival_date": "2030-08-03",
                "is_layover": False,
            },
        ]
        event["requirements_override"] = {
            "DE": {
                "requires_visa": True,
                "transit_visa_required": True,
                "passport_validity_months": 3,
                "visa_exempt_nationalities": [],
            }
        }

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["visa_status"] == "CRITICAL"
        assert response["body"]["alerts_sent"] == 1

    def test_empty_override_dict_uses_default_requirements(self, endpoint_arn):
        """An empty requirements_override dict falls back to default country rules."""
        event = _base_event(endpoint_arn, passport_expiry="2032-01-01")
        event["itinerary"]["segments"][0]["departure_date"] = "2030-06-15"
        event["itinerary"]["segments"][0]["arrival_date"] = "2030-06-16"
        event["requirements_override"] = {}

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["visa_status"] == "CRITICAL"
        assert response["body"]["alerts_sent"] == 1


class TestPassportAndVisaLimits:
    """Passport validity windows, valid visas on file, and itinerary changes."""

    def test_valid_visa_on_file_clears_visa_alert(self, endpoint_arn):
        """A valid visa record deserialized from the event prevents a visa alert."""
        event = _base_event(
            endpoint_arn,
            passport_expiry="2032-01-01",
            visa_records=[
                {
                    "country_code": "CN",
                    "visa_type": "TOURIST",
                    "issue_date": "2029-01-01",
                    "expiry_date": "2031-06-01",
                    "visa_number": "V-CN-99",
                }
            ],
        )
        event["itinerary"]["segments"][0]["departure_date"] = "2030-06-15"
        event["itinerary"]["segments"][0]["arrival_date"] = "2030-06-16"

        response = handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["passport_status"] == "OK"
        assert body["visa_status"] == "OK"
        assert body["alerts_sent"] == 0

    def test_passport_below_country_validity_window_triggers_alert(self, endpoint_arn):
        """Passport expiring within DE's 3-month validity window triggers CRITICAL."""
        event = _base_event(
            endpoint_arn,
            nationality="US",
            passport_expiry="2030-07-15",
        )
        event["itinerary"]["segments"] = [
            {
                "flight_number": "DL600",
                "origin": "ATL",
                "destination": "DE",
                "departure_date": "2030-06-01",
                "arrival_date": "2030-06-02",
                "is_layover": False,
            }
        ]

        response = handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["passport_status"] == "CRITICAL"
        assert body["visa_status"] == "OK"
        assert body["alerts_sent"] == 1

    def test_itinerary_change_to_visa_required_destination_triggers_alert(self, endpoint_arn):
        """Re-evaluating after changing destination from DE to CN produces a new visa alert."""
        event = _base_event(
            endpoint_arn,
            nationality="US",
            passport_expiry="2032-01-01",
        )
        event["itinerary"]["confirmation_number"] = "DL-CHG-1"
        event["itinerary"]["segments"] = [
            {
                "flight_number": "DL700",
                "origin": "ATL",
                "destination": "DE",
                "departure_date": "2030-09-01",
                "arrival_date": "2030-09-02",
                "is_layover": False,
            }
        ]

        initial_response = handler(event, None)

        assert initial_response["body"]["alerts_sent"] == 0

        event["itinerary"]["segments"][0]["destination"] = "CN"
        updated_response = handler(event, None)

        assert updated_response["statusCode"] == 200
        assert updated_response["body"]["visa_status"] == "CRITICAL"
        assert updated_response["body"]["alerts_sent"] == 1

        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 1
        assert items[0]["itinerary_ref"] == "DL-CHG-1"


class TestEvaluateItineraryAndHelpers:
    """Direct coverage for evaluate_itinerary, _compute_ttl, and _parse_itinerary."""

    def test_evaluate_itinerary_delegates_to_handler(self, endpoint_arn):
        """evaluate_itinerary returns the same response shape as handler."""
        event = _base_event(
            endpoint_arn,
            nationality="US",
            passport_expiry="2032-01-01",
        )
        event["itinerary"]["segments"] = [
            {
                "flight_number": "DL800",
                "origin": "ATL",
                "destination": "DE",
                "departure_date": "2030-10-01",
                "arrival_date": "2030-10-02",
                "is_layover": False,
            }
        ]

        response = evaluate_itinerary(event)

        assert response["statusCode"] == 200
        assert response["body"]["passport_status"] == "OK"
        assert response["body"]["visa_status"] == "OK"
        assert response["body"]["alerts_sent"] == 0

    def test_compute_ttl_uses_latest_segment_arrival(self):
        """TTL is 30 days after the latest arrival_date across all segments."""
        itinerary = Itinerary(
            confirmation_number="DL-TTL-1",
            segments=[
                FlightSegment("DL1", "ATL", "DE", date(2030, 5, 1), date(2030, 5, 10), False),
                FlightSegment("DL2", "DE", "JP", date(2030, 5, 11), date(2030, 5, 20), False),
                FlightSegment("DL3", "JP", "ATL", date(2030, 5, 14), date(2030, 5, 15), False),
            ],
        )

        ttl = _compute_ttl(itinerary)

        expected = int(
            (datetime.combine(date(2030, 5, 20), datetime.min.time()) + timedelta(days=30)).timestamp()
        )
        assert ttl == expected

    def test_compute_ttl_empty_segments_uses_today(self):
        """When an itinerary has no segments, TTL defaults to 30 days from today."""
        itinerary = Itinerary(confirmation_number="DL-EMPTY", segments=[])

        ttl = _compute_ttl(itinerary)

        expected = int(
            (datetime.combine(date.today(), datetime.min.time()) + timedelta(days=30)).timestamp()
        )
        assert ttl == expected

    def test_parse_itinerary_defaults_is_layover_to_false(self):
        """Segments omitting is_layover default to False while explicit True is kept."""
        data = {
            "confirmation_number": "DL-PARSE-1",
            "segments": [
                {
                    "flight_number": "DL901",
                    "origin": "ATL",
                    "destination": "DE",
                    "departure_date": "2030-04-01",
                    "arrival_date": "2030-04-02",
                    "is_layover": True,
                },
                {
                    "flight_number": "DL902",
                    "origin": "DE",
                    "destination": "JP",
                    "departure_date": "2030-04-02",
                    "arrival_date": "2030-04-03",
                },
            ],
        }

        itinerary = _parse_itinerary(data)

        assert itinerary.confirmation_number == "DL-PARSE-1"
        assert len(itinerary.segments) == 2
        assert itinerary.segments[0].is_layover is True
        assert itinerary.segments[1].is_layover is False
