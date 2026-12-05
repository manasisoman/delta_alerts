"""Tests for DynamoDB-backed alert persistence in alert_store."""

from datetime import datetime

import boto3
import moto
import pytest

import src.services.alert_store as alert_store_mod
from src.models.types import AlertRecord, AlertSeverity, AlertStatus, AlertType


MEMBER = "1234567890"
OTHER_MEMBER = "5555555555"
FAR_FUTURE_TTL = int(datetime(2030, 1, 1).timestamp())
PAST_TTL = int(datetime(2020, 1, 1).timestamp())


@pytest.fixture(autouse=True)
def _mock_aws():
    """Activate moto and patch alert_store's module-level table (with the itinerary GSI)."""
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
            yield
        finally:
            alert_store_mod.dynamodb = orig_dynamodb
            alert_store_mod.table = orig_table


def _make_alert(**overrides) -> AlertRecord:
    """Build a valid ACTIVE AlertRecord with optional field overrides."""
    fields = {
        "alert_id": "alert-1",
        "skymiles_number": MEMBER,
        "alert_type": AlertType.PASSPORT,
        "severity": AlertSeverity.WARNING,
        "reasons": ["Passport expires soon"],
        "created_at": "2030-01-01T00:00:00",
        "itinerary_ref": "DL-TEST",
    }
    fields.update(overrides)
    return AlertRecord(**fields)


def _get_item(alert_id: str = "alert-1", skymiles_number: str = MEMBER) -> dict:
    return alert_store_mod.table.get_item(
        Key={"skymiles_number": skymiles_number, "alert_id": alert_id}
    )["Item"]


class TestSaveAlert:
    """save_alert persists required fields and only writes optional fields when set."""

    def test_required_fields_persisted(self):
        alert = _make_alert()

        alert_store_mod.save_alert(alert)

        item = _get_item()
        assert item["alert_type"] == "PASSPORT"
        assert item["severity"] == "WARNING"
        assert item["reasons"] == ["Passport expires soon"]
        assert item["created_at"] == "2030-01-01T00:00:00"
        assert item["itinerary_ref"] == "DL-TEST"
        assert item["status"] == "ACTIVE"

    def test_optional_fields_omitted_when_none(self):
        alert = _make_alert()

        alert_store_mod.save_alert(alert)

        item = _get_item()
        assert "ttl" not in item
        assert "resolved_at" not in item
        assert "resolution" not in item

    def test_ttl_persisted_when_set(self):
        alert = _make_alert(ttl=FAR_FUTURE_TTL)

        alert_store_mod.save_alert(alert)

        assert int(_get_item()["ttl"]) == FAR_FUTURE_TTL

    def test_resolved_at_persisted_when_set(self):
        alert = _make_alert(resolved_at="2030-02-01T00:00:00")

        alert_store_mod.save_alert(alert)

        assert _get_item()["resolved_at"] == "2030-02-01T00:00:00"

    def test_resolution_persisted_when_set(self):
        alert = _make_alert(resolution="Passport renewed")

        alert_store_mod.save_alert(alert)

        assert _get_item()["resolution"] == "Passport renewed"


class TestGetAlertsByMember:
    """get_alerts_by_member returns every alert for the member, regardless of status."""

    def test_returns_all_alerts_for_member(self):
        alert_store_mod.save_alert(_make_alert(alert_id="a1"))
        alert_store_mod.save_alert(_make_alert(alert_id="a2", status=AlertStatus.RESOLVED))

        items = alert_store_mod.get_alerts_by_member(MEMBER)

        assert {i["alert_id"] for i in items} == {"a1", "a2"}

    def test_excludes_other_members(self):
        alert_store_mod.save_alert(_make_alert(skymiles_number=OTHER_MEMBER))

        items = alert_store_mod.get_alerts_by_member(MEMBER)

        assert items == []


class TestAlertStatusTransitions:
    """acknowledge_alert and resolve_alert update status and resolution metadata."""

    def test_acknowledge_sets_status(self):
        alert_store_mod.save_alert(_make_alert())

        alert_store_mod.acknowledge_alert(MEMBER, "alert-1")

        assert _get_item()["status"] == "ACKNOWLEDGED"

    def test_resolve_sets_status_resolution_and_timestamp(self):
        alert_store_mod.save_alert(_make_alert())

        alert_store_mod.resolve_alert(MEMBER, "alert-1", "Passport renewed")

        item = _get_item()
        assert item["status"] == "RESOLVED"
        assert item["resolution"] == "Passport renewed"
        datetime.fromisoformat(item["resolved_at"])


class TestGetActiveAlerts:
    """get_active_alerts only returns ACTIVE or ACKNOWLEDGED alerts."""

    def test_filters_by_actionable_status(self):
        alert_store_mod.save_alert(_make_alert(alert_id="active"))
        alert_store_mod.save_alert(_make_alert(alert_id="ack", status=AlertStatus.ACKNOWLEDGED))
        alert_store_mod.save_alert(_make_alert(alert_id="resolved", status=AlertStatus.RESOLVED))
        alert_store_mod.save_alert(_make_alert(alert_id="expired", status=AlertStatus.EXPIRED))

        items = alert_store_mod.get_active_alerts(MEMBER)

        assert {i["alert_id"] for i in items} == {"active", "ack"}

    def test_no_alerts_returns_empty_list(self):
        items = alert_store_mod.get_active_alerts(MEMBER)

        assert items == []


class TestResolveAlertsForItinerary:
    """resolve_alerts_for_itinerary resolves only actionable alerts on the changed itinerary."""

    def test_resolves_active_and_acknowledged_on_matching_itinerary(self):
        alert_store_mod.save_alert(_make_alert(alert_id="active"))
        alert_store_mod.save_alert(_make_alert(alert_id="ack", status=AlertStatus.ACKNOWLEDGED))

        count = alert_store_mod.resolve_alerts_for_itinerary(MEMBER, "DL-TEST", "Itinerary changed")

        assert count == 2
        for alert_id in ("active", "ack"):
            item = _get_item(alert_id)
            assert item["status"] == "RESOLVED"
            assert item["resolution"] == "Itinerary changed"

    def test_ignores_alerts_on_other_itineraries(self):
        alert_store_mod.save_alert(_make_alert(itinerary_ref="DL-OTHER"))

        count = alert_store_mod.resolve_alerts_for_itinerary(MEMBER, "DL-TEST", "Itinerary changed")

        assert count == 0
        assert _get_item()["status"] == "ACTIVE"

    def test_ignores_already_resolved_or_expired_alerts(self):
        alert_store_mod.save_alert(
            _make_alert(alert_id="resolved", status=AlertStatus.RESOLVED, resolution="Earlier fix")
        )
        alert_store_mod.save_alert(_make_alert(alert_id="expired", status=AlertStatus.EXPIRED))

        count = alert_store_mod.resolve_alerts_for_itinerary(MEMBER, "DL-TEST", "Itinerary changed")

        assert count == 0
        assert _get_item("resolved")["resolution"] == "Earlier fix"
        assert _get_item("expired")["status"] == "EXPIRED"

    def test_no_alerts_returns_zero(self):
        count = alert_store_mod.resolve_alerts_for_itinerary(MEMBER, "DL-TEST", "Itinerary changed")

        assert count == 0


class TestGroupItineraryQueries:
    """Itinerary GSI queries span every traveler on a booking and group by SkyMiles number."""

    def test_get_alerts_by_itinerary_spans_travelers(self):
        alert_store_mod.save_alert(_make_alert(alert_id="a1"))
        alert_store_mod.save_alert(_make_alert(alert_id="a2", skymiles_number=OTHER_MEMBER))
        alert_store_mod.save_alert(_make_alert(alert_id="a3", itinerary_ref="DL-OTHER"))

        items = alert_store_mod.get_alerts_by_itinerary("DL-TEST")

        assert {i["alert_id"] for i in items} == {"a1", "a2"}

    def test_get_alerts_by_itinerary_unknown_booking(self):
        items = alert_store_mod.get_alerts_by_itinerary("DL-NONE")

        assert items == []

    def test_group_summary_groups_by_member(self):
        alert_store_mod.save_alert(_make_alert(alert_id="a1"))
        alert_store_mod.save_alert(_make_alert(alert_id="a2", alert_type=AlertType.VISA))
        alert_store_mod.save_alert(_make_alert(alert_id="b1", skymiles_number=OTHER_MEMBER))

        summary = alert_store_mod.get_group_alert_summary("DL-TEST")

        assert set(summary) == {MEMBER, OTHER_MEMBER}
        assert {a["alert_id"] for a in summary[MEMBER]} == {"a1", "a2"}
        assert [a["alert_id"] for a in summary[OTHER_MEMBER]] == ["b1"]

    def test_group_summary_empty_booking(self):
        summary = alert_store_mod.get_group_alert_summary("DL-NONE")

        assert summary == {}


class TestExpireStaleAlerts:
    """expire_stale_alerts marks only actionable alerts whose TTL has passed as EXPIRED."""

    def test_past_ttl_active_alert_expired(self):
        alert_store_mod.save_alert(_make_alert(ttl=PAST_TTL))

        count = alert_store_mod.expire_stale_alerts(MEMBER)

        assert count == 1
        assert _get_item()["status"] == "EXPIRED"

    def test_past_ttl_acknowledged_alert_expired(self):
        alert_store_mod.save_alert(_make_alert(ttl=PAST_TTL, status=AlertStatus.ACKNOWLEDGED))

        count = alert_store_mod.expire_stale_alerts(MEMBER)

        assert count == 1
        assert _get_item()["status"] == "EXPIRED"

    def test_future_ttl_not_expired(self):
        alert_store_mod.save_alert(_make_alert(ttl=FAR_FUTURE_TTL))

        count = alert_store_mod.expire_stale_alerts(MEMBER)

        assert count == 0
        assert _get_item()["status"] == "ACTIVE"

    def test_missing_ttl_skipped(self):
        alert_store_mod.save_alert(_make_alert())

        count = alert_store_mod.expire_stale_alerts(MEMBER)

        assert count == 0
        assert _get_item()["status"] == "ACTIVE"

    def test_past_ttl_resolved_alert_not_changed(self):
        alert_store_mod.save_alert(_make_alert(ttl=PAST_TTL, status=AlertStatus.RESOLVED))

        count = alert_store_mod.expire_stale_alerts(MEMBER)

        assert count == 0
        assert _get_item()["status"] == "RESOLVED"

    def test_counts_only_stale_alerts_in_mixed_set(self):
        alert_store_mod.save_alert(_make_alert(alert_id="stale", ttl=PAST_TTL))
        alert_store_mod.save_alert(_make_alert(alert_id="fresh", ttl=FAR_FUTURE_TTL))
        alert_store_mod.save_alert(_make_alert(alert_id="no-ttl"))

        count = alert_store_mod.expire_stale_alerts(MEMBER)

        assert count == 1
        assert _get_item("stale")["status"] == "EXPIRED"
        assert _get_item("fresh")["status"] == "ACTIVE"
