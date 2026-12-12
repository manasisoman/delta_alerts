"""Unit tests for DynamoDB-backed alert persistence in src/services/alert_store.py."""

from datetime import datetime, timezone

import boto3
import moto
import pytest

import src.services.alert_store as alert_store_mod
from src.config import DYNAMODB_TABLE_NAME
from src.models.types import AlertRecord, AlertSeverity, AlertStatus, AlertType
from src.services.alert_store import (
    acknowledge_alert,
    expire_stale_alerts,
    get_active_alerts,
    get_alerts_by_itinerary,
    get_alerts_by_member,
    get_group_alert_summary,
    resolve_alert,
    resolve_alerts_for_itinerary,
    save_alert,
)


@pytest.fixture(autouse=True)
def _mock_aws():
    """Activate moto mocks and create ConciergeAlerts table with itinerary-ref-index GSI."""
    with moto.mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        ddb.create_table(
            TableName=DYNAMODB_TABLE_NAME,
            KeySchema=[
                {"AttributeName": "skymiles_number", "KeyType": "HASH"},
                {"AttributeName": "alert_id", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "skymiles_number", "AttributeType": "S"},
                {"AttributeName": "alert_id", "AttributeType": "S"},
                {"AttributeName": "itinerary_ref", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "itinerary-ref-index",
                    "KeySchema": [
                        {"AttributeName": "itinerary_ref", "KeyType": "HASH"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        orig_dynamodb = alert_store_mod.dynamodb
        orig_table = alert_store_mod.table

        alert_store_mod.dynamodb = ddb
        alert_store_mod.table = ddb.Table(DYNAMODB_TABLE_NAME)

        try:
            yield
        finally:
            alert_store_mod.dynamodb = orig_dynamodb
            alert_store_mod.table = orig_table


def _make_alert(**overrides) -> AlertRecord:
    """Build a valid AlertRecord with sensible defaults and optional overrides."""
    defaults = {
        "alert_id": "alert-001",
        "skymiles_number": "9999999",
        "alert_type": AlertType.VISA,
        "severity": AlertSeverity.CRITICAL,
        "reasons": ["No visa on file for CN"],
        "created_at": "2030-01-01T00:00:00",
        "itinerary_ref": "DL-TEST",
        "status": AlertStatus.ACTIVE,
        "resolved_at": None,
        "resolution": None,
        "ttl": None,
    }
    defaults.update(overrides)
    return AlertRecord(**defaults)


def _get_item(skymiles_number: str, alert_id: str) -> dict:
    """Fetch a single item directly from the mocked DynamoDB table."""
    return alert_store_mod.table.get_item(
        Key={"skymiles_number": skymiles_number, "alert_id": alert_id}
    )["Item"]


class TestSaveAlert:
    """Alert persistence stores required fields and includes optional attributes only when set."""

    def test_saves_required_fields_without_optional_attributes(self):
        record = _make_alert()

        save_alert(record)

        item = _get_item("9999999", "alert-001")
        assert item["skymiles_number"] == "9999999"
        assert item["alert_id"] == "alert-001"
        assert item["alert_type"] == "VISA"
        assert item["severity"] == "CRITICAL"
        assert item["reasons"] == ["No visa on file for CN"]
        assert item["created_at"] == "2030-01-01T00:00:00"
        assert item["itinerary_ref"] == "DL-TEST"
        assert item["status"] == "ACTIVE"
        assert "ttl" not in item
        assert "resolved_at" not in item
        assert "resolution" not in item

    def test_saves_ttl_when_provided(self):
        record = _make_alert(ttl=1900000000)

        save_alert(record)

        item = _get_item("9999999", "alert-001")
        assert int(item["ttl"]) == 1900000000
        assert "resolved_at" not in item
        assert "resolution" not in item

    def test_saves_resolved_at_when_provided(self):
        record = _make_alert(resolved_at="2030-01-02T12:00:00")

        save_alert(record)

        item = _get_item("9999999", "alert-001")
        assert item["resolved_at"] == "2030-01-02T12:00:00"
        assert "ttl" not in item
        assert "resolution" not in item

    def test_saves_resolution_when_provided(self):
        record = _make_alert(resolution="Visa obtained")

        save_alert(record)

        item = _get_item("9999999", "alert-001")
        assert item["resolution"] == "Visa obtained"
        assert "ttl" not in item
        assert "resolved_at" not in item

    def test_saves_all_optional_fields_together(self):
        record = _make_alert(
            status=AlertStatus.RESOLVED,
            ttl=1900000000,
            resolved_at="2030-01-02T12:00:00",
            resolution="Passport renewed",
        )

        save_alert(record)

        item = _get_item("9999999", "alert-001")
        assert item["status"] == "RESOLVED"
        assert int(item["ttl"]) == 1900000000
        assert item["resolved_at"] == "2030-01-02T12:00:00"
        assert item["resolution"] == "Passport renewed"


class TestGetAlertsByMember:
    """Querying by SkyMiles number returns all alerts for that member regardless of status."""

    def test_returns_all_statuses_for_member(self):
        save_alert(_make_alert(alert_id="a1", status=AlertStatus.ACTIVE))
        save_alert(_make_alert(alert_id="a2", status=AlertStatus.ACKNOWLEDGED))
        save_alert(_make_alert(alert_id="a3", status=AlertStatus.RESOLVED))
        save_alert(_make_alert(alert_id="a4", status=AlertStatus.EXPIRED))

        items = get_alerts_by_member("9999999")

        assert {item["alert_id"] for item in items} == {"a1", "a2", "a3", "a4"}

    def test_excludes_other_members_alerts(self):
        save_alert(_make_alert(skymiles_number="1111111", alert_id="a1"))
        save_alert(_make_alert(skymiles_number="2222222", alert_id="a2"))

        items = get_alerts_by_member("1111111")

        assert len(items) == 1
        assert items[0]["alert_id"] == "a1"

    def test_returns_empty_list_when_member_has_no_alerts(self):
        items = get_alerts_by_member("0000000")

        assert items == []


class TestAlertStatusTransitions:
    """Individual alert lifecycle transitions update only the targeted alert."""

    def test_acknowledge_alert_updates_status_to_acknowledged(self):
        save_alert(_make_alert(alert_id="a1", status=AlertStatus.ACTIVE))
        save_alert(_make_alert(alert_id="a2", status=AlertStatus.ACTIVE))

        acknowledge_alert("9999999", "a1")

        assert _get_item("9999999", "a1")["status"] == AlertStatus.ACKNOWLEDGED.value
        assert _get_item("9999999", "a2")["status"] == AlertStatus.ACTIVE.value

    def test_resolve_alert_sets_status_resolution_and_timestamp(self):
        save_alert(_make_alert(alert_id="a1", status=AlertStatus.ACTIVE))
        save_alert(_make_alert(alert_id="a2", status=AlertStatus.ACTIVE))

        resolve_alert("9999999", "a1", "Uploaded new passport")

        resolved = _get_item("9999999", "a1")
        assert resolved["status"] == AlertStatus.RESOLVED.value
        assert resolved["resolution"] == "Uploaded new passport"
        assert "resolved_at" in resolved
        datetime.fromisoformat(resolved["resolved_at"])
        assert _get_item("9999999", "a2")["status"] == AlertStatus.ACTIVE.value


class TestGetActiveAlerts:
    """Actionable alert queries include ACTIVE and ACKNOWLEDGED and exclude terminal statuses."""

    def test_includes_active_and_acknowledged_alerts(self):
        save_alert(_make_alert(alert_id="a1", status=AlertStatus.ACTIVE))
        save_alert(_make_alert(alert_id="a2", status=AlertStatus.ACKNOWLEDGED))

        items = get_active_alerts("9999999")

        assert {item["alert_id"] for item in items} == {"a1", "a2"}

    def test_excludes_resolved_and_expired_alerts(self):
        save_alert(_make_alert(alert_id="a1", status=AlertStatus.ACTIVE))
        save_alert(_make_alert(alert_id="a2", status=AlertStatus.RESOLVED))
        save_alert(_make_alert(alert_id="a3", status=AlertStatus.EXPIRED))

        items = get_active_alerts("9999999")

        assert [item["alert_id"] for item in items] == ["a1"]

    def test_returns_empty_list_when_no_actionable_alerts(self):
        save_alert(_make_alert(alert_id="a1", status=AlertStatus.RESOLVED))

        items = get_active_alerts("9999999")

        assert items == []


class TestResolveAlertsForItinerary:
    """Bulk resolution resolves only actionable alerts matching the member and itinerary."""

    def test_resolves_active_and_acknowledged_alerts_for_itinerary(self):
        save_alert(_make_alert(alert_id="a1", itinerary_ref="DL-100", status=AlertStatus.ACTIVE))
        save_alert(
            _make_alert(alert_id="a2", itinerary_ref="DL-100", status=AlertStatus.ACKNOWLEDGED)
        )

        count = resolve_alerts_for_itinerary("9999999", "DL-100", "Itinerary changed")

        assert count == 2
        for alert_id in ("a1", "a2"):
            item = _get_item("9999999", alert_id)
            assert item["status"] == AlertStatus.RESOLVED.value
            assert item["resolution"] == "Itinerary changed"
            assert "resolved_at" in item

    def test_leaves_alerts_for_other_itineraries_unchanged(self):
        save_alert(_make_alert(alert_id="a1", itinerary_ref="DL-100", status=AlertStatus.ACTIVE))
        save_alert(_make_alert(alert_id="a2", itinerary_ref="DL-200", status=AlertStatus.ACTIVE))

        count = resolve_alerts_for_itinerary("9999999", "DL-100", "Itinerary changed")

        assert count == 1
        assert _get_item("9999999", "a1")["status"] == AlertStatus.RESOLVED.value
        assert _get_item("9999999", "a2")["status"] == AlertStatus.ACTIVE.value

    def test_skips_already_resolved_and_expired_alerts(self):
        save_alert(_make_alert(alert_id="a1", itinerary_ref="DL-100", status=AlertStatus.ACTIVE))
        save_alert(
            _make_alert(
                alert_id="a2",
                itinerary_ref="DL-100",
                status=AlertStatus.RESOLVED,
                resolution="Original resolution",
            )
        )
        save_alert(_make_alert(alert_id="a3", itinerary_ref="DL-100", status=AlertStatus.EXPIRED))

        count = resolve_alerts_for_itinerary("9999999", "DL-100", "Auto-resolved")

        assert count == 1
        assert _get_item("9999999", "a1")["resolution"] == "Auto-resolved"
        assert _get_item("9999999", "a2")["resolution"] == "Original resolution"
        assert _get_item("9999999", "a3")["status"] == AlertStatus.EXPIRED.value

    def test_leaves_other_members_alerts_on_same_itinerary_unchanged(self):
        save_alert(
            _make_alert(skymiles_number="1111111", alert_id="a1", itinerary_ref="DL-100")
        )
        save_alert(
            _make_alert(skymiles_number="2222222", alert_id="a2", itinerary_ref="DL-100")
        )

        count = resolve_alerts_for_itinerary("1111111", "DL-100", "Re-evaluating")

        assert count == 1
        assert _get_item("1111111", "a1")["status"] == AlertStatus.RESOLVED.value
        assert _get_item("2222222", "a2")["status"] == AlertStatus.ACTIVE.value

    def test_returns_zero_when_no_matching_alerts(self):
        count = resolve_alerts_for_itinerary("9999999", "DL-NONE", "No alerts")

        assert count == 0


class TestGetAlertsByItinerary:
    """GSI queries by confirmation number return alerts across all travelers on that booking."""

    def test_returns_alerts_across_all_travelers_on_booking(self):
        save_alert(
            _make_alert(skymiles_number="1111111", alert_id="a1", itinerary_ref="DL-GRP1")
        )
        save_alert(
            _make_alert(skymiles_number="2222222", alert_id="a2", itinerary_ref="DL-GRP1")
        )

        items = get_alerts_by_itinerary("DL-GRP1")

        assert {item["alert_id"] for item in items} == {"a1", "a2"}

    def test_excludes_alerts_for_other_itineraries(self):
        save_alert(_make_alert(alert_id="a1", itinerary_ref="DL-GRP1"))
        save_alert(_make_alert(alert_id="a2", itinerary_ref="DL-GRP2"))

        items = get_alerts_by_itinerary("DL-GRP1")

        assert [item["alert_id"] for item in items] == ["a1"]

    def test_returns_empty_list_when_no_alerts_for_itinerary(self):
        items = get_alerts_by_itinerary("DL-EMPTY")

        assert items == []


class TestGetGroupAlertSummary:
    """Group summaries partition booking alerts by each traveler's SkyMiles number."""

    def test_groups_alerts_by_skymiles_number(self):
        save_alert(
            _make_alert(skymiles_number="1111111", alert_id="a1", itinerary_ref="DL-GRP1")
        )
        save_alert(
            _make_alert(
                skymiles_number="1111111",
                alert_id="a2",
                itinerary_ref="DL-GRP1",
                alert_type=AlertType.PASSPORT,
            )
        )
        save_alert(
            _make_alert(skymiles_number="2222222", alert_id="a3", itinerary_ref="DL-GRP1")
        )

        summary = get_group_alert_summary("DL-GRP1")

        assert set(summary.keys()) == {"1111111", "2222222"}
        assert {item["alert_id"] for item in summary["1111111"]} == {"a1", "a2"}
        assert [item["alert_id"] for item in summary["2222222"]] == ["a3"]

    def test_returns_empty_dict_when_no_alerts_for_booking(self):
        summary = get_group_alert_summary("DL-EMPTY")

        assert summary == {}


class TestExpireStaleAlerts:
    """Stale alert expiry transitions only actionable alerts whose TTL has elapsed."""

    def test_expires_active_and_acknowledged_alerts_past_ttl(self):
        past_ttl = int(datetime.now(timezone.utc).timestamp()) - 3600
        save_alert(
            _make_alert(alert_id="a1", status=AlertStatus.ACTIVE, ttl=past_ttl)
        )
        save_alert(
            _make_alert(alert_id="a2", status=AlertStatus.ACKNOWLEDGED, ttl=past_ttl)
        )

        count = expire_stale_alerts("9999999")

        assert count == 2
        assert _get_item("9999999", "a1")["status"] == AlertStatus.EXPIRED.value
        assert _get_item("9999999", "a2")["status"] == AlertStatus.EXPIRED.value

    def test_skips_alerts_without_ttl(self):
        save_alert(_make_alert(alert_id="a1", status=AlertStatus.ACTIVE, ttl=None))

        count = expire_stale_alerts("9999999")

        assert count == 0
        assert _get_item("9999999", "a1")["status"] == AlertStatus.ACTIVE.value

    def test_skips_alerts_with_future_ttl(self):
        future_ttl = int(datetime.now(timezone.utc).timestamp()) + 86400
        save_alert(
            _make_alert(alert_id="a1", status=AlertStatus.ACTIVE, ttl=future_ttl)
        )

        count = expire_stale_alerts("9999999")

        assert count == 0
        assert _get_item("9999999", "a1")["status"] == AlertStatus.ACTIVE.value

    def test_skips_resolved_and_already_expired_alerts_past_ttl(self):
        past_ttl = int(datetime.now(timezone.utc).timestamp()) - 3600
        save_alert(
            _make_alert(alert_id="a1", status=AlertStatus.RESOLVED, ttl=past_ttl)
        )
        save_alert(
            _make_alert(alert_id="a2", status=AlertStatus.EXPIRED, ttl=past_ttl)
        )

        count = expire_stale_alerts("9999999")

        assert count == 0
        assert _get_item("9999999", "a1")["status"] == AlertStatus.RESOLVED.value
        assert _get_item("9999999", "a2")["status"] == AlertStatus.EXPIRED.value

    def test_returns_zero_when_member_has_no_alerts(self):
        count = expire_stale_alerts("0000000")

        assert count == 0
