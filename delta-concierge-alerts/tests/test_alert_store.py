"""Unit tests for DynamoDB-backed alert persistence in src/services/alert_store.py."""

from datetime import datetime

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

PAST_TTL = 1_000_000_000  # 2001-09-09 UTC (guaranteed in the past)
FUTURE_TTL = 4_000_000_000  # 2096-10-02 UTC (guaranteed in the future)


@pytest.fixture(autouse=True)
def _mock_dynamodb():
    """Activate moto DynamoDB mock with ConciergeAlerts table and itinerary-ref-index GSI."""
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
            yield alert_store_mod.table
        finally:
            alert_store_mod.dynamodb = orig_dynamodb
            alert_store_mod.table = orig_table


def _make_alert_record(**overrides) -> AlertRecord:
    """Build a valid AlertRecord with sensible defaults and optional overrides."""
    defaults = {
        "alert_id": "alert-001",
        "skymiles_number": "1000001",
        "alert_type": AlertType.VISA,
        "severity": AlertSeverity.CRITICAL,
        "reasons": ["No visa on file for CN"],
        "created_at": "2030-01-01T00:00:00",
        "itinerary_ref": "DL-CONF-1",
        "status": AlertStatus.ACTIVE,
        "resolved_at": None,
        "resolution": None,
        "ttl": None,
    }
    defaults.update(overrides)
    return AlertRecord(**defaults)


class TestSaveAlert:
    """Persisting alert records with required and optional attributes."""

    def test_saves_required_fields_and_omits_optional_none_fields(self, _mock_dynamodb):
        record = _make_alert_record()

        save_alert(record)

        stored = _mock_dynamodb.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "alert-001"}
        )["Item"]
        assert stored["alert_type"] == "VISA"
        assert stored["severity"] == "CRITICAL"
        assert stored["reasons"] == ["No visa on file for CN"]
        assert stored["created_at"] == "2030-01-01T00:00:00"
        assert stored["itinerary_ref"] == "DL-CONF-1"
        assert stored["status"] == "ACTIVE"
        assert "ttl" not in stored
        assert "resolved_at" not in stored
        assert "resolution" not in stored

    def test_saves_ttl_when_provided(self, _mock_dynamodb):
        record = _make_alert_record(ttl=FUTURE_TTL)

        save_alert(record)

        stored = _mock_dynamodb.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "alert-001"}
        )["Item"]
        assert int(stored["ttl"]) == FUTURE_TTL

    def test_saves_resolved_at_and_resolution_when_provided(self, _mock_dynamodb):
        record = _make_alert_record(
            status=AlertStatus.RESOLVED,
            resolved_at="2030-01-02T12:00:00",
            resolution="Traveler uploaded valid visa",
        )

        save_alert(record)

        stored = _mock_dynamodb.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "alert-001"}
        )["Item"]
        assert stored["status"] == "RESOLVED"
        assert stored["resolved_at"] == "2030-01-02T12:00:00"
        assert stored["resolution"] == "Traveler uploaded valid visa"


class TestGetAlertsByMember:
    """Querying all alerts belonging to a specific SkyMiles member."""

    def test_returns_all_alerts_for_member_across_statuses(self):
        save_alert(_make_alert_record(alert_id="a1", status=AlertStatus.ACTIVE))
        save_alert(_make_alert_record(alert_id="a2", status=AlertStatus.ACKNOWLEDGED))
        save_alert(_make_alert_record(alert_id="a3", status=AlertStatus.RESOLVED))
        save_alert(_make_alert_record(alert_id="a4", status=AlertStatus.EXPIRED))

        items = get_alerts_by_member("1000001")

        assert {i["alert_id"] for i in items} == {"a1", "a2", "a3", "a4"}

    def test_excludes_alerts_belonging_to_other_members(self):
        save_alert(_make_alert_record(skymiles_number="1000001", alert_id="a1"))
        save_alert(_make_alert_record(skymiles_number="2000002", alert_id="a2"))

        items = get_alerts_by_member("1000001")

        assert len(items) == 1
        assert items[0]["alert_id"] == "a1"

    def test_returns_empty_list_when_member_has_no_alerts(self):
        items = get_alerts_by_member("9999999")

        assert items == []


class TestAcknowledgeAlert:
    """Transitioning an alert to ACKNOWLEDGED status."""

    def test_marks_alert_as_acknowledged_and_preserves_other_fields(self, _mock_dynamodb):
        save_alert(_make_alert_record(alert_id="a1", status=AlertStatus.ACTIVE))

        acknowledge_alert("1000001", "a1")

        stored = _mock_dynamodb.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a1"}
        )["Item"]
        assert stored["status"] == AlertStatus.ACKNOWLEDGED.value
        assert stored["itinerary_ref"] == "DL-CONF-1"

    def test_does_not_modify_other_alerts_for_same_member(self, _mock_dynamodb):
        save_alert(_make_alert_record(alert_id="a1", status=AlertStatus.ACTIVE))
        save_alert(_make_alert_record(alert_id="a2", status=AlertStatus.ACTIVE))

        acknowledge_alert("1000001", "a1")

        untouched = _mock_dynamodb.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a2"}
        )["Item"]
        assert untouched["status"] == AlertStatus.ACTIVE.value


class TestResolveAlert:
    """Transitioning an alert to RESOLVED status with resolution details."""

    def test_marks_alert_as_resolved_with_resolution_and_timestamp(self, _mock_dynamodb):
        save_alert(_make_alert_record(alert_id="a1", status=AlertStatus.ACTIVE))

        resolve_alert("1000001", "a1", "Renewed passport")

        stored = _mock_dynamodb.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a1"}
        )["Item"]
        assert stored["status"] == AlertStatus.RESOLVED.value
        assert stored["resolution"] == "Renewed passport"
        assert datetime.fromisoformat(stored["resolved_at"]) is not None

    def test_does_not_modify_other_alerts_for_same_member(self, _mock_dynamodb):
        save_alert(_make_alert_record(alert_id="a1", status=AlertStatus.ACTIVE))
        save_alert(_make_alert_record(alert_id="a2", status=AlertStatus.ACTIVE))

        resolve_alert("1000001", "a1", "Renewed passport")

        untouched = _mock_dynamodb.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a2"}
        )["Item"]
        assert untouched["status"] == AlertStatus.ACTIVE.value
        assert "resolution" not in untouched


class TestGetActiveAlerts:
    """Filtering a member's alerts to actionable statuses (ACTIVE or ACKNOWLEDGED)."""

    def test_returns_active_and_acknowledged_alerts_only(self):
        save_alert(_make_alert_record(alert_id="a1", status=AlertStatus.ACTIVE))
        save_alert(_make_alert_record(alert_id="a2", status=AlertStatus.ACKNOWLEDGED))
        save_alert(_make_alert_record(alert_id="a3", status=AlertStatus.RESOLVED))
        save_alert(_make_alert_record(alert_id="a4", status=AlertStatus.EXPIRED))

        items = get_active_alerts("1000001")

        assert {i["alert_id"] for i in items} == {"a1", "a2"}

    def test_returns_empty_list_when_no_actionable_alerts(self):
        save_alert(_make_alert_record(alert_id="a1", status=AlertStatus.RESOLVED))
        save_alert(_make_alert_record(alert_id="a2", status=AlertStatus.EXPIRED))

        items = get_active_alerts("1000001")

        assert items == []

    def test_excludes_other_members_active_alerts(self):
        save_alert(_make_alert_record(skymiles_number="1000001", alert_id="a1"))
        save_alert(_make_alert_record(skymiles_number="2000002", alert_id="a2"))

        items = get_active_alerts("1000001")

        assert [i["alert_id"] for i in items] == ["a1"]


class TestResolveAlertsForItinerary:
    """Bulk-resolving actionable alerts matching a member and confirmation number."""

    def test_resolves_active_and_acknowledged_alerts_matching_itinerary(self, _mock_dynamodb):
        save_alert(
            _make_alert_record(
                alert_id="a1", itinerary_ref="DL-CHANGE", status=AlertStatus.ACTIVE
            )
        )
        save_alert(
            _make_alert_record(
                alert_id="a2", itinerary_ref="DL-CHANGE", status=AlertStatus.ACKNOWLEDGED
            )
        )

        count = resolve_alerts_for_itinerary(
            "1000001", "DL-CHANGE", "Itinerary changed, re-evaluating"
        )

        assert count == 2
        for alert_id in ("a1", "a2"):
            stored = _mock_dynamodb.get_item(
                Key={"skymiles_number": "1000001", "alert_id": alert_id}
            )["Item"]
            assert stored["status"] == AlertStatus.RESOLVED.value
            assert stored["resolution"] == "Itinerary changed, re-evaluating"
            assert "resolved_at" in stored

    def test_skips_already_resolved_and_expired_alerts(self, _mock_dynamodb):
        save_alert(
            _make_alert_record(
                alert_id="a-res",
                itinerary_ref="DL-CHANGE",
                status=AlertStatus.RESOLVED,
                resolution="Original resolution",
                resolved_at="2030-01-01T01:00:00",
            )
        )
        save_alert(
            _make_alert_record(
                alert_id="a-exp",
                itinerary_ref="DL-CHANGE",
                status=AlertStatus.EXPIRED,
            )
        )

        count = resolve_alerts_for_itinerary(
            "1000001", "DL-CHANGE", "New resolution"
        )

        assert count == 0
        resolved_item = _mock_dynamodb.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-res"}
        )["Item"]
        assert resolved_item["resolution"] == "Original resolution"
        expired_item = _mock_dynamodb.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-exp"}
        )["Item"]
        assert expired_item["status"] == AlertStatus.EXPIRED.value

    def test_leaves_other_itineraries_and_other_members_untouched(self, _mock_dynamodb):
        save_alert(
            _make_alert_record(
                skymiles_number="1000001", alert_id="a-target", itinerary_ref="DL-1"
            )
        )
        save_alert(
            _make_alert_record(
                skymiles_number="1000001", alert_id="a-other-itin", itinerary_ref="DL-2"
            )
        )
        save_alert(
            _make_alert_record(
                skymiles_number="2000002", alert_id="a-other-member", itinerary_ref="DL-1"
            )
        )

        count = resolve_alerts_for_itinerary("1000001", "DL-1", "Rebooked")

        assert count == 1
        other_itin = _mock_dynamodb.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-other-itin"}
        )["Item"]
        other_member = _mock_dynamodb.get_item(
            Key={"skymiles_number": "2000002", "alert_id": "a-other-member"}
        )["Item"]
        assert other_itin["status"] == AlertStatus.ACTIVE.value
        assert other_member["status"] == AlertStatus.ACTIVE.value

    def test_returns_zero_when_no_matching_alerts(self):
        count = resolve_alerts_for_itinerary("1000001", "DL-NONE", "No alerts")

        assert count == 0


class TestGetAlertsByItinerary:
    """Querying alerts across travelers via the itinerary-ref-index GSI."""

    def test_returns_alerts_across_all_travelers_for_itinerary(self):
        save_alert(
            _make_alert_record(
                skymiles_number="1000001", alert_id="a1", itinerary_ref="DL-GRP"
            )
        )
        save_alert(
            _make_alert_record(
                skymiles_number="2000002", alert_id="a2", itinerary_ref="DL-GRP"
            )
        )

        items = get_alerts_by_itinerary("DL-GRP")

        assert {i["alert_id"] for i in items} == {"a1", "a2"}

    def test_excludes_alerts_for_other_itineraries(self):
        save_alert(_make_alert_record(alert_id="a1", itinerary_ref="DL-GRP-1"))
        save_alert(_make_alert_record(alert_id="a2", itinerary_ref="DL-GRP-2"))

        items = get_alerts_by_itinerary("DL-GRP-1")

        assert [i["alert_id"] for i in items] == ["a1"]

    def test_returns_empty_list_when_no_alerts_for_itinerary(self):
        items = get_alerts_by_itinerary("DL-UNKNOWN")

        assert items == []


class TestGetGroupAlertSummary:
    """Grouping booking alerts by each traveler's SkyMiles number."""

    def test_groups_alerts_by_skymiles_number(self):
        save_alert(
            _make_alert_record(
                skymiles_number="1000001",
                alert_id="a1",
                alert_type=AlertType.PASSPORT,
                itinerary_ref="DL-GRP",
            )
        )
        save_alert(
            _make_alert_record(
                skymiles_number="1000001",
                alert_id="a2",
                alert_type=AlertType.VISA,
                itinerary_ref="DL-GRP",
            )
        )
        save_alert(
            _make_alert_record(
                skymiles_number="2000002",
                alert_id="a3",
                alert_type=AlertType.VISA,
                itinerary_ref="DL-GRP",
            )
        )
        save_alert(
            _make_alert_record(
                skymiles_number="3000003",
                alert_id="a4",
                itinerary_ref="DL-OTHER",
            )
        )

        summary = get_group_alert_summary("DL-GRP")

        assert set(summary.keys()) == {"1000001", "2000002"}
        assert {a["alert_id"] for a in summary["1000001"]} == {"a1", "a2"}
        assert [a["alert_id"] for a in summary["2000002"]] == ["a3"]

    def test_returns_empty_dict_when_no_alerts_for_itinerary(self):
        summary = get_group_alert_summary("DL-EMPTY")

        assert summary == {}


class TestExpireStaleAlerts:
    """Marking actionable alerts whose TTL has passed as EXPIRED."""

    def test_expires_active_and_acknowledged_alerts_past_ttl(self, _mock_dynamodb):
        save_alert(
            _make_alert_record(
                alert_id="a-active", status=AlertStatus.ACTIVE, ttl=PAST_TTL
            )
        )
        save_alert(
            _make_alert_record(
                alert_id="a-ack", status=AlertStatus.ACKNOWLEDGED, ttl=PAST_TTL
            )
        )

        count = expire_stale_alerts("1000001")

        assert count == 2
        for alert_id in ("a-active", "a-ack"):
            stored = _mock_dynamodb.get_item(
                Key={"skymiles_number": "1000001", "alert_id": alert_id}
            )["Item"]
            assert stored["status"] == AlertStatus.EXPIRED.value

    def test_skips_alerts_without_ttl(self, _mock_dynamodb):
        save_alert(
            _make_alert_record(alert_id="a-no-ttl", status=AlertStatus.ACTIVE, ttl=None)
        )

        count = expire_stale_alerts("1000001")

        assert count == 0
        stored = _mock_dynamodb.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-no-ttl"}
        )["Item"]
        assert stored["status"] == AlertStatus.ACTIVE.value

    def test_skips_alerts_with_future_ttl(self, _mock_dynamodb):
        save_alert(
            _make_alert_record(
                alert_id="a-future", status=AlertStatus.ACTIVE, ttl=FUTURE_TTL
            )
        )

        count = expire_stale_alerts("1000001")

        assert count == 0
        stored = _mock_dynamodb.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-future"}
        )["Item"]
        assert stored["status"] == AlertStatus.ACTIVE.value

    def test_skips_already_resolved_and_expired_alerts_past_ttl(self, _mock_dynamodb):
        save_alert(
            _make_alert_record(
                alert_id="a-res", status=AlertStatus.RESOLVED, ttl=PAST_TTL
            )
        )
        save_alert(
            _make_alert_record(
                alert_id="a-exp", status=AlertStatus.EXPIRED, ttl=PAST_TTL
            )
        )

        count = expire_stale_alerts("1000001")

        assert count == 0
        resolved = _mock_dynamodb.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-res"}
        )["Item"]
        assert resolved["status"] == AlertStatus.RESOLVED.value

    def test_returns_zero_when_member_has_no_alerts(self):
        count = expire_stale_alerts("9999999")

        assert count == 0

    def test_does_not_affect_other_members_stale_alerts(self, _mock_dynamodb):
        save_alert(
            _make_alert_record(
                skymiles_number="1000001", alert_id="a1", ttl=PAST_TTL
            )
        )
        save_alert(
            _make_alert_record(
                skymiles_number="2000002", alert_id="a2", ttl=PAST_TTL
            )
        )

        count = expire_stale_alerts("1000001")

        assert count == 1
        other = _mock_dynamodb.get_item(
            Key={"skymiles_number": "2000002", "alert_id": "a2"}
        )["Item"]
        assert other["status"] == AlertStatus.ACTIVE.value
