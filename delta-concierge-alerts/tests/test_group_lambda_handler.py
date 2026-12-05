"""Unit and integration tests for the group Lambda handler."""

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
from src.handlers.group_lambda_handler import (
    _find_traveler,
    _parse_group_itinerary,
    group_handler,
)
from src.models.types import (
    AlertSeverity,
    GroupEvaluationResult,
    PassportEvaluation,
    TravelDocRequirements,
    TravelerAlertSummary,
    VisaEvaluation,
)

# Synthetic country rules so tests are isolated from production COUNTRY_REQUIREMENTS
_DEFAULT_OVERRIDES = {
    "XA": {
        "country_code": "XA",
        "requires_visa": True,
        "transit_visa_required": False,
        "passport_validity_months": 3,
        "visa_exempt_nationalities": ["US", "GB"],
    },
    "XB": {
        "country_code": "XB",
        "requires_visa": True,
        "transit_visa_required": True,
        "passport_validity_months": 6,
        "visa_exempt_nationalities": ["US"],
    },
}


@pytest.fixture(autouse=True)
def _mock_aws():
    """Activate moto mocks and set up DynamoDB table + SNS endpoints for every test."""
    with moto.mock_aws():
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

        sns = boto3.client("sns", region_name="us-east-1")
        app_arn = sns.create_platform_application(
            Name="TestGroupApp",
            Platform="GCM",
            Attributes={"PlatformCredential": "fake"},
        )["PlatformApplicationArn"]

        endpoints = {
            "primary": sns.create_platform_endpoint(
                PlatformApplicationArn=app_arn, Token="token-primary"
            )["EndpointArn"],
            "secondary": sns.create_platform_endpoint(
                PlatformApplicationArn=app_arn, Token="token-secondary"
            )["EndpointArn"],
            "tertiary": sns.create_platform_endpoint(
                PlatformApplicationArn=app_arn, Token="token-tertiary"
            )["EndpointArn"],
        }

        orig_dynamodb = alert_store_mod.dynamodb
        orig_table = alert_store_mod.table
        orig_sns_client = notif_mod.sns_client

        alert_store_mod.dynamodb = ddb
        alert_store_mod.table = ddb.Table("ConciergeAlerts")
        notif_mod.sns_client = sns

        try:
            yield endpoints
        finally:
            alert_store_mod.dynamodb = orig_dynamodb
            alert_store_mod.table = orig_table
            notif_mod.sns_client = orig_sns_client


@pytest.fixture
def endpoints(_mock_aws) -> dict[str, str]:
    """Expose moto SNS endpoint ARNs for multiple travelers."""
    return _mock_aws


def _get_published_messages(endpoint_arn: str) -> list[dict]:
    """Return decoded JSON payloads published to a moto SNS platform endpoint."""
    backend = sns_backends[DEFAULT_ACCOUNT_ID]["us-east-1"]
    endpoint = backend.platform_endpoints[endpoint_arn]
    return [json.loads(raw) for raw in endpoint.messages.values()]


def _make_traveler(endpoint_arn: str, **overrides) -> dict:
    """Build a valid traveler payload dict with far-future passport expiry."""
    traveler = {
        "skymiles_number": "1000001",
        "first_name": "Alice",
        "last_name": "Smith",
        "nationality": "US",
        "passport_number": "P1000001",
        "passport_expiry": "2033-01-01",
        "endpoint_arn": endpoint_arn,
        "visa_records": [],
    }
    traveler.update(overrides)
    return traveler


def _base_event(endpoints: dict[str, str], **overrides) -> dict:
    """Build a valid two-traveler group Lambda event with optional overrides."""
    event = {
        "confirmation_number": "DL-GRP-001",
        "primary_traveler": "1000001",
        "segments": [
            {
                "flight_number": "DL100",
                "origin": "ATL",
                "destination": "XA",
                "departure_date": "2031-06-01",
                "arrival_date": "2031-06-02",
                "is_layover": False,
            }
        ],
        "travelers": [
            _make_traveler(
                endpoints["primary"],
                skymiles_number="1000001",
                first_name="Alice",
                last_name="Smith",
            ),
            _make_traveler(
                endpoints["secondary"],
                skymiles_number="1000002",
                first_name="Bob",
                last_name="Jones",
            ),
        ],
        "requirements_override": dict(_DEFAULT_OVERRIDES),
    }
    event.update(overrides)
    return event


class TestGroupHandlerHappyPath:
    """Clean group itineraries produce OK statuses, no alerts, and a group summary push."""

    def test_all_travelers_cleared_no_alerts(self, endpoints):
        """Two visa-exempt travelers with valid passports receive OK and 0 alerts."""
        event = _base_event(endpoints)

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["confirmation_number"] == "DL-GRP-001"
        assert body["total_alerts_sent"] == 0
        assert body["group_severity"] == "OK"
        assert body["traveler_results"] == [
            {
                "skymiles_number": "1000001",
                "first_name": "Alice",
                "last_name": "Smith",
                "passport_status": "OK",
                "visa_status": "OK",
                "alerts_sent": 0,
            },
            {
                "skymiles_number": "1000002",
                "first_name": "Bob",
                "last_name": "Jones",
                "passport_status": "OK",
                "visa_status": "OK",
                "alerts_sent": 0,
            },
        ]

        assert alert_store_mod.table.scan()["Items"] == []

        primary_msgs = _get_published_messages(endpoints["primary"])
        assert len(primary_msgs) == 1
        assert "All 2 travelers are cleared for travel." in primary_msgs[0]["default"]
        assert _get_published_messages(endpoints["secondary"]) == []


class TestGroupHandlerAlertsAndNotifications:
    """Actionable passport and visa issues persist alerts and notify affected travelers."""

    def test_mixed_group_persists_alerts_and_sends_per_traveler_and_group_pushes(self, endpoints):
        """One clean traveler, one missing visa, and one expired passport are handled independently."""
        travelers = [
            _make_traveler(
                endpoints["primary"],
                skymiles_number="1000001",
                first_name="Alice",
                last_name="Smith",
                nationality="US",
            ),
            _make_traveler(
                endpoints["secondary"],
                skymiles_number="1000002",
                first_name="Bob",
                last_name="Jones",
                nationality="IN",
            ),
            _make_traveler(
                endpoints["tertiary"],
                skymiles_number="1000003",
                first_name="Cara",
                last_name="Lee",
                nationality="US",
                passport_expiry="2020-01-01",
            ),
        ]
        event = _base_event(endpoints, travelers=travelers)

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 2
        assert body["group_severity"] == "CRITICAL"

        by_sm = {r["skymiles_number"]: r for r in body["traveler_results"]}
        assert by_sm["1000001"]["passport_status"] == "OK"
        assert by_sm["1000001"]["visa_status"] == "OK"
        assert by_sm["1000001"]["alerts_sent"] == 0
        assert by_sm["1000002"]["passport_status"] == "OK"
        assert by_sm["1000002"]["visa_status"] == "CRITICAL"
        assert by_sm["1000002"]["alerts_sent"] == 1
        assert by_sm["1000003"]["passport_status"] == "CRITICAL"
        assert by_sm["1000003"]["visa_status"] == "OK"
        assert by_sm["1000003"]["alerts_sent"] == 1

        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 2
        items_by_sm = {item["skymiles_number"]: item for item in items}

        visa_item = items_by_sm["1000002"]
        assert visa_item["alert_type"] == "VISA"
        assert visa_item["severity"] == "CRITICAL"
        assert visa_item["itinerary_ref"] == "DL-GRP-001"
        assert visa_item["status"] == "ACTIVE"
        assert "No visa on file for XA" in visa_item["reasons"]

        passport_item = items_by_sm["1000003"]
        assert passport_item["alert_type"] == "PASSPORT"
        assert passport_item["severity"] == "CRITICAL"
        assert passport_item["itinerary_ref"] == "DL-GRP-001"
        assert "Passport has expired" in passport_item["reasons"]

        # Primary gets only the group summary push
        primary_msgs = _get_published_messages(endpoints["primary"])
        assert len(primary_msgs) == 1
        assert "2 of 3 travelers need action" in primary_msgs[0]["default"]

        # Secondary gets the visa alert push
        secondary_msgs = _get_published_messages(endpoints["secondary"])
        assert len(secondary_msgs) == 1
        sec_gcm = json.loads(secondary_msgs[0]["GCM"])
        assert sec_gcm["notification"]["title"] == "Delta Concierge \u2014 Visa Alert"
        assert sec_gcm["data"]["alert_type"] == "VISA"
        assert sec_gcm["data"]["severity"] == "CRITICAL"
        assert sec_gcm["data"]["confirmation_number"] == "DL-GRP-001"

        # Tertiary gets the passport alert push
        tertiary_msgs = _get_published_messages(endpoints["tertiary"])
        assert len(tertiary_msgs) == 1
        ter_gcm = json.loads(tertiary_msgs[0]["GCM"])
        assert ter_gcm["notification"]["title"] == "Delta Concierge \u2014 Passport Alert"
        assert ter_gcm["data"]["alert_type"] == "PASSPORT"
        assert ter_gcm["data"]["severity"] == "CRITICAL"
        assert ter_gcm["data"]["confirmation_number"] == "DL-GRP-001"

    def test_single_traveler_with_both_passport_and_visa_alerts(self, endpoints):
        """A traveler with missing passport and missing visa triggers 2 alerts and 2 pushes."""
        traveler = _make_traveler(
            endpoints["primary"],
            skymiles_number="1000001",
            nationality="IN",
            passport_number=None,
            passport_expiry=None,
        )
        event = _base_event(endpoints, travelers=[traveler])

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 2
        assert body["group_severity"] == "CRITICAL"
        assert body["traveler_results"][0]["passport_status"] == "CRITICAL"
        assert body["traveler_results"][0]["visa_status"] == "CRITICAL"
        assert body["traveler_results"][0]["alerts_sent"] == 2

        items = alert_store_mod.table.scan()["Items"]
        assert {item["alert_type"] for item in items} == {"PASSPORT", "VISA"}

        # Primary receives passport push, visa push, and group summary push
        primary_msgs = _get_published_messages(endpoints["primary"])
        assert len(primary_msgs) == 3

    def test_passport_within_six_months_on_three_month_country_yields_info(self, endpoints):
        """Passport meeting 3-month rule but expiring within 6 months triggers INFO alert."""
        traveler = _make_traveler(
            endpoints["primary"],
            skymiles_number="1000001",
            nationality="US",
            passport_expiry="2031-10-15",
        )
        event = _base_event(endpoints, travelers=[traveler])

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["group_severity"] == "INFO"
        assert body["total_alerts_sent"] == 1
        assert body["traveler_results"][0]["passport_status"] == "INFO"
        assert body["traveler_results"][0]["visa_status"] == "OK"

    def test_layover_requiring_transit_visa_alerts_non_exempt_traveler(self, endpoints):
        """Layover in a transit-visa-required country alerts non-exempt traveler only."""
        segments = [
            {
                "flight_number": "DL101",
                "origin": "ATL",
                "destination": "XB",
                "departure_date": "2031-06-01",
                "arrival_date": "2031-06-02",
                "is_layover": True,
            },
            {
                "flight_number": "DL102",
                "origin": "XB",
                "destination": "XA",
                "departure_date": "2031-06-02",
                "arrival_date": "2031-06-05",
                "is_layover": False,
            },
        ]
        travelers = [
            _make_traveler(
                endpoints["primary"],
                skymiles_number="1000001",
                nationality="US",
            ),
            _make_traveler(
                endpoints["secondary"],
                skymiles_number="1000002",
                nationality="GB",
            ),
        ]
        event = _base_event(endpoints, segments=segments, travelers=travelers)

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 1
        assert body["group_severity"] == "CRITICAL"

        by_sm = {r["skymiles_number"]: r for r in body["traveler_results"]}
        assert by_sm["1000001"]["visa_status"] == "OK"
        assert by_sm["1000002"]["visa_status"] == "CRITICAL"

        # Verify TTL is computed 30 days after the last segment's arrival date (2031-06-05)
        expected_ttl = int(
            (datetime.combine(date(2031, 6, 5), datetime.min.time()) + timedelta(days=30)).timestamp()
        )
        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 1
        assert int(items[0]["ttl"]) == expected_ttl


class TestRequirementsOverrideAndDefaults:
    """Requirements handling merges COUNTRY_REQUIREMENTS with optional overrides."""

    def test_no_requirements_override_uses_default_country_requirements(self, endpoints):
        """When requirements_override is omitted, group_handler falls back to COUNTRY_REQUIREMENTS."""
        orig_reqs = group_mod.COUNTRY_REQUIREMENTS
        group_mod.COUNTRY_REQUIREMENTS = {
            "XA": TravelDocRequirements(
                country_code="XA",
                requires_visa=True,
                transit_visa_required=False,
                passport_validity_months=3,
                visa_exempt_nationalities=["US"],
            )
        }
        event = _base_event(endpoints)
        del event["requirements_override"]

        try:
            response = group_handler(event, None)
        finally:
            group_mod.COUNTRY_REQUIREMENTS = orig_reqs

        assert response["statusCode"] == 200
        assert response["body"]["group_severity"] == "OK"
        assert response["body"]["total_alerts_sent"] == 0

    def test_partial_requirements_override_applies_field_defaults(self, endpoints):
        """An empty override dict defaults to requires_visa=True, 6-month validity, no exemptions."""
        traveler = _make_traveler(
            endpoints["primary"],
            skymiles_number="1000001",
            nationality="US",
            passport_expiry="2031-10-01",
        )
        event = _base_event(
            endpoints,
            travelers=[traveler],
            requirements_override={"XA": {}},
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 2
        assert body["traveler_results"][0]["passport_status"] == "CRITICAL"
        assert body["traveler_results"][0]["visa_status"] == "CRITICAL"


class TestPrimaryAndMissingTravelerHandling:
    """Edge cases when primary_traveler or evaluated summaries do not match group.travelers."""

    def test_primary_traveler_not_in_group_skips_group_notification(self, endpoints):
        """If primary_traveler is absent from travelers, per-traveler pushes still send but group summary is skipped."""
        traveler = _make_traveler(
            endpoints["secondary"],
            skymiles_number="1000002",
            nationality="IN",
        )
        event = _base_event(
            endpoints,
            primary_traveler="9999999",
            travelers=[traveler],
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["total_alerts_sent"] == 1
        assert _get_published_messages(endpoints["primary"]) == []
        assert len(_get_published_messages(endpoints["secondary"])) == 1

    def test_empty_travelers_list_returns_ok_with_no_side_effects(self, endpoints):
        """An empty travelers list returns OK with 0 alerts and no DynamoDB or SNS activity."""
        event = _base_event(endpoints, travelers=[])

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"] == {
            "confirmation_number": "DL-GRP-001",
            "total_alerts_sent": 0,
            "group_severity": "OK",
            "traveler_results": [],
        }
        assert alert_store_mod.table.scan()["Items"] == []
        assert _get_published_messages(endpoints["primary"]) == []

    def test_summary_for_unknown_traveler_persists_alerts_without_push(self, endpoints):
        """When an evaluation summary references an unknown SkyMiles number, alerts save but push is skipped."""
        event = _base_event(endpoints, primary_traveler="9999999")

        def _fake_evaluate(group, requirements):
            dummy_profile = group.travelers[0]
            passport_eval = PassportEvaluation(
                profile=dummy_profile,
                segments_evaluated=group.segments,
                is_alert_required=True,
                severity=AlertSeverity.CRITICAL,
                reasons=["Passport has expired"],
                validation_errors=[],
            )
            visa_eval = VisaEvaluation(
                profile=dummy_profile,
                segments_evaluated=group.segments,
                is_alert_required=True,
                severity=AlertSeverity.CRITICAL,
                reasons=["No visa on file for XA"],
                validation_errors=[],
            )
            return GroupEvaluationResult(
                confirmation_number=group.confirmation_number,
                traveler_summaries=[
                    TravelerAlertSummary(
                        skymiles_number="UNKNOWN-999",
                        first_name="Ghost",
                        last_name="Traveler",
                        passport_result=passport_eval,
                        visa_result=visa_eval,
                    )
                ],
                group_severity=AlertSeverity.CRITICAL,
            )

        orig_eval = group_mod.evaluate_group_itinerary
        group_mod.evaluate_group_itinerary = _fake_evaluate
        try:
            response = group_handler(event, None)
        finally:
            group_mod.evaluate_group_itinerary = orig_eval

        assert response["statusCode"] == 200
        assert response["body"]["total_alerts_sent"] == 2
        assert response["body"]["traveler_results"][0]["skymiles_number"] == "UNKNOWN-999"
        assert response["body"]["traveler_results"][0]["alerts_sent"] == 2

        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 2
        assert {item["alert_type"] for item in items} == {"PASSPORT", "VISA"}
        assert _get_published_messages(endpoints["primary"]) == []
        assert _get_published_messages(endpoints["secondary"]) == []


class TestGroupItineraryParsingAndLookup:
    """Direct checks for _parse_group_itinerary and _find_traveler helpers."""

    def test_parse_group_itinerary_defaults_is_layover_and_parses_visas(self, endpoints):
        """Missing is_layover defaults to False and visa records are deserialized into date objects."""
        event = _base_event(
            endpoints,
            segments=[
                {
                    "flight_number": "DL300",
                    "origin": "JFK",
                    "destination": "XA",
                    "departure_date": "2031-07-01",
                    "arrival_date": "2031-07-02",
                },
                {
                    "flight_number": "DL301",
                    "origin": "XA",
                    "destination": "XB",
                    "departure_date": "2031-07-02",
                    "arrival_date": "2031-07-03",
                    "is_layover": True,
                },
            ],
            travelers=[
                _make_traveler(
                    endpoints["primary"],
                    visa_records=[
                        {
                            "country_code": "XB",
                            "visa_type": "TOURIST",
                            "issue_date": "2030-01-01",
                            "expiry_date": "2032-01-01",
                            "visa_number": "V-123",
                        }
                    ],
                )
            ],
        )

        group = _parse_group_itinerary(event)

        assert group.confirmation_number == "DL-GRP-001"
        assert group.primary_traveler == "1000001"
        assert len(group.segments) == 2
        assert group.segments[0].is_layover is False
        assert group.segments[0].departure_date == date(2031, 7, 1)
        assert group.segments[1].is_layover is True
        assert len(group.travelers) == 1
        assert group.travelers[0].visa_records[0].expiry_date == date(2032, 1, 1)

    def test_find_traveler_matches_first_second_and_missing(self, endpoints):
        """_find_traveler locates any matching traveler and returns None when absent."""
        group = _parse_group_itinerary(_base_event(endpoints))

        first = _find_traveler(group, "1000001")
        second = _find_traveler(group, "1000002")
        missing = _find_traveler(group, "0000000")

        assert first is not None and first.first_name == "Alice"
        assert second is not None and second.first_name == "Bob"
        assert missing is None
