"""Unit and integration tests for the EventBridge ItineraryChanged handler."""

import boto3
import moto
import pytest

import src.services.alert_store as alert_store_mod
import src.services.notification_service as notif_mod
from src.handlers.eventbridge_handler import handler
from src.models.types import AlertSeverity, AlertStatus, AlertType


# ------------------------------------------------------------------
# Fixtures
# ------------------------------------------------------------------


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


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


def _seed_alert(
    skymiles_number: str = "1234567890",
    alert_id: str = "alert-001",
    itinerary_ref: str = "DL-TEST",
    status: str = AlertStatus.ACTIVE.value,
) -> None:
    """Insert a minimal alert record into the mocked DynamoDB table."""
    alert_store_mod.table.put_item(
        Item={
            "skymiles_number": skymiles_number,
            "alert_id": alert_id,
            "alert_type": AlertType.VISA.value,
            "severity": AlertSeverity.CRITICAL.value,
            "reasons": ["Stale alert reason"],
            "created_at": "2030-01-01T00:00:00",
            "itinerary_ref": itinerary_ref,
            "status": status,
        }
    )


def _base_event(endpoint_arn: str, **overrides) -> dict:
    """Build a valid EventBridge ItineraryChanged event envelope.

    Keyword overrides are applied to ``detail`` keys (``change_type``,
    ``requirements_override``), ``detail["profile"]`` keys, or
    ``detail["itinerary"]`` keys.
    """
    event = {
        "source": "delta.booking-system",
        "detail-type": "ItineraryChanged",
        "detail": {
            "change_type": "ROUTE_CHANGE",
            "profile": {
                "skymiles_number": "1234567890",
                "first_name": "Test",
                "last_name": "User",
                "nationality": "IN",
                "passport_number": "P999999",
                "passport_expiry": "2035-01-01",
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
                        "departure_date": "2030-09-15",
                        "arrival_date": "2030-09-16",
                        "is_layover": False,
                    }
                ],
            },
            "requirements_override": None,
        },
    }
    detail = event["detail"]
    for key, val in overrides.items():
        if key in detail:
            detail[key] = val
        elif key in detail["profile"]:
            detail["profile"][key] = val
        elif key in detail["itinerary"]:
            detail["itinerary"][key] = val
    return event


# ------------------------------------------------------------------
# End-to-end itinerary change handling
# ------------------------------------------------------------------


class TestItineraryChangedEndToEnd:
    """EventBridge events resolve stale alerts and re-evaluate the updated itinerary."""

    def test_resolves_stale_alerts_and_creates_new_alerts(self, endpoint_arn):
        _seed_alert(alert_id="stale-001", status=AlertStatus.ACTIVE.value)
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["change_type"] == "ROUTE_CHANGE"
        assert body["resolved_alerts"] == 1
        assert body["evaluation_result"]["statusCode"] == 200
        assert body["evaluation_result"]["body"]["visa_status"] == "CRITICAL"
        assert body["evaluation_result"]["body"]["alerts_sent"] >= 1

        stale_item = alert_store_mod.table.get_item(
            Key={"skymiles_number": "1234567890", "alert_id": "stale-001"}
        )["Item"]
        assert stale_item["status"] == AlertStatus.RESOLVED.value
        assert (
            stale_item["resolution"]
            == "Auto-resolved: itinerary changed, re-evaluating"
        )
        assert "resolved_at" in stale_item

        all_items = alert_store_mod.table.scan()["Items"]
        active_items = [i for i in all_items if i["status"] == AlertStatus.ACTIVE.value]
        assert len(active_items) == 1
        assert active_items[0]["alert_type"] == AlertType.VISA.value

    def test_clean_updated_itinerary_resolves_stale_without_new_alerts(
        self, endpoint_arn
    ):
        _seed_alert(alert_id="stale-002", status=AlertStatus.ACTIVE.value)
        event = _base_event(
            endpoint_arn,
            nationality="US",
            segments=[
                {
                    "flight_number": "DL200",
                    "origin": "ATL",
                    "destination": "DE",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": False,
                }
            ],
        )

        response = handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["resolved_alerts"] == 1
        eval_body = body["evaluation_result"]["body"]
        assert eval_body["passport_status"] == "OK"
        assert eval_body["visa_status"] == "OK"
        assert eval_body["alerts_sent"] == 0

    def test_no_existing_alerts_returns_zero_resolved(self, endpoint_arn):
        event = _base_event(
            endpoint_arn,
            nationality="US",
            segments=[
                {
                    "flight_number": "DL200",
                    "origin": "ATL",
                    "destination": "DE",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": False,
                }
            ],
        )

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["resolved_alerts"] == 0
        assert response["body"]["evaluation_result"]["body"]["alerts_sent"] == 0


# ------------------------------------------------------------------
# Stale alert resolution scoping
# ------------------------------------------------------------------


class TestStaleAlertResolutionScope:
    """Only ACTIVE and ACKNOWLEDGED alerts for the affected member and booking are resolved."""

    def test_resolves_both_active_and_acknowledged_alerts(self, endpoint_arn):
        _seed_alert(alert_id="a-active", status=AlertStatus.ACTIVE.value)
        _seed_alert(alert_id="a-ack", status=AlertStatus.ACKNOWLEDGED.value)
        event = _base_event(
            endpoint_arn,
            nationality="US",
            segments=[
                {
                    "flight_number": "DL200",
                    "origin": "ATL",
                    "destination": "DE",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": False,
                }
            ],
        )

        response = handler(event, None)

        assert response["body"]["resolved_alerts"] == 2
        for alert_id in ("a-active", "a-ack"):
            item = alert_store_mod.table.get_item(
                Key={"skymiles_number": "1234567890", "alert_id": alert_id}
            )["Item"]
            assert item["status"] == AlertStatus.RESOLVED.value

    def test_leaves_other_itineraries_members_and_resolved_alerts_untouched(
        self, endpoint_arn
    ):
        _seed_alert(
            skymiles_number="1234567890",
            alert_id="same-booking-active",
            itinerary_ref="DL-TEST",
            status=AlertStatus.ACTIVE.value,
        )
        _seed_alert(
            skymiles_number="1234567890",
            alert_id="same-booking-already-resolved",
            itinerary_ref="DL-TEST",
            status=AlertStatus.RESOLVED.value,
        )
        _seed_alert(
            skymiles_number="1234567890",
            alert_id="other-booking-active",
            itinerary_ref="DL-OTHER",
            status=AlertStatus.ACTIVE.value,
        )
        _seed_alert(
            skymiles_number="9999999999",
            alert_id="other-member-active",
            itinerary_ref="DL-TEST",
            status=AlertStatus.ACTIVE.value,
        )
        event = _base_event(
            endpoint_arn,
            nationality="US",
            segments=[
                {
                    "flight_number": "DL200",
                    "origin": "ATL",
                    "destination": "DE",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": False,
                }
            ],
        )

        response = handler(event, None)

        assert response["body"]["resolved_alerts"] == 1

        other_booking = alert_store_mod.table.get_item(
            Key={"skymiles_number": "1234567890", "alert_id": "other-booking-active"}
        )["Item"]
        assert other_booking["status"] == AlertStatus.ACTIVE.value

        other_member = alert_store_mod.table.get_item(
            Key={"skymiles_number": "9999999999", "alert_id": "other-member-active"}
        )["Item"]
        assert other_member["status"] == AlertStatus.ACTIVE.value


# ------------------------------------------------------------------
# Change type handling
# ------------------------------------------------------------------


class TestChangeTypeHandling:
    """change_type is echoed in the response and defaults to UNKNOWN when absent."""

    def test_missing_change_type_defaults_to_unknown(self, endpoint_arn):
        event = _base_event(endpoint_arn)
        del event["detail"]["change_type"]

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["change_type"] == "UNKNOWN"

    @pytest.mark.parametrize(
        "change_type",
        ["DATE_CHANGE", "SEGMENT_ADDED", "SEGMENT_REMOVED", "ROUTE_CHANGE"],
    )
    def test_preserves_supported_change_types(self, endpoint_arn, change_type):
        event = _base_event(endpoint_arn, change_type=change_type)

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["change_type"] == change_type


# ------------------------------------------------------------------
# Itinerary change evaluation scenarios
# ------------------------------------------------------------------


class TestItineraryChangeScenarios:
    """Re-evaluation reflects layover transit visa and passport validity changes."""

    def test_segment_added_layover_requiring_transit_visa(self, endpoint_arn):
        event = _base_event(
            endpoint_arn,
            change_type="SEGMENT_ADDED",
            nationality="IN",
            segments=[
                {
                    "flight_number": "DL300",
                    "origin": "SEA",
                    "destination": "CN",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": True,
                },
                {
                    "flight_number": "DL301",
                    "origin": "CN",
                    "destination": "JP",
                    "departure_date": "2030-09-16",
                    "arrival_date": "2030-09-17",
                    "is_layover": False,
                },
            ],
        )

        response = handler(event, None)

        assert response["statusCode"] == 200
        eval_body = response["body"]["evaluation_result"]["body"]
        assert eval_body["visa_status"] == "CRITICAL"
        assert eval_body["alerts_sent"] >= 1

    def test_date_change_within_passport_validity_limit_triggers_critical(
        self, endpoint_arn
    ):
        event = _base_event(
            endpoint_arn,
            change_type="DATE_CHANGE",
            nationality="US",
            passport_expiry="2030-11-01",
            segments=[
                {
                    "flight_number": "DL400",
                    "origin": "ATL",
                    "destination": "DE",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": False,
                }
            ],
        )

        response = handler(event, None)

        assert response["statusCode"] == 200
        eval_body = response["body"]["evaluation_result"]["body"]
        assert eval_body["passport_status"] == "CRITICAL"
        assert eval_body["alerts_sent"] >= 1


# ------------------------------------------------------------------
# Malformed event handling
# ------------------------------------------------------------------


class TestMalformedEvents:
    """Missing required EventBridge envelope keys raise KeyError."""

    def test_missing_detail_raises_key_error(self):
        event = {
            "source": "delta.booking-system",
            "detail-type": "ItineraryChanged",
        }

        with pytest.raises(KeyError):
            handler(event, None)

    def test_missing_skymiles_number_raises_key_error(self, endpoint_arn):
        event = _base_event(endpoint_arn)
        del event["detail"]["profile"]["skymiles_number"]

        with pytest.raises(KeyError):
            handler(event, None)

    def test_missing_confirmation_number_raises_key_error(self, endpoint_arn):
        event = _base_event(endpoint_arn)
        del event["detail"]["itinerary"]["confirmation_number"]

        with pytest.raises(KeyError):
            handler(event, None)
