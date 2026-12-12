"""Unit tests for the EventBridge ItineraryChanged handler."""

import boto3
import moto
from moto.core import DEFAULT_ACCOUNT_ID
from moto.sns.models import sns_backends
import pytest

import src.services.alert_store as alert_store_mod
import src.services.notification_service as notif_mod
from src.handlers.eventbridge_handler import handler
from src.models.types import AlertSeverity, AlertStatus, AlertType


_TEST_REQUIREMENTS = {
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


def _base_event(endpoint_arn: str, **overrides) -> dict:
    """Build a valid EventBridge ItineraryChanged event with optional overrides."""
    event = {
        "source": "delta.booking-system",
        "detail-type": "ItineraryChanged",
        "detail": {
            "change_type": "DATE_CHANGE",
            "profile": {
                "skymiles_number": "1234567890",
                "first_name": "Test",
                "last_name": "User",
                "nationality": "US",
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
                        "origin": "ATL",
                        "destination": "XA",
                        "departure_date": "2030-09-15",
                        "arrival_date": "2030-09-16",
                        "is_layover": False,
                    }
                ],
            },
            "requirements_override": _TEST_REQUIREMENTS,
        },
    }
    detail = event["detail"]
    for key, val in overrides.items():
        if key in detail["profile"]:
            detail["profile"][key] = val
        elif key in detail["itinerary"]:
            detail["itinerary"][key] = val
        else:
            detail[key] = val
    return event


def _seed_alert(
    skymiles_number: str = "1234567890",
    alert_id: str = "alert-001",
    confirmation_number: str = "DL-TEST",
    status: str = AlertStatus.ACTIVE.value,
    alert_type: str = AlertType.VISA.value,
    resolution: str | None = None,
) -> None:
    """Insert a minimal alert record into the mocked DynamoDB table."""
    item = {
        "skymiles_number": skymiles_number,
        "alert_id": alert_id,
        "alert_type": alert_type,
        "severity": AlertSeverity.CRITICAL.value,
        "reasons": ["Stale alert reason"],
        "created_at": "2030-01-01T00:00:00",
        "itinerary_ref": confirmation_number,
        "status": status,
    }
    if resolution is not None:
        item["resolution"] = resolution
    alert_store_mod.table.put_item(Item=item)


def _sns_messages(endpoint_arn: str) -> list:
    """Return push messages published to the given moto SNS endpoint."""
    backend = sns_backends[DEFAULT_ACCOUNT_ID]["us-east-1"]
    return list(backend.platform_endpoints[endpoint_arn].messages.values())


class TestItineraryChangeHappyPath:
    """Baseline EventBridge envelope handling and response shape."""

    def test_clean_re_evaluation_with_no_prior_alerts(self, endpoint_arn):
        """Clean traveler with no stale alerts returns 200 and sends no alerts."""
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response["statusCode"] == 200
        body = response["body"]
        assert body["change_type"] == "DATE_CHANGE"
        assert body["resolved_alerts"] == 0
        assert body["evaluation_result"] == {
            "statusCode": 200,
            "body": {
                "alerts_sent": 0,
                "passport_status": "OK",
                "visa_status": "OK",
            },
        }
        assert alert_store_mod.table.scan()["Items"] == []
        assert _sns_messages(endpoint_arn) == []

    def test_missing_change_type_defaults_to_unknown(self, endpoint_arn):
        """Omitting change_type from detail falls back to UNKNOWN."""
        event = _base_event(endpoint_arn)
        del event["detail"]["change_type"]

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["change_type"] == "UNKNOWN"

    @pytest.mark.parametrize(
        "change_type",
        ["DATE_CHANGE", "SEGMENT_ADDED", "SEGMENT_REMOVED", "ROUTE_CHANGE"],
    )
    def test_change_types_preserved_in_response(self, endpoint_arn, change_type):
        """Supported EventBridge change_type values are echoed in the response body."""
        event = _base_event(endpoint_arn, change_type=change_type)

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["change_type"] == change_type


class TestStaleAlertResolution:
    """Prior actionable alerts for the changed itinerary are auto-resolved."""

    def test_resolves_active_and_acknowledged_alerts_for_matching_itinerary(
        self, endpoint_arn
    ):
        """ACTIVE and ACKNOWLEDGED alerts for the same member and itinerary are resolved."""
        _seed_alert(alert_id="alert-active", status=AlertStatus.ACTIVE.value)
        _seed_alert(
            alert_id="alert-ack",
            status=AlertStatus.ACKNOWLEDGED.value,
            alert_type=AlertType.PASSPORT.value,
        )
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["resolved_alerts"] == 2

        items = {
            item["alert_id"]: item
            for item in alert_store_mod.table.scan()["Items"]
        }
        for alert_id in ("alert-active", "alert-ack"):
            assert items[alert_id]["status"] == AlertStatus.RESOLVED.value
            assert (
                items[alert_id]["resolution"]
                == "Auto-resolved: itinerary changed, re-evaluating"
            )
            assert "resolved_at" in items[alert_id]

    def test_leaves_already_resolved_and_expired_alerts_untouched(self, endpoint_arn):
        """Already RESOLVED and EXPIRED alerts are not counted or overwritten."""
        _seed_alert(
            alert_id="alert-resolved",
            status=AlertStatus.RESOLVED.value,
            resolution="Manually resolved by agent",
        )
        _seed_alert(
            alert_id="alert-expired",
            status=AlertStatus.EXPIRED.value,
        )
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["resolved_alerts"] == 0

        items = {
            item["alert_id"]: item
            for item in alert_store_mod.table.scan()["Items"]
        }
        assert items["alert-resolved"]["status"] == AlertStatus.RESOLVED.value
        assert items["alert-resolved"]["resolution"] == "Manually resolved by agent"
        assert items["alert-expired"]["status"] == AlertStatus.EXPIRED.value

    def test_does_not_resolve_alerts_for_other_itineraries_or_members(
        self, endpoint_arn
    ):
        """Only alerts matching both skymiles_number and confirmation_number are resolved."""
        _seed_alert(
            skymiles_number="1234567890",
            alert_id="alert-match",
            confirmation_number="DL-TEST",
        )
        _seed_alert(
            skymiles_number="1234567890",
            alert_id="alert-other-itin",
            confirmation_number="DL-OTHER",
        )
        _seed_alert(
            skymiles_number="9999999999",
            alert_id="alert-other-member",
            confirmation_number="DL-TEST",
        )
        event = _base_event(endpoint_arn)

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["resolved_alerts"] == 1

        items = {
            item["alert_id"]: item
            for item in alert_store_mod.table.scan()["Items"]
        }
        assert items["alert-match"]["status"] == AlertStatus.RESOLVED.value
        assert items["alert-other-itin"]["status"] == AlertStatus.ACTIVE.value
        assert items["alert-other-member"]["status"] == AlertStatus.ACTIVE.value


class TestItineraryChangeReEvaluation:
    """Updated itineraries are re-evaluated after stale alerts are resolved."""

    def test_route_change_to_visa_required_destination_triggers_new_alert(
        self, endpoint_arn
    ):
        """Route change to XB resolves stale alert, persists new VISA alert, and pushes SNS."""
        _seed_alert(alert_id="stale-alert", status=AlertStatus.ACTIVE.value)
        event = _base_event(
            endpoint_arn,
            change_type="ROUTE_CHANGE",
            segments=[
                {
                    "flight_number": "DL200",
                    "origin": "ATL",
                    "destination": "XB",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": False,
                }
            ],
        )

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["resolved_alerts"] == 1
        eval_body = response["body"]["evaluation_result"]["body"]
        assert eval_body["visa_status"] == "CRITICAL"
        assert eval_body["passport_status"] == "OK"
        assert eval_body["alerts_sent"] == 1

        items = alert_store_mod.table.scan()["Items"]
        resolved = [i for i in items if i["status"] == AlertStatus.RESOLVED.value]
        active = [i for i in items if i["status"] == AlertStatus.ACTIVE.value]
        assert len(resolved) == 1
        assert resolved[0]["alert_id"] == "stale-alert"
        assert len(active) == 1
        assert active[0]["alert_type"] == AlertType.VISA.value
        assert any("XB" in reason for reason in active[0]["reasons"])
        assert len(_sns_messages(endpoint_arn)) == 1

    def test_route_change_removing_problem_destination_clears_active_alerts(
        self, endpoint_arn
    ):
        """Changing from a visa-required route to a clean route leaves zero active alerts."""
        _seed_alert(alert_id="stale-visa-alert", status=AlertStatus.ACTIVE.value)
        event = _base_event(endpoint_arn, change_type="SEGMENT_REMOVED")

        response = handler(event, None)

        assert response["statusCode"] == 200
        assert response["body"]["resolved_alerts"] == 1
        eval_body = response["body"]["evaluation_result"]["body"]
        assert eval_body["alerts_sent"] == 0
        assert eval_body["passport_status"] == "OK"
        assert eval_body["visa_status"] == "OK"

        active_alerts = alert_store_mod.get_active_alerts("1234567890")
        assert active_alerts == []
        assert _sns_messages(endpoint_arn) == []

    def test_segment_added_layover_requiring_transit_visa_triggers_critical(
        self, endpoint_arn
    ):
        """Adding a layover in XB (transit visa required) without a visa triggers CRITICAL."""
        event = _base_event(
            endpoint_arn,
            change_type="SEGMENT_ADDED",
            segments=[
                {
                    "flight_number": "DL300",
                    "origin": "ATL",
                    "destination": "XB",
                    "departure_date": "2030-09-15",
                    "arrival_date": "2030-09-16",
                    "is_layover": True,
                },
                {
                    "flight_number": "DL301",
                    "origin": "XB",
                    "destination": "XA",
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
        assert eval_body["alerts_sent"] == 1

        active_alerts = alert_store_mod.get_active_alerts("1234567890")
        assert len(active_alerts) == 1
        assert active_alerts[0]["alert_type"] == AlertType.VISA.value
        assert len(_sns_messages(endpoint_arn)) == 1

    def test_date_change_below_passport_validity_limit_triggers_critical(
        self, endpoint_arn
    ):
        """Date change leaving fewer than 3 months passport validity for XA triggers CRITICAL."""
        event = _base_event(
            endpoint_arn,
            change_type="DATE_CHANGE",
            passport_expiry="2030-11-01",
        )

        response = handler(event, None)

        assert response["statusCode"] == 200
        eval_body = response["body"]["evaluation_result"]["body"]
        assert eval_body["passport_status"] == "CRITICAL"
        assert eval_body["visa_status"] == "OK"
        assert eval_body["alerts_sent"] == 1

        active_alerts = alert_store_mod.get_active_alerts("1234567890")
        assert len(active_alerts) == 1
        assert active_alerts[0]["alert_type"] == AlertType.PASSPORT.value
        assert any("3-month" in reason for reason in active_alerts[0]["reasons"])
        assert len(_sns_messages(endpoint_arn)) == 1


class TestMalformedEventErrors:
    """Missing required envelope keys raise KeyError."""

    def test_missing_detail_raises_key_error(self):
        """An event without a detail envelope raises KeyError."""
        with pytest.raises(KeyError):
            handler({"source": "delta.booking-system"}, None)

    @pytest.mark.parametrize("missing_key", ["profile", "itinerary"])
    def test_missing_profile_or_itinerary_raises_key_error(
        self, endpoint_arn, missing_key
    ):
        """Missing profile or itinerary in detail raises KeyError."""
        event = _base_event(endpoint_arn)
        del event["detail"][missing_key]

        with pytest.raises(KeyError):
            handler(event, None)
