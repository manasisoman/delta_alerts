"""Unit and integration tests for the group itinerary Lambda handler."""

import json

import boto3
import moto
from moto.core import DEFAULT_ACCOUNT_ID
from moto.sns.models import sns_backends
import pytest

import src.handlers.group_lambda_handler as group_mod
import src.services.alert_store as alert_store_mod
import src.services.notification_service as notif_mod
from src.handlers.group_lambda_handler import group_handler
from src.models.types import (
    AlertSeverity,
    GroupEvaluationResult,
    PassportEvaluation,
    TravelDocRequirements,
    TravelerAlertSummary,
    VisaEvaluation,
)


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
        primary_arn = sns.create_platform_endpoint(
            PlatformApplicationArn=app_arn,
            Token="primary-token",
        )["EndpointArn"]
        secondary_arn = sns.create_platform_endpoint(
            PlatformApplicationArn=app_arn,
            Token="secondary-token",
        )["EndpointArn"]

        orig_dynamodb = alert_store_mod.dynamodb
        orig_table = alert_store_mod.table
        orig_sns_client = notif_mod.sns_client

        alert_store_mod.dynamodb = ddb
        alert_store_mod.table = ddb.Table("ConciergeAlerts")
        notif_mod.sns_client = sns

        try:
            yield {"primary": primary_arn, "secondary": secondary_arn}
        finally:
            alert_store_mod.dynamodb = orig_dynamodb
            alert_store_mod.table = orig_table
            notif_mod.sns_client = orig_sns_client


@pytest.fixture
def endpoints(_mock_aws) -> dict[str, str]:
    """Expose moto SNS endpoint ARNs for primary and secondary travelers."""
    return _mock_aws


def _get_published_messages(endpoint_arn: str) -> list[dict]:
    """Return parsed JSON payloads published to a moto SNS platform endpoint."""
    backend = sns_backends[DEFAULT_ACCOUNT_ID]["us-east-1"]
    raw_messages = backend.platform_endpoints[endpoint_arn].messages.values()
    return [json.loads(msg) for msg in raw_messages]


def _default_requirements_override() -> dict:
    """Isolated test country requirements using synthetic country codes."""
    return {
        "XA": {
            "country_code": "XA",
            "requires_visa": True,
            "transit_visa_required": False,
            "passport_validity_months": 3,
            "visa_exempt_nationalities": ["US"],
        },
        "XB": {
            "country_code": "XB",
            "requires_visa": True,
            "transit_visa_required": True,
            "passport_validity_months": 6,
            "visa_exempt_nationalities": [],
        },
        "XC": {
            "country_code": "XC",
            "requires_visa": False,
            "transit_visa_required": False,
            "passport_validity_months": 3,
            "visa_exempt_nationalities": ["US", "IN"],
        },
    }


def _make_traveler(endpoint_arn: str, **overrides) -> dict:
    """Build a valid serialized traveler dict with far-future defaults."""
    traveler = {
        "skymiles_number": "1000001",
        "first_name": "Alice",
        "last_name": "Smith",
        "nationality": "US",
        "passport_number": "P100001",
        "passport_expiry": "2032-01-01",
        "endpoint_arn": endpoint_arn,
        "visa_records": [],
    }
    traveler.update(overrides)
    return traveler


def _base_event(endpoints: dict[str, str], **overrides) -> dict:
    """Build a valid group Lambda event where both travelers are cleared by default."""
    event = {
        "confirmation_number": "DL-GRP-1",
        "primary_traveler": "1000001",
        "segments": [
            {
                "flight_number": "DL100",
                "origin": "ATL",
                "destination": "XA",
                "departure_date": "2030-09-15",
                "arrival_date": "2030-09-16",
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
                passport_number="P100002",
            ),
        ],
        "requirements_override": _default_requirements_override(),
    }
    event.update(overrides)
    return event


class TestCleanGroupEvaluation:
    """Group evaluations where no traveler triggers any document alert."""

    def test_all_travelers_cleared_returns_ok_and_sends_group_summary(self, endpoints):
        event = _base_event(endpoints)

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["confirmation_number"] == "DL-GRP-1"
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

    def test_empty_travelers_list_returns_ok_without_notifications(self, endpoints):
        event = _base_event(endpoints, travelers=[])

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"] == {
            "confirmation_number": "DL-GRP-1",
            "total_alerts_sent": 0,
            "group_severity": "OK",
            "traveler_results": [],
        }
        assert alert_store_mod.table.scan()["Items"] == []
        assert _get_published_messages(endpoints["primary"]) == []


class TestPassportAlertHandling:
    """Passport evaluation alerts persisted to DynamoDB and pushed via SNS."""

    def test_expired_passport_persists_alert_and_notifies_traveler(self, endpoints):
        event = _base_event(endpoints)
        event["travelers"][1]["passport_expiry"] = "2020-01-01"

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 1
        assert body["group_severity"] == "CRITICAL"
        assert body["traveler_results"][0]["passport_status"] == "OK"
        assert body["traveler_results"][1]["passport_status"] == "CRITICAL"
        assert body["traveler_results"][1]["alerts_sent"] == 1

        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 1
        assert items[0]["skymiles_number"] == "1000002"
        assert items[0]["alert_type"] == "PASSPORT"
        assert items[0]["severity"] == "CRITICAL"
        assert items[0]["itinerary_ref"] == "DL-GRP-1"
        assert items[0]["status"] == "ACTIVE"
        assert items[0]["ttl"] is not None

        secondary_msgs = _get_published_messages(endpoints["secondary"])
        assert len(secondary_msgs) == 1
        gcm = json.loads(secondary_msgs[0]["GCM"])
        assert gcm["notification"]["title"] == "Delta Concierge \u2014 Passport Alert"
        assert gcm["data"]["alert_type"] == "PASSPORT"
        assert gcm["data"]["severity"] == "CRITICAL"
        assert gcm["data"]["confirmation_number"] == "DL-GRP-1"

        primary_msgs = _get_published_messages(endpoints["primary"])
        assert len(primary_msgs) == 1
        assert "1 of 2 travelers need action" in primary_msgs[0]["default"]

    def test_passport_below_country_validity_minimum_triggers_critical(self, endpoints):
        event = _base_event(
            endpoints,
            segments=[
                {
                    "flight_number": "DL200",
                    "origin": "ATL",
                    "destination": "XB",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                }
            ],
        )
        # XB requires 6-month passport validity; 2030-12-01 is < 6 months after 2030-09-15
        event["travelers"][0]["passport_expiry"] = "2030-12-01"
        event["travelers"][0]["visa_records"] = [
            {
                "country_code": "XB",
                "visa_type": "TOURIST",
                "issue_date": "2029-01-01",
                "expiry_date": "2031-12-31",
                "visa_number": "V100",
            }
        ]
        event["travelers"][1]["visa_records"] = [
            {
                "country_code": "XB",
                "visa_type": "TOURIST",
                "issue_date": "2029-01-01",
                "expiry_date": "2031-12-31",
                "visa_number": "V200",
            }
        ]

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["group_severity"] == "CRITICAL"
        assert response["body"]["traveler_results"][0]["passport_status"] == "CRITICAL"
        assert response["body"]["traveler_results"][0]["visa_status"] == "OK"
        assert response["body"]["traveler_results"][1]["passport_status"] == "OK"
        assert response["body"]["total_alerts_sent"] == 1

    def test_passport_expiring_within_six_months_triggers_info_alert(self, endpoints):
        event = _base_event(endpoints)
        # XA requires 3 months; 2031-02-01 meets 3 months after 2030-09-15 but is within 6 months
        event["travelers"][1]["passport_expiry"] = "2031-02-01"

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["group_severity"] == "INFO"
        assert response["body"]["traveler_results"][1]["passport_status"] == "INFO"
        assert response["body"]["total_alerts_sent"] == 1


class TestVisaAlertHandling:
    """Visa evaluation alerts including layovers and visa exemptions."""

    def test_missing_visa_persists_alert_and_notifies_traveler(self, endpoints):
        event = _base_event(endpoints)
        event["travelers"][1]["nationality"] = "IN"

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 1
        assert body["group_severity"] == "CRITICAL"
        assert body["traveler_results"][0]["visa_status"] == "OK"
        assert body["traveler_results"][1]["visa_status"] == "CRITICAL"
        assert body["traveler_results"][1]["alerts_sent"] == 1

        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 1
        assert items[0]["skymiles_number"] == "1000002"
        assert items[0]["alert_type"] == "VISA"
        assert items[0]["severity"] == "CRITICAL"

        secondary_msgs = _get_published_messages(endpoints["secondary"])
        assert len(secondary_msgs) == 1
        gcm = json.loads(secondary_msgs[0]["GCM"])
        assert gcm["notification"]["title"] == "Delta Concierge \u2014 Visa Alert"
        assert gcm["data"]["alert_type"] == "VISA"
        assert gcm["data"]["severity"] == "CRITICAL"

    def test_valid_visa_for_non_exempt_traveler_clears_visa_check(self, endpoints):
        event = _base_event(endpoints)
        event["travelers"][1]["nationality"] = "IN"
        event["travelers"][1]["visa_records"] = [
            {
                "country_code": "XA",
                "visa_type": "TOURIST",
                "issue_date": "2029-01-01",
                "expiry_date": "2031-12-31",
                "visa_number": "V-XA-01",
            }
        ]

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["total_alerts_sent"] == 0
        assert response["body"]["group_severity"] == "OK"
        assert response["body"]["traveler_results"][1]["visa_status"] == "OK"

    def test_layover_requiring_transit_visa_triggers_visa_alert(self, endpoints):
        event = _base_event(
            endpoints,
            segments=[
                {
                    "flight_number": "DL301",
                    "origin": "ATL",
                    "destination": "XB",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": True,
                },
                {
                    "flight_number": "DL302",
                    "origin": "XB",
                    "destination": "XA",
                    "departure_date": "2030-09-16",
                    "arrival_date": "2030-09-17",
                    "is_layover": False,
                },
            ],
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["group_severity"] == "CRITICAL"
        assert response["body"]["total_alerts_sent"] == 2
        assert all(
            t["visa_status"] == "CRITICAL" for t in response["body"]["traveler_results"]
        )

    def test_layover_without_transit_visa_requirement_is_cleared(self, endpoints):
        event = _base_event(
            endpoints,
            segments=[
                {
                    "flight_number": "DL401",
                    "origin": "ATL",
                    "destination": "XA",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": True,
                },
                {
                    "flight_number": "DL402",
                    "origin": "XA",
                    "destination": "XC",
                    "departure_date": "2030-09-16",
                    "arrival_date": "2030-09-17",
                    "is_layover": False,
                },
            ],
        )
        event["travelers"][1]["nationality"] = "IN"

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["group_severity"] == "OK"
        assert response["body"]["total_alerts_sent"] == 0


class TestMixedGroupAlertsAndAggregation:
    """Multiple alerts across travelers and combined passport + visa alerts."""

    def test_traveler_with_both_passport_and_visa_alerts_sends_both(self, endpoints):
        event = _base_event(endpoints)
        event["travelers"][1]["nationality"] = "IN"
        event["travelers"][1]["passport_number"] = None
        event["travelers"][1]["passport_expiry"] = None

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 2
        assert body["group_severity"] == "CRITICAL"
        assert body["traveler_results"][0]["alerts_sent"] == 0
        assert body["traveler_results"][1]["passport_status"] == "CRITICAL"
        assert body["traveler_results"][1]["visa_status"] == "CRITICAL"
        assert body["traveler_results"][1]["alerts_sent"] == 2

        items = alert_store_mod.table.scan()["Items"]
        assert {i["alert_type"] for i in items} == {"PASSPORT", "VISA"}
        assert len(_get_published_messages(endpoints["secondary"])) == 2
        assert len(_get_published_messages(endpoints["primary"])) == 1


class TestRequirementsOverrideHandling:
    """Merging requirements_override with defaults and fallback to COUNTRY_REQUIREMENTS."""

    def test_requirements_override_uses_defaults_for_omitted_fields(self, endpoints):
        event = _base_event(
            endpoints,
            segments=[
                {
                    "flight_number": "DL500",
                    "origin": "ATL",
                    "destination": "XD",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                }
            ],
            requirements_override={"XD": {}},
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["group_severity"] == "CRITICAL"
        assert response["body"]["total_alerts_sent"] == 2
        assert all(
            t["visa_status"] == "CRITICAL" for t in response["body"]["traveler_results"]
        )

    def test_no_requirements_override_uses_default_country_requirements(self, endpoints):
        orig_reqs = group_mod.COUNTRY_REQUIREMENTS
        group_mod.COUNTRY_REQUIREMENTS = {
            "XE": TravelDocRequirements(
                country_code="XE",
                requires_visa=True,
                transit_visa_required=False,
                passport_validity_months=6,
                visa_exempt_nationalities=["US"],
            )
        }
        try:
            event = _base_event(
                endpoints,
                segments=[
                    {
                        "flight_number": "DL600",
                        "origin": "ATL",
                        "destination": "XE",
                        "departure_date": "2030-09-15",
                        "arrival_date": "2030-09-16",
                    }
                ],
                requirements_override=None,
            )
            event["travelers"][1]["nationality"] = "IN"

            response = group_handler(event, None)
        finally:
            group_mod.COUNTRY_REQUIREMENTS = orig_reqs

        assert response["statusCode"] == 200
        assert response["body"]["total_alerts_sent"] == 1
        assert response["body"]["traveler_results"][0]["visa_status"] == "OK"
        assert response["body"]["traveler_results"][1]["visa_status"] == "CRITICAL"


class TestPrimaryAndUnmatchedTravelerNotifications:
    """Behavior when primary or summary travelers are not found in group.travelers."""

    def test_missing_primary_traveler_skips_group_notification(self, endpoints):
        event = _base_event(endpoints, primary_traveler="NONEXISTENT")

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["group_severity"] == "OK"
        assert _get_published_messages(endpoints["primary"]) == []
        assert _get_published_messages(endpoints["secondary"]) == []

    def test_unmatched_summary_traveler_persists_alerts_without_personal_push(
        self, endpoints
    ):
        event = _base_event(endpoints)

        def _fake_evaluate(group, requirements):
            ghost_profile = group.travelers[0]
            return GroupEvaluationResult(
                confirmation_number=group.confirmation_number,
                traveler_summaries=[
                    TravelerAlertSummary(
                        skymiles_number="GHOST-999",
                        first_name="Ghost",
                        last_name="Traveler",
                        passport_result=PassportEvaluation(
                            profile=ghost_profile,
                            segments_evaluated=group.segments,
                            is_alert_required=True,
                            severity=AlertSeverity.CRITICAL,
                            reasons=["Passport has expired"],
                            validation_errors=[],
                        ),
                        visa_result=VisaEvaluation(
                            profile=ghost_profile,
                            segments_evaluated=group.segments,
                            is_alert_required=True,
                            severity=AlertSeverity.WARNING,
                            reasons=["Visa expiring soon"],
                            validation_errors=[],
                        ),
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
        assert response["body"]["traveler_results"][0]["skymiles_number"] == "GHOST-999"
        assert response["body"]["traveler_results"][0]["alerts_sent"] == 2

        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 2
        assert {i["alert_type"] for i in items} == {"PASSPORT", "VISA"}

        # Primary traveler still gets the group summary, but no personal pushes were sent
        primary_msgs = _get_published_messages(endpoints["primary"])
        assert len(primary_msgs) == 1
        assert "1 of 1 travelers need action" in primary_msgs[0]["default"]
        assert _get_published_messages(endpoints["secondary"]) == []
