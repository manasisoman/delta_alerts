"""Critical-path tests for the EventBridge ItineraryChanged handler."""

import boto3
import moto
import pytest
from moto.core import DEFAULT_ACCOUNT_ID
from moto.sns.models import sns_backends

import src.services.alert_store as alert_store_mod
import src.services.notification_service as notif_mod
from src.handlers.eventbridge_handler import handler
from src.models.types import AlertSeverity, AlertStatus, AlertType, AlertRecord
from src.services.alert_store import save_alert

SKYMILES = "1234567890"
CONFIRMATION = "DL-CHANGE"
AUTO_RESOLUTION = "Auto-resolved: itinerary changed, re-evaluating"

# Made-up country codes keep tests isolated from real COUNTRY_REQUIREMENTS.
REQUIREMENTS_OVERRIDE = {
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
}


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
            Name="TestApp", Platform="GCM",
            Attributes={"PlatformCredential": "fake"},
        )["PlatformApplicationArn"]
        endpoint_arn = sns.create_platform_endpoint(
            PlatformApplicationArn=app_arn, Token="fake-token",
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


def _segment(**overrides) -> dict:
    """Build a valid itinerary segment with optional field overrides."""
    segment = {
        "flight_number": "DL100",
        "origin": "ATL",
        "destination": "XA",
        "departure_date": "2030-06-01",
        "arrival_date": "2030-06-02",
        "is_layover": False,
    }
    segment.update(overrides)
    return segment


def _base_event(endpoint_arn: str, segments: list[dict] | None = None, **overrides) -> dict:
    """Build a valid EventBridge ItineraryChanged envelope.

    ``overrides`` keys matching profile fields update the profile; ``change_type``
    updates the detail.  Defaults describe a clean US traveler flying to XA.
    """
    detail = {
        "profile": {
            "skymiles_number": SKYMILES,
            "first_name": "Test",
            "last_name": "User",
            "nationality": "US",
            "passport_number": "P999999",
            "passport_expiry": "2040-01-01",
            "endpoint_arn": endpoint_arn,
            "visa_records": [],
        },
        "itinerary": {
            "confirmation_number": CONFIRMATION,
            "segments": segments if segments is not None else [_segment()],
        },
        "requirements_override": REQUIREMENTS_OVERRIDE,
        "change_type": "DATE_CHANGE",
    }
    for key, val in overrides.items():
        if key in detail["profile"]:
            detail["profile"][key] = val
        else:
            detail[key] = val
    return {
        "source": "delta.booking-system",
        "detail-type": "ItineraryChanged",
        "detail": detail,
    }


def _seed_alert(
    alert_id: str,
    skymiles_number: str = SKYMILES,
    itinerary_ref: str = CONFIRMATION,
    status: AlertStatus = AlertStatus.ACTIVE,
) -> None:
    """Persist a pre-existing alert directly to the mocked table."""
    save_alert(
        AlertRecord(
            alert_id=alert_id,
            skymiles_number=skymiles_number,
            alert_type=AlertType.PASSPORT,
            severity=AlertSeverity.WARNING,
            reasons=["Old reason"],
            created_at="2030-01-01T00:00:00",
            itinerary_ref=itinerary_ref,
            status=status,
        )
    )


def _get_item(alert_id: str, skymiles_number: str = SKYMILES) -> dict:
    return alert_store_mod.table.get_item(
        Key={"skymiles_number": skymiles_number, "alert_id": alert_id}
    )["Item"]


def _all_items() -> list[dict]:
    return alert_store_mod.table.scan()["Items"]


def _pushed_messages(endpoint_arn: str) -> list:
    backend = sns_backends[DEFAULT_ACCOUNT_ID]["us-east-1"]
    return list(backend.platform_endpoints[endpoint_arn].messages.values())


class TestHappyPath:
    """A clean itinerary change returns 200 with no resolved or new alerts."""

    def test_response_shape_for_clean_traveler(self, endpoint_arn):
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response == {
            "statusCode": 200,
            "body": {
                "change_type": "DATE_CHANGE",
                "resolved_alerts": 0,
                "evaluation_result": {
                    "statusCode": 200,
                    "body": {
                        "alerts_sent": 0,
                        "passport_status": "OK",
                        "visa_status": "OK",
                    },
                },
            },
        }

    def test_no_alerts_persisted_or_pushed(self, endpoint_arn):
        event = _base_event(endpoint_arn)

        handler(event, None)

        assert _all_items() == []
        assert _pushed_messages(endpoint_arn) == []


class TestChangeType:
    """change_type is echoed back, defaulting to UNKNOWN when absent."""

    @pytest.mark.parametrize(
        "change_type",
        ["DATE_CHANGE", "SEGMENT_ADDED", "SEGMENT_REMOVED", "ROUTE_CHANGE"],
    )
    def test_change_type_echoed(self, endpoint_arn, change_type):
        event = _base_event(endpoint_arn, change_type=change_type)

        response = handler(event, None)

        assert response["body"]["change_type"] == change_type

    def test_missing_change_type_defaults_to_unknown(self, endpoint_arn):
        event = _base_event(endpoint_arn)
        del event["detail"]["change_type"]

        response = handler(event, None)

        assert response["body"]["change_type"] == "UNKNOWN"
        assert response["statusCode"] == 200


class TestStaleAlertResolution:
    """Only ACTIVE/ACKNOWLEDGED alerts for this member and itinerary are resolved."""

    def test_active_alert_resolved(self, endpoint_arn):
        _seed_alert("old-active", status=AlertStatus.ACTIVE)
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response["body"]["resolved_alerts"] == 1
        item = _get_item("old-active")
        assert item["status"] == AlertStatus.RESOLVED.value
        assert item["resolution"] == AUTO_RESOLUTION
        assert "resolved_at" in item

    def test_acknowledged_alert_resolved(self, endpoint_arn):
        _seed_alert("old-ack", status=AlertStatus.ACKNOWLEDGED)
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response["body"]["resolved_alerts"] == 1
        assert _get_item("old-ack")["status"] == AlertStatus.RESOLVED.value

    def test_multiple_alerts_counted(self, endpoint_arn):
        _seed_alert("old-1", status=AlertStatus.ACTIVE)
        _seed_alert("old-2", status=AlertStatus.ACKNOWLEDGED)
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response["body"]["resolved_alerts"] == 2

    @pytest.mark.parametrize("status", [AlertStatus.RESOLVED, AlertStatus.EXPIRED])
    def test_terminal_status_alerts_untouched(self, endpoint_arn, status):
        _seed_alert("old-terminal", status=status)
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response["body"]["resolved_alerts"] == 0
        item = _get_item("old-terminal")
        assert item["status"] == status.value
        assert "resolution" not in item

    def test_other_itinerary_alert_untouched(self, endpoint_arn):
        _seed_alert("other-itin", itinerary_ref="DL-OTHER")
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response["body"]["resolved_alerts"] == 0
        assert _get_item("other-itin")["status"] == AlertStatus.ACTIVE.value

    def test_other_member_alert_untouched(self, endpoint_arn):
        _seed_alert("other-member", skymiles_number="5555555555")
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response["body"]["resolved_alerts"] == 0
        assert _get_item("other-member", "5555555555")["status"] == AlertStatus.ACTIVE.value


class TestReEvaluation:
    """The updated itinerary is re-evaluated and new alerts replace stale ones."""

    def test_new_alert_created_after_resolving_stale(self, endpoint_arn):
        _seed_alert("old-active")
        event = _base_event(endpoint_arn, nationality="IN")

        response = handler(event, None)

        body = response["body"]
        assert body["resolved_alerts"] == 1
        assert body["evaluation_result"]["body"]["visa_status"] == "CRITICAL"
        assert body["evaluation_result"]["body"]["alerts_sent"] == 1
        active = [i for i in _all_items() if i["status"] == AlertStatus.ACTIVE.value]
        assert len(active) == 1
        assert active[0]["alert_type"] == AlertType.VISA.value
        assert active[0]["itinerary_ref"] == CONFIRMATION
        assert "No visa on file for XA" in active[0]["reasons"]
        assert len(_pushed_messages(endpoint_arn)) == 1

    def test_date_change_past_passport_validity_triggers_alert(self, endpoint_arn):
        segments = [_segment(departure_date="2039-12-01", arrival_date="2039-12-02")]
        event = _base_event(endpoint_arn, segments=segments)

        response = handler(event, None)

        result = response["body"]["evaluation_result"]["body"]
        assert result["passport_status"] == "CRITICAL"
        assert result["alerts_sent"] == 1

    def test_segment_added_with_transit_visa_layover_triggers_alert(self, endpoint_arn):
        segments = [
            _segment(flight_number="DL100", destination="XB", is_layover=True),
            _segment(
                flight_number="DL200",
                origin="XB",
                destination="XA",
                departure_date="2030-06-02",
                arrival_date="2030-06-03",
            ),
        ]
        event = _base_event(endpoint_arn, segments=segments, change_type="SEGMENT_ADDED")

        response = handler(event, None)

        result = response["body"]["evaluation_result"]["body"]
        assert response["body"]["change_type"] == "SEGMENT_ADDED"
        assert result["visa_status"] != "OK"
        assert result["alerts_sent"] == 1

    def test_route_change_to_exempt_destination_clears_alerts(self, endpoint_arn):
        _seed_alert("old-visa")
        event = _base_event(endpoint_arn, change_type="ROUTE_CHANGE")

        response = handler(event, None)

        assert response["body"]["resolved_alerts"] == 1
        assert response["body"]["evaluation_result"]["body"]["alerts_sent"] == 0
        statuses = {i["status"] for i in _all_items()}
        assert statuses == {AlertStatus.RESOLVED.value}
