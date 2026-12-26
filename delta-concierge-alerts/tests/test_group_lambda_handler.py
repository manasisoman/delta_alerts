"""Unit and integration tests for the group Lambda handler."""

from datetime import date

import boto3
import moto
import pytest

import src.handlers.group_lambda_handler as group_handler_mod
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
    TravelerAlertSummary,
    VisaEvaluation,
)


@pytest.fixture(autouse=True)
def _mock_aws():
    """Activate moto mocks and set up DynamoDB table + SNS endpoint for every test."""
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
            Name="TestApp",
            Platform="GCM",
            Attributes={"PlatformCredential": "fake"},
        )["PlatformApplicationArn"]
        endpoint_arn = sns.create_platform_endpoint(
            PlatformApplicationArn=app_arn,
            Token="fake-token",
        )["EndpointArn"]

        orig_dynamodb = alert_store_mod.dynamodb
        orig_table = alert_store_mod.table
        orig_sns_client = notif_mod.sns_client

        alert_store_mod.dynamodb = ddb
        alert_store_mod.table = ddb.Table("ConciergeAlerts")
        notif_mod.sns_client = sns

        try:
            yield endpoint_arn
        finally:
            alert_store_mod.dynamodb = orig_dynamodb
            alert_store_mod.table = orig_table
            notif_mod.sns_client = orig_sns_client


@pytest.fixture
def endpoint_arn(_mock_aws):
    """Expose the moto SNS endpoint ARN created by _mock_aws."""
    return _mock_aws


def _make_traveler(endpoint_arn: str, **overrides) -> dict:
    """Build a valid traveler payload dict with sensible defaults."""
    traveler = {
        "skymiles_number": "1000001",
        "first_name": "Alice",
        "last_name": "Smith",
        "nationality": "US",
        "passport_number": "P100001",
        "passport_expiry": "2035-01-01",
        "endpoint_arn": endpoint_arn,
        "visa_records": [],
    }
    traveler.update(overrides)
    return traveler


def _base_group_event(endpoint_arn: str, **overrides) -> dict:
    """Build a valid group Lambda event with optional top-level overrides."""
    event = {
        "confirmation_number": "DL-GRP-001",
        "primary_traveler": "1000001",
        "segments": [
            {
                "flight_number": "DL100",
                "origin": "ATL",
                "destination": "DE",
                "departure_date": "2030-09-15",
                "arrival_date": "2030-09-16",
                "is_layover": False,
            }
        ],
        "travelers": [
            _make_traveler(endpoint_arn, skymiles_number="1000001", first_name="Alice"),
            _make_traveler(endpoint_arn, skymiles_number="1000002", first_name="Bob"),
        ],
        "requirements_override": None,
    }
    event.update(overrides)
    return event


class TestCleanGroupItinerary:
    """Group evaluations where no traveler requires an alert."""

    def test_all_clean_travelers_produce_no_alerts(self, endpoint_arn):
        event = _base_group_event(endpoint_arn)

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["confirmation_number"] == "DL-GRP-001"
        assert body["total_alerts_sent"] == 0
        assert body["group_severity"] == "OK"
        assert len(body["traveler_results"]) == 2
        for result in body["traveler_results"]:
            assert result["passport_status"] == "OK"
            assert result["visa_status"] == "OK"
            assert result["alerts_sent"] == 0
        assert alert_store_mod.table.scan()["Items"] == []

    def test_empty_travelers_list_returns_ok(self, endpoint_arn):
        event = _base_group_event(endpoint_arn, travelers=[])

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 0
        assert body["group_severity"] == "OK"
        assert body["traveler_results"] == []


class TestMixedGroupAlerts:
    """Per-traveler alert persistence, status reporting, and severity aggregation."""

    def test_mixed_travelers_persists_alerts_only_for_affected(self, endpoint_arn):
        clean_traveler = _make_traveler(
            endpoint_arn,
            skymiles_number="1000001",
            first_name="Alice",
            nationality="US",
            visa_records=[
                {
                    "country_code": "CN",
                    "visa_type": "TOURIST",
                    "issue_date": "2029-01-01",
                    "expiry_date": "2035-01-01",
                    "visa_number": "V-CN-001",
                }
            ],
        )
        affected_traveler = _make_traveler(
            endpoint_arn,
            skymiles_number="1000002",
            first_name="Bob",
            last_name="Jones",
            nationality="IN",
            passport_expiry="2020-01-01",
            visa_records=[],
        )
        event = _base_group_event(
            endpoint_arn,
            segments=[
                {
                    "flight_number": "DL300",
                    "origin": "JFK",
                    "destination": "CN",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": False,
                }
            ],
            travelers=[clean_traveler, affected_traveler],
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 2
        assert body["group_severity"] == "CRITICAL"

        alice_res, bob_res = body["traveler_results"]
        assert alice_res["skymiles_number"] == "1000001"
        assert alice_res["passport_status"] == "OK"
        assert alice_res["visa_status"] == "OK"
        assert alice_res["alerts_sent"] == 0

        assert bob_res["skymiles_number"] == "1000002"
        assert bob_res["passport_status"] == "CRITICAL"
        assert bob_res["visa_status"] == "CRITICAL"
        assert bob_res["alerts_sent"] == 2

        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 2
        assert {item["alert_type"] for item in items} == {"PASSPORT", "VISA"}
        for item in items:
            assert item["skymiles_number"] == "1000002"
            assert item["itinerary_ref"] == "DL-GRP-001"
            assert item["status"] == "ACTIVE"
            assert item["ttl"] > 0

    def test_passport_only_alert_leaves_visa_ok(self, endpoint_arn):
        event = _base_group_event(
            endpoint_arn,
            travelers=[
                _make_traveler(
                    endpoint_arn,
                    skymiles_number="1000001",
                    nationality="US",
                    passport_expiry="2020-01-01",
                )
            ],
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 1
        assert body["group_severity"] == "CRITICAL"
        res = body["traveler_results"][0]
        assert res["passport_status"] == "CRITICAL"
        assert res["visa_status"] == "OK"
        assert res["alerts_sent"] == 1

        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 1
        assert items[0]["alert_type"] == "PASSPORT"

    def test_visa_only_alert_leaves_passport_ok(self, endpoint_arn):
        event = _base_group_event(
            endpoint_arn,
            segments=[
                {
                    "flight_number": "DL301",
                    "origin": "JFK",
                    "destination": "CN",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": False,
                }
            ],
            travelers=[
                _make_traveler(
                    endpoint_arn,
                    skymiles_number="1000001",
                    nationality="IN",
                    passport_expiry="2035-01-01",
                    visa_records=[],
                )
            ],
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 1
        assert body["group_severity"] == "CRITICAL"
        res = body["traveler_results"][0]
        assert res["passport_status"] == "OK"
        assert res["visa_status"] == "CRITICAL"
        assert res["alerts_sent"] == 1

        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 1
        assert items[0]["alert_type"] == "VISA"

    def test_passport_below_country_validity_minimum_triggers_alert(self, endpoint_arn):
        event = _base_group_event(
            endpoint_arn,
            segments=[
                {
                    "flight_number": "DL302",
                    "origin": "ATL",
                    "destination": "JP",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": False,
                }
            ],
            travelers=[
                _make_traveler(
                    endpoint_arn,
                    skymiles_number="1000001",
                    nationality="US",
                    passport_expiry="2030-11-01",
                )
            ],
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 1
        assert body["traveler_results"][0]["passport_status"] == "CRITICAL"
        assert body["traveler_results"][0]["visa_status"] == "OK"


class TestLayoverHandling:
    """Group evaluations with layover segments and transit visa rules."""

    def test_layover_in_transit_visa_country_triggers_visa_alert(self, endpoint_arn):
        event = _base_group_event(
            endpoint_arn,
            segments=[
                {
                    "flight_number": "DL400",
                    "origin": "JFK",
                    "destination": "CN",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": True,
                },
                {
                    "flight_number": "DL401",
                    "origin": "CN",
                    "destination": "DE",
                    "departure_date": "2030-09-16",
                    "arrival_date": "2030-09-17",
                    "is_layover": False,
                },
            ],
            travelers=[
                _make_traveler(
                    endpoint_arn,
                    skymiles_number="1000001",
                    nationality="IN",
                    passport_expiry="2035-01-01",
                    visa_records=[
                        {
                            "country_code": "DE",
                            "visa_type": "TOURIST",
                            "issue_date": "2029-01-01",
                            "expiry_date": "2035-01-01",
                            "visa_number": "V-DE-001",
                        }
                    ],
                )
            ],
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 1
        assert body["traveler_results"][0]["visa_status"] == "CRITICAL"
        items = alert_store_mod.table.scan()["Items"]
        assert any("CN" in reason for reason in items[0]["reasons"])

    def test_layover_without_transit_visa_requirement_is_clean(self, endpoint_arn):
        event = _base_group_event(
            endpoint_arn,
            segments=[
                {
                    "flight_number": "DL410",
                    "origin": "JFK",
                    "destination": "DE",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": True,
                },
                {
                    "flight_number": "DL411",
                    "origin": "DE",
                    "destination": "JP",
                    "departure_date": "2030-09-16",
                    "arrival_date": "2030-09-17",
                    "is_layover": False,
                },
            ],
            travelers=[
                _make_traveler(
                    endpoint_arn,
                    skymiles_number="1000001",
                    nationality="IN",
                    passport_expiry="2035-01-01",
                    visa_records=[
                        {
                            "country_code": "JP",
                            "visa_type": "TOURIST",
                            "issue_date": "2029-01-01",
                            "expiry_date": "2035-01-01",
                            "visa_number": "V-JP-001",
                        }
                    ],
                )
            ],
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["total_alerts_sent"] == 0
        assert response["body"]["group_severity"] == "OK"


class TestRequirementsOverride:
    """Dynamic per-request overrides merged over default COUNTRY_REQUIREMENTS."""

    def test_override_adds_visa_requirement_and_triggers_alert(self, endpoint_arn):
        event = _base_group_event(
            endpoint_arn,
            requirements_override={
                "DE": {
                    "country_code": "DE",
                    "requires_visa": True,
                    "transit_visa_required": False,
                    "passport_validity_months": 3,
                    "visa_exempt_nationalities": [],
                }
            },
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 2
        assert body["group_severity"] == "CRITICAL"
        for res in body["traveler_results"]:
            assert res["visa_status"] == "CRITICAL"
            assert res["passport_status"] == "OK"

    def test_override_waives_visa_requirement_clears_alert(self, endpoint_arn):
        event = _base_group_event(
            endpoint_arn,
            segments=[
                {
                    "flight_number": "DL500",
                    "origin": "JFK",
                    "destination": "CN",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": False,
                }
            ],
            travelers=[
                _make_traveler(endpoint_arn, skymiles_number="1000001", nationality="IN")
            ],
            requirements_override={
                "CN": {
                    "requires_visa": False,
                    "passport_validity_months": 6,
                }
            },
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["total_alerts_sent"] == 0
        assert response["body"]["group_severity"] == "OK"

    def test_override_uses_default_values_for_omitted_keys(self, endpoint_arn):
        event = _base_group_event(
            endpoint_arn,
            segments=[
                {
                    "flight_number": "DL501",
                    "origin": "ATL",
                    "destination": "ZZ",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": False,
                }
            ],
            travelers=[
                _make_traveler(endpoint_arn, skymiles_number="1000001", nationality="US")
            ],
            requirements_override={"ZZ": {}},
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["total_alerts_sent"] == 1
        assert response["body"]["traveler_results"][0]["visa_status"] == "CRITICAL"


class TestPrimaryTravelerNotification:
    """Group summary notification delivery to the primary traveler."""

    def test_primary_traveler_receives_group_summary_notification(
        self, endpoint_arn, monkeypatch
    ):
        calls = []
        real_send = group_handler_mod.send_group_notification

        def spy_send_group(arn, group_result):
            calls.append((arn, group_result))
            return real_send(arn, group_result)

        monkeypatch.setattr(group_handler_mod, "send_group_notification", spy_send_group)
        event = _base_group_event(endpoint_arn, primary_traveler="1000002")

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert len(calls) == 1
        assert calls[0][0] == endpoint_arn
        assert calls[0][1].confirmation_number == "DL-GRP-001"

    def test_missing_primary_traveler_skips_group_notification(
        self, endpoint_arn, monkeypatch
    ):
        calls = []
        monkeypatch.setattr(
            group_handler_mod,
            "send_group_notification",
            lambda arn, res: calls.append((arn, res)),
        )
        event = _base_group_event(endpoint_arn, primary_traveler="NONEXISTENT")

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert calls == []


class TestMissingTravelerGuard:
    """Defensive handling when an evaluation summary references an absent traveler."""

    def test_alerts_persisted_without_push_when_traveler_not_found(
        self, endpoint_arn, monkeypatch
    ):
        event = _base_group_event(endpoint_arn)
        group = _parse_group_itinerary(event)
        ghost_profile = group.travelers[0]

        ghost_summary = TravelerAlertSummary(
            skymiles_number="9999999",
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
        fake_result = GroupEvaluationResult(
            confirmation_number=group.confirmation_number,
            traveler_summaries=[ghost_summary],
            group_severity=AlertSeverity.CRITICAL,
        )

        push_calls = []
        monkeypatch.setattr(
            group_handler_mod,
            "evaluate_group_itinerary",
            lambda grp, reqs: fake_result,
        )
        monkeypatch.setattr(
            group_handler_mod,
            "send_push_notification",
            lambda payload: push_calls.append(payload),
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 2
        assert push_calls == []
        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 2
        assert {item["alert_type"] for item in items} == {"PASSPORT", "VISA"}


class TestGroupParsingAndLookup:
    """Deserialization of group events and traveler lookup helpers."""

    def test_parse_group_itinerary_defaults_is_layover_false(self, endpoint_arn):
        event = _base_group_event(
            endpoint_arn,
            segments=[
                {
                    "flight_number": "DL600",
                    "origin": "ATL",
                    "destination": "DE",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                }
            ],
        )

        group = _parse_group_itinerary(event)

        assert group.confirmation_number == "DL-GRP-001"
        assert group.primary_traveler == "1000001"
        assert len(group.segments) == 1
        assert group.segments[0].is_layover is False
        assert group.segments[0].departure_date == date(2030, 9, 15)
        assert group.segments[0].arrival_date == date(2030, 9, 16)
        assert len(group.travelers) == 2

    def test_find_traveler_returns_matching_profile_or_none(self, endpoint_arn):
        group = _parse_group_itinerary(_base_group_event(endpoint_arn))

        found = _find_traveler(group, "1000002")
        missing = _find_traveler(group, "0000000")

        assert found is not None
        assert found.first_name == "Bob"
        assert missing is None
