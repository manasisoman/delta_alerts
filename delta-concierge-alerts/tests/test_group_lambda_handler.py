"""Unit tests for the group itinerary Lambda handler."""

from datetime import date, datetime, timedelta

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
from src.models.types import GroupItinerary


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
            Name="TestApp",
            Platform="GCM",
            Attributes={"PlatformCredential": "fake"},
        )["PlatformApplicationArn"]
        endpoint_arn_1 = sns.create_platform_endpoint(
            PlatformApplicationArn=app_arn,
            Token="fake-token-1",
        )["EndpointArn"]
        endpoint_arn_2 = sns.create_platform_endpoint(
            PlatformApplicationArn=app_arn,
            Token="fake-token-2",
        )["EndpointArn"]

        orig_dynamodb = alert_store_mod.dynamodb
        orig_table = alert_store_mod.table
        orig_sns_client = notif_mod.sns_client

        alert_store_mod.dynamodb = ddb
        alert_store_mod.table = ddb.Table("ConciergeAlerts")
        notif_mod.sns_client = sns

        try:
            yield endpoint_arn_1, endpoint_arn_2
        finally:
            alert_store_mod.dynamodb = orig_dynamodb
            alert_store_mod.table = orig_table
            notif_mod.sns_client = orig_sns_client


@pytest.fixture
def endpoint_arns(_mock_aws):
    """Expose the two moto SNS endpoint ARNs created by _mock_aws."""
    return _mock_aws


def _make_traveler(
    endpoint_arn: str,
    skymiles_number: str = "1000001",
    first_name: str = "Alice",
    last_name: str = "Smith",
    nationality: str = "US",
    passport_number: str | None = "P100001",
    passport_expiry: str | None = "2031-01-01",
    visa_records: list[dict] | None = None,
) -> dict:
    """Build a raw traveler dict matching the Lambda event schema."""
    return {
        "skymiles_number": skymiles_number,
        "first_name": first_name,
        "last_name": last_name,
        "nationality": nationality,
        "passport_number": passport_number,
        "passport_expiry": passport_expiry,
        "endpoint_arn": endpoint_arn,
        "visa_records": visa_records if visa_records is not None else [],
    }


def _make_segment(
    destination: str = "DE",
    departure_date: str = "2029-09-15",
    arrival_date: str = "2029-09-16",
    is_layover: bool = False,
    flight_number: str = "DL100",
    origin: str = "ATL",
) -> dict:
    """Build a raw flight segment dict matching the Lambda event schema."""
    return {
        "flight_number": flight_number,
        "origin": origin,
        "destination": destination,
        "departure_date": departure_date,
        "arrival_date": arrival_date,
        "is_layover": is_layover,
    }


def _base_event(
    endpoint_arn: str,
    *,
    travelers: list[dict] | None = None,
    segments: list[dict] | None = None,
    primary_traveler: str = "1000001",
    confirmation_number: str = "DL-GRP-001",
    requirements_override: dict | None = None,
) -> dict:
    """Build a valid group Lambda event with sensible defaults and optional overrides."""
    event: dict = {
        "confirmation_number": confirmation_number,
        "primary_traveler": primary_traveler,
        "segments": segments if segments is not None else [_make_segment()],
        "travelers": (
            travelers
            if travelers is not None
            else [_make_traveler(endpoint_arn)]
        ),
    }
    if requirements_override is not None:
        event["requirements_override"] = requirements_override
    return event


class TestCleanGroupEvaluation:
    """Groups with compliant documents or no travelers produce OK status and no alerts."""

    def test_all_clean_travelers_send_no_alerts(self, endpoint_arns):
        ep1, ep2 = endpoint_arns
        travelers = [
            _make_traveler(ep1, skymiles_number="1000001", first_name="Alice"),
            _make_traveler(ep2, skymiles_number="1000002", first_name="Bob"),
        ]
        event = _base_event(ep1, travelers=travelers, primary_traveler="1000001")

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

    def test_empty_travelers_returns_ok_and_skips_group_notification(
        self, endpoint_arns
    ):
        ep1, _ = endpoint_arns
        event = _base_event(ep1, travelers=[], primary_traveler="1000001")
        calls = []
        orig_send_group = group_handler_mod.send_group_notification
        group_handler_mod.send_group_notification = lambda arn, res: calls.append(
            (arn, res)
        )

        try:
            response = group_handler(event, None)
        finally:
            group_handler_mod.send_group_notification = orig_send_group

        assert response["statusCode"] == 200
        assert response["body"]["total_alerts_sent"] == 0
        assert response["body"]["group_severity"] == "OK"
        assert response["body"]["traveler_results"] == []
        assert calls == []


class TestPassportAlerts:
    """Passport deficiencies persist PASSPORT alerts and notify affected travelers."""

    def test_expired_passport_persists_alert_and_sends_push(self, endpoint_arns):
        ep1, _ = endpoint_arns
        traveler = _make_traveler(ep1, passport_expiry="2020-01-01")
        event = _base_event(ep1, travelers=[traveler])
        push_calls = []
        orig_push = group_handler_mod.send_push_notification

        def _spy_push(payload):
            push_calls.append(payload)
            return orig_push(payload)

        group_handler_mod.send_push_notification = _spy_push
        try:
            response = group_handler(event, None)
        finally:
            group_handler_mod.send_push_notification = orig_push

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 1
        assert body["group_severity"] == "CRITICAL"
        assert body["traveler_results"][0]["passport_status"] == "CRITICAL"
        assert body["traveler_results"][0]["visa_status"] == "OK"
        assert body["traveler_results"][0]["alerts_sent"] == 1

        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 1
        assert items[0]["alert_type"] == "PASSPORT"
        assert items[0]["severity"] == "CRITICAL"
        assert items[0]["status"] == "ACTIVE"
        assert items[0]["itinerary_ref"] == "DL-GRP-001"
        assert "ttl" in items[0]

        assert len(push_calls) == 1
        assert push_calls[0].endpoint_arn == ep1
        assert push_calls[0].title == "Delta Concierge \u2014 Passport Alert"
        assert push_calls[0].push_data["alert_type"] == "PASSPORT"
        assert push_calls[0].push_data["severity"] == "CRITICAL"
        assert push_calls[0].push_data["confirmation_number"] == "DL-GRP-001"

    def test_missing_passport_triggers_critical(self, endpoint_arns):
        ep1, _ = endpoint_arns
        traveler = _make_traveler(ep1, passport_number=None, passport_expiry=None)
        event = _base_event(ep1, travelers=[traveler])

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["group_severity"] == "CRITICAL"
        assert response["body"]["traveler_results"][0]["passport_status"] == "CRITICAL"
        assert response["body"]["total_alerts_sent"] == 1

    def test_passport_below_country_minimum_triggers_critical(self, endpoint_arns):
        ep1, _ = endpoint_arns
        # 2 months after 2029-09-15 departure to DE (Schengen requires 3 months)
        traveler = _make_traveler(ep1, passport_expiry="2029-11-15")
        event = _base_event(ep1, travelers=[traveler])

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["group_severity"] == "CRITICAL"
        assert response["body"]["traveler_results"][0]["passport_status"] == "CRITICAL"

    def test_passport_expiring_within_six_months_triggers_info(self, endpoint_arns):
        ep1, _ = endpoint_arns
        # 5 months after 2029-09-15 departure to DE (meets 3-month min, within 6-month advisory)
        traveler = _make_traveler(ep1, passport_expiry="2030-02-15")
        event = _base_event(ep1, travelers=[traveler])

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["group_severity"] == "INFO"
        assert response["body"]["traveler_results"][0]["passport_status"] == "INFO"
        assert response["body"]["total_alerts_sent"] == 1


class TestVisaAlerts:
    """Visa deficiencies persist VISA alerts and respect transit/exemption rules."""

    def test_missing_visa_persists_alert_and_sends_push(self, endpoint_arns):
        ep1, _ = endpoint_arns
        traveler = _make_traveler(ep1, nationality="IN")
        event = _base_event(
            ep1,
            travelers=[traveler],
            segments=[_make_segment(destination="CN")],
        )
        push_calls = []
        orig_push = group_handler_mod.send_push_notification

        def _spy_push(payload):
            push_calls.append(payload)
            return orig_push(payload)

        group_handler_mod.send_push_notification = _spy_push
        try:
            response = group_handler(event, None)
        finally:
            group_handler_mod.send_push_notification = orig_push

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 1
        assert body["group_severity"] == "CRITICAL"
        assert body["traveler_results"][0]["passport_status"] == "OK"
        assert body["traveler_results"][0]["visa_status"] == "CRITICAL"

        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 1
        assert items[0]["alert_type"] == "VISA"
        assert "No visa on file for CN" in items[0]["reasons"]

        assert len(push_calls) == 1
        assert push_calls[0].title == "Delta Concierge \u2014 Visa Alert"
        assert push_calls[0].push_data["alert_type"] == "VISA"
        assert push_calls[0].push_data["severity"] == "CRITICAL"

    def test_valid_visa_on_file_produces_no_alert(self, endpoint_arns):
        ep1, _ = endpoint_arns
        visa = {
            "country_code": "CN",
            "visa_type": "TOURIST",
            "issue_date": "2028-01-01",
            "expiry_date": "2031-01-01",
            "visa_number": "V-CN-001",
        }
        traveler = _make_traveler(ep1, nationality="IN", visa_records=[visa])
        event = _base_event(
            ep1,
            travelers=[traveler],
            segments=[_make_segment(destination="CN")],
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["group_severity"] == "OK"
        assert response["body"]["total_alerts_sent"] == 0
        assert response["body"]["traveler_results"][0]["visa_status"] == "OK"

    def test_layover_requiring_transit_visa_triggers_critical(self, endpoint_arns):
        ep1, _ = endpoint_arns
        traveler = _make_traveler(ep1, nationality="IN")
        event = _base_event(
            ep1,
            travelers=[traveler],
            segments=[_make_segment(destination="CN", is_layover=True)],
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["traveler_results"][0]["visa_status"] == "CRITICAL"
        assert response["body"]["total_alerts_sent"] == 1

    def test_layover_without_transit_visa_requirement_produces_no_alert(
        self, endpoint_arns
    ):
        ep1, _ = endpoint_arns
        traveler = _make_traveler(ep1, nationality="IN")
        event = _base_event(
            ep1,
            travelers=[traveler],
            segments=[_make_segment(destination="DE", is_layover=True)],
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["traveler_results"][0]["visa_status"] == "OK"
        assert response["body"]["total_alerts_sent"] == 0

    def test_both_passport_and_visa_alerts_for_same_traveler(self, endpoint_arns):
        ep1, _ = endpoint_arns
        traveler = _make_traveler(ep1, nationality="IN", passport_expiry="2020-01-01")
        event = _base_event(
            ep1,
            travelers=[traveler],
            segments=[_make_segment(destination="CN")],
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["total_alerts_sent"] == 2
        assert body["traveler_results"][0]["passport_status"] == "CRITICAL"
        assert body["traveler_results"][0]["visa_status"] == "CRITICAL"
        assert body["traveler_results"][0]["alerts_sent"] == 2

        items = alert_store_mod.table.scan()["Items"]
        alert_types = {item["alert_type"] for item in items}
        assert alert_types == {"PASSPORT", "VISA"}


class TestMixedGroupAndIsolation:
    """Multi-traveler groups isolate alerts per member and aggregate severity."""

    def test_mixed_group_isolates_alerts_and_aggregates_severity(self, endpoint_arns):
        ep1, ep2 = endpoint_arns
        clean_traveler = _make_traveler(
            ep1, skymiles_number="1000001", first_name="Alice", nationality="US"
        )
        flagged_traveler = _make_traveler(
            ep2, skymiles_number="1000002", first_name="Raj", nationality="IN"
        )
        event = _base_event(
            ep1,
            travelers=[clean_traveler, flagged_traveler],
            segments=[_make_segment(destination="DE")],
            primary_traveler="1000001",
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["group_severity"] == "CRITICAL"
        assert body["total_alerts_sent"] == 1

        results_by_sm = {r["skymiles_number"]: r for r in body["traveler_results"]}
        assert results_by_sm["1000001"]["passport_status"] == "OK"
        assert results_by_sm["1000001"]["visa_status"] == "OK"
        assert results_by_sm["1000001"]["alerts_sent"] == 0

        assert results_by_sm["1000002"]["passport_status"] == "OK"
        assert results_by_sm["1000002"]["visa_status"] == "CRITICAL"
        assert results_by_sm["1000002"]["alerts_sent"] == 1

        items = alert_store_mod.table.scan()["Items"]
        assert len(items) == 1
        assert items[0]["skymiles_number"] == "1000002"

    def test_multi_segment_itinerary_computes_ttl_from_latest_arrival(
        self, endpoint_arns
    ):
        ep1, _ = endpoint_arns
        traveler = _make_traveler(ep1, nationality="IN")
        segments = [
            _make_segment(
                destination="DE",
                departure_date="2029-09-15",
                arrival_date="2029-09-16",
                is_layover=True,
                flight_number="DL100",
            ),
            _make_segment(
                destination="CN",
                departure_date="2029-09-24",
                arrival_date="2029-09-25",
                is_layover=False,
                flight_number="DL200",
                origin="FRA",
            ),
        ]
        event = _base_event(ep1, travelers=[traveler], segments=segments)

        group_handler(event, None)

        items = alert_store_mod.table.scan()["Items"]
        expected_dt = datetime.combine(
            date(2029, 9, 25), datetime.min.time()
        ) + timedelta(days=30)
        assert int(items[0]["ttl"]) == int(expected_dt.timestamp())


class TestRequirementsOverride:
    """requirements_override merges custom country rules over default COUNTRY_REQUIREMENTS."""

    def test_override_waiving_visa_suppresses_alert(self, endpoint_arns):
        ep1, _ = endpoint_arns
        traveler = _make_traveler(ep1, nationality="IN")
        event = _base_event(
            ep1,
            travelers=[traveler],
            segments=[_make_segment(destination="CN")],
            requirements_override={
                "CN": {
                    "country_code": "CN",
                    "requires_visa": False,
                    "transit_visa_required": False,
                    "passport_validity_months": 6,
                    "visa_exempt_nationalities": [],
                }
            },
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["group_severity"] == "OK"
        assert response["body"]["total_alerts_sent"] == 0
        assert response["body"]["traveler_results"][0]["visa_status"] == "OK"

    def test_override_stricter_passport_validity_triggers_alert(self, endpoint_arns):
        ep1, _ = endpoint_arns
        # 7.5 months after 2029-09-15: passes default DE 3-month rule, fails 12-month override
        traveler = _make_traveler(ep1, nationality="US", passport_expiry="2030-05-01")
        event = _base_event(
            ep1,
            travelers=[traveler],
            segments=[_make_segment(destination="DE")],
            requirements_override={
                "DE": {
                    "requires_visa": False,
                    "passport_validity_months": 12,
                }
            },
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["group_severity"] == "CRITICAL"
        assert response["body"]["traveler_results"][0]["passport_status"] == "CRITICAL"

    def test_override_with_minimal_fields_applies_defaults(self, endpoint_arns):
        ep1, _ = endpoint_arns
        traveler = _make_traveler(ep1, nationality="US")
        event = _base_event(
            ep1,
            travelers=[traveler],
            segments=[_make_segment(destination="ZZ")],
            requirements_override={"ZZ": {}},
        )

        response = group_handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["traveler_results"][0]["visa_status"] == "CRITICAL"
        assert response["body"]["total_alerts_sent"] == 1


class TestPrimaryTravelerNotification:
    """Group summary notification targets the primary traveler when present."""

    def test_sends_group_notification_to_primary_traveler(self, endpoint_arns):
        ep1, ep2 = endpoint_arns
        travelers = [
            _make_traveler(ep1, skymiles_number="1000001", first_name="Alice"),
            _make_traveler(ep2, skymiles_number="1000002", first_name="Bob"),
        ]
        event = _base_event(ep1, travelers=travelers, primary_traveler="1000002")
        group_calls = []
        orig_send_group = group_handler_mod.send_group_notification

        def _spy_group(arn, result):
            group_calls.append((arn, result))
            return orig_send_group(arn, result)

        group_handler_mod.send_group_notification = _spy_group
        try:
            response = group_handler(event, None)
        finally:
            group_handler_mod.send_group_notification = orig_send_group

        assert response["statusCode"] == 200
        assert len(group_calls) == 1
        assert group_calls[0][0] == ep2
        assert group_calls[0][1].confirmation_number == "DL-GRP-001"

    def test_skips_group_notification_when_primary_traveler_not_found(
        self, endpoint_arns
    ):
        ep1, _ = endpoint_arns
        event = _base_event(ep1, primary_traveler="UNKNOWN-SM")
        group_calls = []
        orig_send_group = group_handler_mod.send_group_notification
        group_handler_mod.send_group_notification = lambda arn, res: group_calls.append(
            (arn, res)
        )

        try:
            response = group_handler(event, None)
        finally:
            group_handler_mod.send_group_notification = orig_send_group

        assert response["statusCode"] == 200
        assert group_calls == []

    def test_persists_alerts_without_push_when_traveler_lookup_returns_none(
        self, endpoint_arns
    ):
        ep1, _ = endpoint_arns
        traveler = _make_traveler(ep1, nationality="IN", passport_expiry="2020-01-01")
        event = _base_event(
            ep1,
            travelers=[traveler],
            segments=[_make_segment(destination="CN")],
        )
        push_calls = []
        group_calls = []
        orig_find = group_handler_mod._find_traveler
        orig_push = group_handler_mod.send_push_notification
        orig_group = group_handler_mod.send_group_notification

        group_handler_mod._find_traveler = lambda group, sm: None
        group_handler_mod.send_push_notification = lambda payload: push_calls.append(
            payload
        )
        group_handler_mod.send_group_notification = lambda arn, res: group_calls.append(
            (arn, res)
        )

        try:
            response = group_handler(event, None)
        finally:
            group_handler_mod._find_traveler = orig_find
            group_handler_mod.send_push_notification = orig_push
            group_handler_mod.send_group_notification = orig_group

        assert response["statusCode"] == 200
        assert response["body"]["total_alerts_sent"] == 2
        assert push_calls == []
        assert group_calls == []
        items = alert_store_mod.table.scan()["Items"]
        assert {item["alert_type"] for item in items} == {"PASSPORT", "VISA"}


class TestGroupParsingAndLookupHelpers:
    """Internal deserialization and traveler lookup helpers handle edge cases."""

    def test_parse_group_itinerary_defaults_and_fields(self, endpoint_arns):
        ep1, _ = endpoint_arns
        raw_event = {
            "confirmation_number": "DL-PARSE-1",
            "primary_traveler": "1000001",
            "segments": [
                {
                    "flight_number": "DL10",
                    "origin": "JFK",
                    "destination": "DE",
                    "departure_date": "2029-10-01",
                    "arrival_date": "2029-10-02",
                },
                {
                    "flight_number": "DL20",
                    "origin": "FRA",
                    "destination": "CN",
                    "departure_date": "2029-10-02",
                    "arrival_date": "2029-10-03",
                    "is_layover": True,
                },
            ],
            "travelers": [
                _make_traveler(
                    ep1,
                    skymiles_number="1000001",
                    visa_records=[
                        {
                            "country_code": "CN",
                            "visa_type": "BUSINESS",
                            "issue_date": "2028-01-01",
                            "expiry_date": "2031-01-01",
                            "visa_number": "V999",
                        }
                    ],
                )
            ],
        }

        group = _parse_group_itinerary(raw_event)

        assert isinstance(group, GroupItinerary)
        assert group.confirmation_number == "DL-PARSE-1"
        assert group.primary_traveler == "1000001"
        assert len(group.segments) == 2
        assert group.segments[0].is_layover is False
        assert group.segments[1].is_layover is True
        assert group.segments[0].departure_date == date(2029, 10, 1)
        assert len(group.travelers) == 1
        assert len(group.travelers[0].visa_records) == 1
        assert group.travelers[0].visa_records[0].visa_number == "V999"

    def test_find_traveler_matches_and_returns_none_when_missing(self, endpoint_arns):
        ep1, ep2 = endpoint_arns
        event = _base_event(
            ep1,
            travelers=[
                _make_traveler(ep1, skymiles_number="1000001", first_name="Alice"),
                _make_traveler(ep2, skymiles_number="1000002", first_name="Bob"),
            ],
        )
        group = _parse_group_itinerary(event)

        first = _find_traveler(group, "1000001")
        second = _find_traveler(group, "1000002")
        missing = _find_traveler(group, "9999999")

        assert first is not None and first.first_name == "Alice"
        assert second is not None and second.first_name == "Bob"
        assert missing is None
