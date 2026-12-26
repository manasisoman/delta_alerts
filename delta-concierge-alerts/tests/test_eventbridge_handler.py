"""Tests for the EventBridge ItineraryChanged handler."""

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

def _base_event(
    endpoint_arn: str,
    *,
    change_type: str | None = "DATE_CHANGE",
    skymiles_number: str = "1234567890",
    nationality: str = "US",
    passport_expiry: str | None = "2032-01-01",
    visa_records: list[dict] | None = None,
    confirmation_number: str = "DL-TEST",
    segments: list[dict] | None = None,
) -> dict:
    """Build a valid EventBridge ItineraryChanged event with sensible defaults."""
    detail: dict = {
        "profile": {
            "skymiles_number": skymiles_number,
            "first_name": "Test",
            "last_name": "User",
            "nationality": nationality,
            "passport_number": "P999999",
            "passport_expiry": passport_expiry,
            "endpoint_arn": endpoint_arn,
            "visa_records": visa_records if visa_records is not None else [],
        },
        "itinerary": {
            "confirmation_number": confirmation_number,
            "segments": segments
            if segments is not None
            else [
                {
                    "flight_number": "DL200",
                    "origin": "ATL",
                    "destination": "DE",
                    "departure_date": "2030-06-15",
                    "arrival_date": "2030-06-16",
                    "is_layover": False,
                }
            ],
        },
    }
    if change_type is not None:
        detail["change_type"] = change_type

    return {
        "source": "delta.booking-system",
        "detail-type": "ItineraryChanged",
        "detail": detail,
    }


def _seed_alert(
    skymiles_number: str = "1234567890",
    alert_id: str = "stale-001",
    itinerary_ref: str = "DL-TEST",
    status: str = AlertStatus.ACTIVE.value,
    alert_type: str = AlertType.VISA.value,
) -> None:
    """Insert an alert record directly into the mocked DynamoDB table."""
    alert_store_mod.table.put_item(
        Item={
            "skymiles_number": skymiles_number,
            "alert_id": alert_id,
            "alert_type": alert_type,
            "severity": AlertSeverity.CRITICAL.value,
            "reasons": ["Stale alert reason"],
            "created_at": "2030-01-01T00:00:00",
            "itinerary_ref": itinerary_ref,
            "status": status,
        }
    )


# ------------------------------------------------------------------
# Tests
# ------------------------------------------------------------------

class TestEventBridgeHappyPath:
    """Clean itinerary changes return HTTP 200 with expected response structure."""

    def test_clean_traveler_returns_200_with_zero_alerts(self, endpoint_arn):
        """Valid US traveler to DE with no prior alerts resolves 0 and sends 0."""
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["change_type"] == "DATE_CHANGE"
        assert body["resolved_alerts"] == 0
        eval_result = body["evaluation_result"]
        assert eval_result["statusCode"] == 200
        assert eval_result["body"]["passport_status"] == "OK"
        assert eval_result["body"]["visa_status"] == "OK"
        assert eval_result["body"]["alerts_sent"] == 0

    def test_missing_change_type_defaults_to_unknown(self, endpoint_arn):
        """When detail omits change_type, response reports 'UNKNOWN'."""
        event = _base_event(endpoint_arn, change_type=None)

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["change_type"] == "UNKNOWN"

    @pytest.mark.parametrize(
        "change_type",
        ["DATE_CHANGE", "SEGMENT_ADDED", "SEGMENT_REMOVED", "ROUTE_CHANGE"],
    )
    def test_supported_change_types_echoed_in_response(self, endpoint_arn, change_type):
        """Each documented EventBridge change_type is returned verbatim."""
        event = _base_event(endpoint_arn, change_type=change_type)

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["change_type"] == change_type


class TestStaleAlertResolution:
    """Stale alerts matching the changed itinerary are auto-resolved before re-evaluation."""

    def test_resolves_active_and_acknowledged_alerts_for_itinerary(self, endpoint_arn):
        """Both ACTIVE and ACKNOWLEDGED alerts for the booking are marked RESOLVED."""
        _seed_alert(alert_id="a1", status=AlertStatus.ACTIVE.value)
        _seed_alert(alert_id="a2", status=AlertStatus.ACKNOWLEDGED.value)
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["resolved_alerts"] == 2

        for alert_id in ("a1", "a2"):
            item = alert_store_mod.table.get_item(
                Key={"skymiles_number": "1234567890", "alert_id": alert_id}
            )["Item"]
            assert item["status"] == AlertStatus.RESOLVED.value
            assert item["resolution"] == "Auto-resolved: itinerary changed, re-evaluating"
            assert "resolved_at" in item

    def test_already_resolved_alerts_are_not_counted(self, endpoint_arn):
        """Previously RESOLVED alerts are skipped and not included in resolved_alerts."""
        _seed_alert(alert_id="already-done", status=AlertStatus.RESOLVED.value)
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["resolved_alerts"] == 0

    def test_other_itinerary_alerts_for_same_member_remain_active(self, endpoint_arn):
        """Alerts belonging to a different confirmation_number stay ACTIVE."""
        _seed_alert(alert_id="match", itinerary_ref="DL-TEST", status=AlertStatus.ACTIVE.value)
        _seed_alert(alert_id="other", itinerary_ref="DL-OTHER", status=AlertStatus.ACTIVE.value)
        event = _base_event(endpoint_arn, confirmation_number="DL-TEST")

        response = handler(event, None)

        assert response["body"]["resolved_alerts"] == 1
        other_item = alert_store_mod.table.get_item(
            Key={"skymiles_number": "1234567890", "alert_id": "other"}
        )["Item"]
        assert other_item["status"] == AlertStatus.ACTIVE.value

    def test_other_member_alerts_for_same_itinerary_remain_active(self, endpoint_arn):
        """Alerts belonging to a different SkyMiles member on the same booking stay ACTIVE."""
        _seed_alert(skymiles_number="1234567890", alert_id="member-a", itinerary_ref="DL-TEST")
        _seed_alert(skymiles_number="9999999999", alert_id="member-b", itinerary_ref="DL-TEST")
        event = _base_event(endpoint_arn, skymiles_number="1234567890", confirmation_number="DL-TEST")

        response = handler(event, None)

        assert response["body"]["resolved_alerts"] == 1
        other_member_item = alert_store_mod.table.get_item(
            Key={"skymiles_number": "9999999999", "alert_id": "member-b"}
        )["Item"]
        assert other_member_item["status"] == AlertStatus.ACTIVE.value


class TestItineraryChangeReevaluation:
    """Updated itineraries are re-evaluated and new alerts persisted when issues exist."""

    def test_route_change_to_visa_required_country_creates_new_alert(self, endpoint_arn):
        """ROUTE_CHANGE to CN for IN national resolves old alert and creates new VISA alert."""
        _seed_alert(alert_id="old-alert", status=AlertStatus.ACTIVE.value)
        event = _base_event(
            endpoint_arn,
            change_type="ROUTE_CHANGE",
            nationality="IN",
            segments=[
                {
                    "flight_number": "DL100",
                    "origin": "JFK",
                    "destination": "CN",
                    "departure_date": "2030-06-15",
                    "arrival_date": "2030-06-16",
                    "is_layover": False,
                }
            ],
        )

        response = handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["resolved_alerts"] == 1
        assert body["evaluation_result"]["body"]["visa_status"] == "CRITICAL"
        assert body["evaluation_result"]["body"]["alerts_sent"] == 1

        items = alert_store_mod.table.scan()["Items"]
        old_item = next(i for i in items if i["alert_id"] == "old-alert")
        new_items = [i for i in items if i["alert_id"] != "old-alert"]
        assert old_item["status"] == AlertStatus.RESOLVED.value
        assert len(new_items) == 1
        assert new_items[0]["status"] == AlertStatus.ACTIVE.value
        assert new_items[0]["alert_type"] == AlertType.VISA.value

    def test_segment_removed_clears_alert_without_creating_new_one(self, endpoint_arn):
        """Removing a problematic segment resolves the stale alert and sends 0 new alerts."""
        _seed_alert(alert_id="stale-cn-visa", status=AlertStatus.ACTIVE.value)
        event = _base_event(
            endpoint_arn,
            change_type="SEGMENT_REMOVED",
            nationality="US",
        )

        response = handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["resolved_alerts"] == 1
        assert body["evaluation_result"]["body"]["alerts_sent"] == 0
        assert body["evaluation_result"]["body"]["visa_status"] == "OK"

    def test_layover_added_requiring_transit_visa_triggers_critical_alert(self, endpoint_arn):
        """Adding a CN layover for an IN national without a visa triggers a CRITICAL visa alert."""
        event = _base_event(
            endpoint_arn,
            change_type="SEGMENT_ADDED",
            nationality="IN",
            segments=[
                {
                    "flight_number": "DL101",
                    "origin": "SEA",
                    "destination": "CN",
                    "departure_date": "2030-06-15",
                    "arrival_date": "2030-06-16",
                    "is_layover": True,
                },
                {
                    "flight_number": "DL102",
                    "origin": "CN",
                    "destination": "JP",
                    "departure_date": "2030-06-16",
                    "arrival_date": "2030-06-16",
                    "is_layover": False,
                },
            ],
        )

        response = handler(event, None)

        assert response["statusCode"] == 200
        eval_body = response["body"]["evaluation_result"]["body"]
        assert eval_body["visa_status"] == "CRITICAL"
        assert eval_body["alerts_sent"] >= 1

    def test_date_change_below_passport_validity_minimum_triggers_passport_alert(self, endpoint_arn):
        """DATE_CHANGE leaving <3 months passport validity for DE triggers a CRITICAL passport alert."""
        event = _base_event(
            endpoint_arn,
            change_type="DATE_CHANGE",
            nationality="US",
            passport_expiry="2030-08-01",
        )

        response = handler(event, None)

        assert response["statusCode"] == 200
        eval_body = response["body"]["evaluation_result"]["body"]
        assert eval_body["passport_status"] == "CRITICAL"
        assert eval_body["visa_status"] == "OK"
        assert eval_body["alerts_sent"] == 1


class TestMalformedEvent:
    """Missing required top-level or detail keys raise KeyError."""

    def test_missing_detail_raises_key_error(self):
        """Event envelope without 'detail' fails fast with KeyError."""
        event = {"source": "delta.booking-system", "detail-type": "ItineraryChanged"}

        with pytest.raises(KeyError):
            handler(event, None)

    def test_missing_profile_raises_key_error(self, endpoint_arn):
        """Detail without 'profile' fails fast with KeyError."""
        event = _base_event(endpoint_arn)
        del event["detail"]["profile"]

        with pytest.raises(KeyError):
            handler(event, None)

    def test_missing_itinerary_raises_key_error(self, endpoint_arn):
        """Detail without 'itinerary' fails fast with KeyError."""
        event = _base_event(endpoint_arn)
        del event["detail"]["itinerary"]

        with pytest.raises(KeyError):
            handler(event, None)
