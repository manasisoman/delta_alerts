"""Unit tests for DynamoDB-backed alert persistence in alert_store."""

from datetime import datetime, timezone

import boto3
import moto
import pytest

import src.services.alert_store as alert_store_mod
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

PAST_TTL_EPOCH = int(datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp())
FUTURE_TTL_EPOCH = int(datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp())


@pytest.fixture(autouse=True)
def _mock_aws():
    """Activate moto DynamoDB mock with ConciergeAlerts table and itinerary GSI."""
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
        alert_store_mod.table = ddb.Table("ConciergeAlerts")

        try:
            yield alert_store_mod.table
        finally:
            alert_store_mod.dynamodb = orig_dynamodb
            alert_store_mod.table = orig_table


def _make_alert(**overrides) -> AlertRecord:
    """Build an AlertRecord with sensible defaults and optional overrides."""
    defaults = {
        "alert_id": "alert-001",
        "skymiles_number": "1000001",
        "alert_type": AlertType.PASSPORT,
        "severity": AlertSeverity.CRITICAL,
        "reasons": ["Passport validity below requirement"],
        "created_at": "2030-01-01T00:00:00",
        "itinerary_ref": "DL-CONF1",
        "status": AlertStatus.ACTIVE,
        "resolved_at": None,
        "resolution": None,
        "ttl": None,
    }
    defaults.update(overrides)
    return AlertRecord(**defaults)


class TestSaveAlert:
    """Persisting alert records stores required fields and optional attributes only when set."""

    def test_persists_required_fields_and_omits_optional_none_fields(self, _mock_aws):
        record = _make_alert()

        save_alert(record)

        item = _mock_aws.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "alert-001"}
        )["Item"]
        assert item["alert_type"] == AlertType.PASSPORT.value
        assert item["severity"] == AlertSeverity.CRITICAL.value
        assert item["reasons"] == ["Passport validity below requirement"]
        assert item["created_at"] == "2030-01-01T00:00:00"
        assert item["itinerary_ref"] == "DL-CONF1"
        assert item["status"] == AlertStatus.ACTIVE.value
        assert "ttl" not in item
        assert "resolved_at" not in item
        assert "resolution" not in item

    def test_persists_ttl_when_provided(self, _mock_aws):
        record = _make_alert(ttl=FUTURE_TTL_EPOCH)

        save_alert(record)

        item = _mock_aws.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "alert-001"}
        )["Item"]
        assert int(item["ttl"]) == FUTURE_TTL_EPOCH
        assert "resolved_at" not in item
        assert "resolution" not in item

    def test_persists_resolved_at_when_provided(self, _mock_aws):
        record = _make_alert(resolved_at="2030-02-01T12:00:00")

        save_alert(record)

        item = _mock_aws.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "alert-001"}
        )["Item"]
        assert item["resolved_at"] == "2030-02-01T12:00:00"
        assert "ttl" not in item
        assert "resolution" not in item

    def test_persists_resolution_when_provided(self, _mock_aws):
        record = _make_alert(resolution="Passport renewed")

        save_alert(record)

        item = _mock_aws.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "alert-001"}
        )["Item"]
        assert item["resolution"] == "Passport renewed"
        assert "ttl" not in item
        assert "resolved_at" not in item

    def test_persists_all_optional_fields_together(self, _mock_aws):
        record = _make_alert(
            status=AlertStatus.RESOLVED,
            ttl=FUTURE_TTL_EPOCH,
            resolved_at="2030-02-01T12:00:00",
            resolution="Visa obtained",
        )

        save_alert(record)

        item = _mock_aws.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "alert-001"}
        )["Item"]
        assert item["status"] == AlertStatus.RESOLVED.value
        assert int(item["ttl"]) == FUTURE_TTL_EPOCH
        assert item["resolved_at"] == "2030-02-01T12:00:00"
        assert item["resolution"] == "Visa obtained"


class TestGetAlertsByMember:
    """Member alert queries return all statuses for the target member only."""

    def test_returns_all_alerts_for_member_regardless_of_status(self):
        save_alert(_make_alert(alert_id="a-active", status=AlertStatus.ACTIVE))
        save_alert(_make_alert(alert_id="a-ack", status=AlertStatus.ACKNOWLEDGED))
        save_alert(_make_alert(alert_id="a-res", status=AlertStatus.RESOLVED))
        save_alert(_make_alert(alert_id="a-exp", status=AlertStatus.EXPIRED))

        items = get_alerts_by_member("1000001")

        assert {i["alert_id"] for i in items} == {
            "a-active",
            "a-ack",
            "a-res",
            "a-exp",
        }

    def test_excludes_alerts_for_other_members(self):
        save_alert(_make_alert(skymiles_number="1000001", alert_id="a-1"))
        save_alert(_make_alert(skymiles_number="2000002", alert_id="a-2"))

        items = get_alerts_by_member("1000001")

        assert len(items) == 1
        assert items[0]["alert_id"] == "a-1"

    def test_returns_empty_list_when_member_has_no_alerts(self):
        items = get_alerts_by_member("9999999")

        assert items == []


class TestAcknowledgeAlert:
    """Acknowledging an alert transitions only that alert to ACKNOWLEDGED."""

    def test_updates_alert_status_to_acknowledged(self, _mock_aws):
        save_alert(_make_alert(alert_id="a-1", status=AlertStatus.ACTIVE))
        save_alert(_make_alert(alert_id="a-2", status=AlertStatus.ACTIVE))

        acknowledge_alert("1000001", "a-1")

        updated = _mock_aws.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-1"}
        )["Item"]
        untouched = _mock_aws.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-2"}
        )["Item"]
        assert updated["status"] == AlertStatus.ACKNOWLEDGED.value
        assert untouched["status"] == AlertStatus.ACTIVE.value


class TestResolveAlert:
    """Resolving an alert sets status to RESOLVED with resolution text and timestamp."""

    def test_updates_status_resolution_and_resolved_at(self, _mock_aws):
        save_alert(_make_alert(alert_id="a-1", status=AlertStatus.ACTIVE))

        resolve_alert("1000001", "a-1", "Renewed passport")

        item = _mock_aws.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-1"}
        )["Item"]
        assert item["status"] == AlertStatus.RESOLVED.value
        assert item["resolution"] == "Renewed passport"
        assert "resolved_at" in item
        datetime.fromisoformat(item["resolved_at"])


class TestGetActiveAlerts:
    """Active alert queries return only ACTIVE and ACKNOWLEDGED alerts for the member."""

    def test_returns_active_and_acknowledged_alerts_only(self):
        save_alert(_make_alert(alert_id="a-active", status=AlertStatus.ACTIVE))
        save_alert(_make_alert(alert_id="a-ack", status=AlertStatus.ACKNOWLEDGED))
        save_alert(_make_alert(alert_id="a-res", status=AlertStatus.RESOLVED))
        save_alert(_make_alert(alert_id="a-exp", status=AlertStatus.EXPIRED))

        items = get_active_alerts("1000001")

        assert {i["alert_id"] for i in items} == {"a-active", "a-ack"}

    def test_excludes_other_members_active_alerts(self):
        save_alert(_make_alert(skymiles_number="1000001", alert_id="a-1"))
        save_alert(_make_alert(skymiles_number="2000002", alert_id="a-2"))

        items = get_active_alerts("1000001")

        assert [i["alert_id"] for i in items] == ["a-1"]

    def test_returns_empty_list_when_no_actionable_alerts(self):
        save_alert(_make_alert(alert_id="a-res", status=AlertStatus.RESOLVED))

        items = get_active_alerts("1000001")

        assert items == []


class TestResolveAlertsForItinerary:
    """Itinerary-scoped resolution updates only actionable alerts for the target member and booking."""

    def test_resolves_active_and_acknowledged_alerts_for_matching_itinerary(self, _mock_aws):
        save_alert(
            _make_alert(
                alert_id="a-active",
                itinerary_ref="DL-CONF1",
                status=AlertStatus.ACTIVE,
            )
        )
        save_alert(
            _make_alert(
                alert_id="a-ack",
                itinerary_ref="DL-CONF1",
                status=AlertStatus.ACKNOWLEDGED,
            )
        )

        count = resolve_alerts_for_itinerary(
            "1000001", "DL-CONF1", "Auto-resolved: itinerary changed"
        )

        assert count == 2
        for alert_id in ("a-active", "a-ack"):
            item = _mock_aws.get_item(
                Key={"skymiles_number": "1000001", "alert_id": alert_id}
            )["Item"]
            assert item["status"] == AlertStatus.RESOLVED.value
            assert item["resolution"] == "Auto-resolved: itinerary changed"
            assert "resolved_at" in item

    def test_leaves_alerts_for_other_itineraries_unchanged(self, _mock_aws):
        save_alert(_make_alert(alert_id="a-match", itinerary_ref="DL-CONF1"))
        save_alert(_make_alert(alert_id="a-other", itinerary_ref="DL-CONF2"))

        count = resolve_alerts_for_itinerary("1000001", "DL-CONF1", "Itinerary changed")

        assert count == 1
        other = _mock_aws.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-other"}
        )["Item"]
        assert other["status"] == AlertStatus.ACTIVE.value

    def test_skips_already_resolved_and_expired_alerts(self, _mock_aws):
        save_alert(
            _make_alert(
                alert_id="a-res",
                itinerary_ref="DL-CONF1",
                status=AlertStatus.RESOLVED,
                resolution="Original resolution",
            )
        )
        save_alert(
            _make_alert(
                alert_id="a-exp",
                itinerary_ref="DL-CONF1",
                status=AlertStatus.EXPIRED,
            )
        )

        count = resolve_alerts_for_itinerary("1000001", "DL-CONF1", "New resolution")

        assert count == 0
        res_item = _mock_aws.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-res"}
        )["Item"]
        exp_item = _mock_aws.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-exp"}
        )["Item"]
        assert res_item["resolution"] == "Original resolution"
        assert exp_item["status"] == AlertStatus.EXPIRED.value

    def test_does_not_affect_other_members_on_same_itinerary(self, _mock_aws):
        save_alert(
            _make_alert(
                skymiles_number="1000001",
                alert_id="a-1",
                itinerary_ref="DL-SHARED",
            )
        )
        save_alert(
            _make_alert(
                skymiles_number="2000002",
                alert_id="a-2",
                itinerary_ref="DL-SHARED",
            )
        )

        count = resolve_alerts_for_itinerary("1000001", "DL-SHARED", "Re-evaluating")

        assert count == 1
        other_member = _mock_aws.get_item(
            Key={"skymiles_number": "2000002", "alert_id": "a-2"}
        )["Item"]
        assert other_member["status"] == AlertStatus.ACTIVE.value

    def test_returns_zero_when_no_matching_alerts(self):
        count = resolve_alerts_for_itinerary("1000001", "DL-NONE", "No alerts")

        assert count == 0


class TestGetAlertsByItinerary:
    """Itinerary GSI queries return alerts across all travelers on the booking."""

    def test_returns_alerts_across_multiple_travelers_for_itinerary(self):
        save_alert(
            _make_alert(
                skymiles_number="1000001",
                alert_id="a-1",
                itinerary_ref="DL-GROUP",
            )
        )
        save_alert(
            _make_alert(
                skymiles_number="2000002",
                alert_id="a-2",
                itinerary_ref="DL-GROUP",
            )
        )

        items = get_alerts_by_itinerary("DL-GROUP")

        assert {(i["skymiles_number"], i["alert_id"]) for i in items} == {
            ("1000001", "a-1"),
            ("2000002", "a-2"),
        }

    def test_excludes_alerts_for_other_itineraries(self):
        save_alert(_make_alert(alert_id="a-1", itinerary_ref="DL-GROUP"))
        save_alert(_make_alert(alert_id="a-2", itinerary_ref="DL-OTHER"))

        items = get_alerts_by_itinerary("DL-GROUP")

        assert [i["alert_id"] for i in items] == ["a-1"]

    def test_returns_empty_list_when_no_alerts_for_itinerary(self):
        items = get_alerts_by_itinerary("DL-MISSING")

        assert items == []


class TestGetGroupAlertSummary:
    """Group alert summaries partition itinerary alerts by each traveler's SkyMiles number."""

    def test_groups_alerts_by_skymiles_number_for_booking(self):
        save_alert(
            _make_alert(
                skymiles_number="1000001",
                alert_id="a-1",
                alert_type=AlertType.PASSPORT,
                itinerary_ref="DL-GROUP",
            )
        )
        save_alert(
            _make_alert(
                skymiles_number="1000001",
                alert_id="a-2",
                alert_type=AlertType.VISA,
                itinerary_ref="DL-GROUP",
            )
        )
        save_alert(
            _make_alert(
                skymiles_number="2000002",
                alert_id="a-3",
                alert_type=AlertType.VISA,
                itinerary_ref="DL-GROUP",
            )
        )

        summary = get_group_alert_summary("DL-GROUP")

        assert set(summary.keys()) == {"1000001", "2000002"}
        assert {i["alert_id"] for i in summary["1000001"]} == {"a-1", "a-2"}
        assert [i["alert_id"] for i in summary["2000002"]] == ["a-3"]

    def test_returns_empty_dict_when_no_alerts_exist(self):
        summary = get_group_alert_summary("DL-EMPTY")

        assert summary == {}


class TestExpireStaleAlerts:
    """Stale alert expiration transitions only past-TTL actionable alerts to EXPIRED."""

    def test_expires_active_and_acknowledged_alerts_past_ttl(self, _mock_aws):
        save_alert(
            _make_alert(
                alert_id="a-active",
                status=AlertStatus.ACTIVE,
                ttl=PAST_TTL_EPOCH,
            )
        )
        save_alert(
            _make_alert(
                alert_id="a-ack",
                status=AlertStatus.ACKNOWLEDGED,
                ttl=PAST_TTL_EPOCH,
            )
        )

        count = expire_stale_alerts("1000001")

        assert count == 2
        for alert_id in ("a-active", "a-ack"):
            item = _mock_aws.get_item(
                Key={"skymiles_number": "1000001", "alert_id": alert_id}
            )["Item"]
            assert item["status"] == AlertStatus.EXPIRED.value

    def test_skips_alerts_without_ttl(self, _mock_aws):
        save_alert(_make_alert(alert_id="a-no-ttl", ttl=None))

        count = expire_stale_alerts("1000001")

        assert count == 0
        item = _mock_aws.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-no-ttl"}
        )["Item"]
        assert item["status"] == AlertStatus.ACTIVE.value

    def test_skips_alerts_with_future_ttl(self, _mock_aws):
        save_alert(_make_alert(alert_id="a-future", ttl=FUTURE_TTL_EPOCH))

        count = expire_stale_alerts("1000001")

        assert count == 0
        item = _mock_aws.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-future"}
        )["Item"]
        assert item["status"] == AlertStatus.ACTIVE.value

    def test_skips_already_resolved_and_expired_alerts_past_ttl(self, _mock_aws):
        save_alert(
            _make_alert(
                alert_id="a-res",
                status=AlertStatus.RESOLVED,
                ttl=PAST_TTL_EPOCH,
            )
        )
        save_alert(
            _make_alert(
                alert_id="a-exp",
                status=AlertStatus.EXPIRED,
                ttl=PAST_TTL_EPOCH,
            )
        )

        count = expire_stale_alerts("1000001")

        assert count == 0
        res_item = _mock_aws.get_item(
            Key={"skymiles_number": "1000001", "alert_id": "a-res"}
        )["Item"]
        assert res_item["status"] == AlertStatus.RESOLVED.value

    def test_does_not_affect_other_members_stale_alerts(self, _mock_aws):
        save_alert(
            _make_alert(
                skymiles_number="1000001",
                alert_id="a-1",
                ttl=PAST_TTL_EPOCH,
            )
        )
        save_alert(
            _make_alert(
                skymiles_number="2000002",
                alert_id="a-2",
                ttl=PAST_TTL_EPOCH,
            )
        )

        count = expire_stale_alerts("1000001")

        assert count == 1
        other = _mock_aws.get_item(
            Key={"skymiles_number": "2000002", "alert_id": "a-2"}
        )["Item"]
        assert other["status"] == AlertStatus.ACTIVE.value

    def test_returns_zero_when_member_has_no_alerts(self):
        count = expire_stale_alerts("9999999")

        assert count == 0
