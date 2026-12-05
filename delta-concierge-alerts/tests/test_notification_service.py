"""Tests for SNS push notification formatting and delivery."""

import json
from datetime import date

import boto3
import moto
import pytest
from moto.core import DEFAULT_ACCOUNT_ID
from moto.sns.models import sns_backends

import src.services.notification_service as notif_mod
from src.models.types import (
    AlertRecord,
    AlertSeverity,
    AlertType,
    GroupEvaluationResult,
    NotificationPayload,
    PassportEvaluation,
    TravelerAlertSummary,
    VisaEvaluation,
)
from src.services.notification_service import (
    send_group_notification,
    send_push_notification,
)
from tests.conftest import make_itinerary, make_profile, make_segment


@pytest.fixture(autouse=True)
def _mock_aws():
    """Activate moto SNS and patch the module-level client for every test."""
    with moto.mock_aws():
        sns = boto3.client("sns", region_name="us-east-1")
        app_arn = sns.create_platform_application(
            Name="TestApp", Platform="GCM",
            Attributes={"PlatformCredential": "fake"},
        )["PlatformApplicationArn"]
        endpoint_arn = sns.create_platform_endpoint(
            PlatformApplicationArn=app_arn, Token="primary-token",
        )["EndpointArn"]

        orig_sns_client = notif_mod.sns_client
        notif_mod.sns_client = sns
        try:
            yield endpoint_arn
        finally:
            notif_mod.sns_client = orig_sns_client


@pytest.fixture
def endpoint_arn(_mock_aws):
    """Expose the moto SNS endpoint ARN created by _mock_aws."""
    return _mock_aws


def _published(endpoint_arn: str) -> list[dict]:
    """Return decoded JSON messages delivered to a moto platform endpoint."""
    endpoint = sns_backends[DEFAULT_ACCOUNT_ID]["us-east-1"].platform_endpoints[endpoint_arn]
    return [json.loads(m) for m in endpoint.messages.values()]


def _payload(endpoint_arn: str, **overrides) -> NotificationPayload:
    """Build a valid NotificationPayload with optional field overrides."""
    fields = {
        "endpoint_arn": endpoint_arn,
        "alert_record": AlertRecord(
            alert_id="alert-1",
            skymiles_number="9999999",
            alert_type=AlertType.PASSPORT,
            severity=AlertSeverity.WARNING,
            reasons=["Passport expires soon"],
            created_at="2030-01-01T00:00:00+00:00",
            itinerary_ref="DL-TEST",
        ),
        "title": "Delta Concierge Alert",
        "body": "Your passport expires soon.",
        "push_data": {"alert_id": "alert-1", "severity": "WARNING"},
    }
    fields.update(overrides)
    return NotificationPayload(**fields)


def _summary(
    first_name: str = "Jane",
    last_name: str = "Doe",
    passport_alert: bool = False,
    passport_severity: AlertSeverity | None = None,
    passport_reasons: list[str] | None = None,
    visa_alert: bool = False,
    visa_severity: AlertSeverity | None = None,
    visa_reasons: list[str] | None = None,
) -> TravelerAlertSummary:
    """Build a TravelerAlertSummary; defaults to a traveler with no issues."""
    profile = make_profile(passport_expiry=date(2035, 1, 1))
    segments = make_itinerary(
        make_segment(departure=date(2030, 9, 1), arrival=date(2030, 9, 2))
    ).segments
    return TravelerAlertSummary(
        skymiles_number=profile.skymiles_number,
        first_name=first_name,
        last_name=last_name,
        passport_result=PassportEvaluation(
            profile=profile,
            segments_evaluated=segments,
            is_alert_required=passport_alert,
            severity=passport_severity,
            reasons=passport_reasons or [],
            validation_errors=[],
        ),
        visa_result=VisaEvaluation(
            profile=profile,
            segments_evaluated=segments,
            is_alert_required=visa_alert,
            severity=visa_severity,
            reasons=visa_reasons or [],
            validation_errors=[],
        ),
    )


def _group(
    *summaries: TravelerAlertSummary,
    group_severity: AlertSeverity | None = None,
    confirmation: str = "DL-GROUP",
) -> GroupEvaluationResult:
    """Build a GroupEvaluationResult from traveler summaries."""
    return GroupEvaluationResult(
        confirmation_number=confirmation,
        traveler_summaries=list(summaries),
        group_severity=group_severity,
    )


def _group_body(endpoint_arn: str) -> str:
    """Return the default body of the single group message sent to endpoint_arn."""
    messages = _published(endpoint_arn)
    assert len(messages) == 1
    return messages[0]["default"]


class TestSendPushNotification:
    """Individual pushes publish a JSON message with default, APNS and GCM variants."""

    def test_publishes_to_target_endpoint(self, endpoint_arn):
        payload = _payload(endpoint_arn)

        response = send_push_notification(payload)

        assert "MessageId" in response
        assert len(_published(endpoint_arn)) == 1

    def test_default_message_is_body(self, endpoint_arn):
        payload = _payload(endpoint_arn)

        send_push_notification(payload)

        assert _published(endpoint_arn)[0]["default"] == "Your passport expires soon."

    def test_apns_message_has_alert_sound_and_flattened_push_data(self, endpoint_arn):
        payload = _payload(endpoint_arn)

        send_push_notification(payload)

        apns = json.loads(_published(endpoint_arn)[0]["APNS"])
        assert apns["aps"]["alert"] == {
            "title": "Delta Concierge Alert",
            "body": "Your passport expires soon.",
        }
        assert apns["aps"]["sound"] == "default"
        assert apns["alert_id"] == "alert-1"
        assert apns["severity"] == "WARNING"

    def test_gcm_message_has_notification_and_nested_data(self, endpoint_arn):
        payload = _payload(endpoint_arn)

        send_push_notification(payload)

        gcm = json.loads(_published(endpoint_arn)[0]["GCM"])
        assert gcm["notification"] == {
            "title": "Delta Concierge Alert",
            "body": "Your passport expires soon.",
        }
        assert gcm["data"] == {"alert_id": "alert-1", "severity": "WARNING"}

    def test_empty_push_data(self, endpoint_arn):
        payload = _payload(endpoint_arn, push_data={})

        send_push_notification(payload)

        message = _published(endpoint_arn)[0]
        assert json.loads(message["GCM"])["data"] == {}
        assert set(json.loads(message["APNS"])) == {"aps"}


class TestGroupAllClear:
    """When no traveler needs action, the body reports everyone as cleared."""

    def test_all_travelers_clean(self, endpoint_arn):
        group = _group(_summary(), _summary(first_name="Tim"))

        send_group_notification(endpoint_arn, group)

        assert _group_body(endpoint_arn) == "All 2 travelers are cleared for travel."

    def test_empty_group(self, endpoint_arn):
        group = _group()

        send_group_notification(endpoint_arn, group)

        assert _group_body(endpoint_arn) == "All 0 travelers are cleared for travel."

    def test_returns_publish_response(self, endpoint_arn):
        group = _group(_summary())

        response = send_group_notification(endpoint_arn, group)

        assert "MessageId" in response


class TestGroupPassportIssues:
    """Passport alerts count only when required and WARNING or CRITICAL."""

    def test_passport_warning_included(self, endpoint_arn):
        group = _group(_summary(
            passport_alert=True,
            passport_severity=AlertSeverity.WARNING,
            passport_reasons=["passport expiring"],
        ))

        send_group_notification(endpoint_arn, group)

        assert _group_body(endpoint_arn) == (
            "1 of 1 travelers need action: Jane Doe - passport expiring"
        )

    def test_passport_critical_included(self, endpoint_arn):
        group = _group(_summary(
            passport_alert=True,
            passport_severity=AlertSeverity.CRITICAL,
            passport_reasons=["passport expired"],
        ))

        send_group_notification(endpoint_arn, group)

        assert "Jane Doe - passport expired" in _group_body(endpoint_arn)

    def test_passport_info_excluded(self, endpoint_arn):
        group = _group(_summary(
            passport_alert=True,
            passport_severity=AlertSeverity.INFO,
            passport_reasons=["renew soon"],
        ))

        send_group_notification(endpoint_arn, group)

        assert _group_body(endpoint_arn) == "All 1 travelers are cleared for travel."

    def test_passport_alert_without_severity_excluded(self, endpoint_arn):
        group = _group(_summary(
            passport_alert=True,
            passport_severity=None,
            passport_reasons=["unknown"],
        ))

        send_group_notification(endpoint_arn, group)

        assert _group_body(endpoint_arn) == "All 1 travelers are cleared for travel."

    def test_passport_severity_without_alert_required_excluded(self, endpoint_arn):
        group = _group(_summary(
            passport_alert=False,
            passport_severity=AlertSeverity.CRITICAL,
            passport_reasons=["stale"],
        ))

        send_group_notification(endpoint_arn, group)

        assert _group_body(endpoint_arn) == "All 1 travelers are cleared for travel."

    def test_multiple_passport_reasons_joined_with_semicolons(self, endpoint_arn):
        group = _group(_summary(
            passport_alert=True,
            passport_severity=AlertSeverity.CRITICAL,
            passport_reasons=["passport expired", "below Schengen minimum"],
        ))

        send_group_notification(endpoint_arn, group)

        assert _group_body(endpoint_arn).endswith(
            "Jane Doe - passport expired; below Schengen minimum"
        )


class TestGroupVisaIssues:
    """Visa alerts count only when required and WARNING or CRITICAL."""

    def test_visa_warning_included(self, endpoint_arn):
        group = _group(_summary(
            visa_alert=True,
            visa_severity=AlertSeverity.WARNING,
            visa_reasons=["visa required for China"],
        ))

        send_group_notification(endpoint_arn, group)

        assert _group_body(endpoint_arn) == (
            "1 of 1 travelers need action: Jane Doe - visa required for China"
        )

    def test_visa_critical_included(self, endpoint_arn):
        group = _group(_summary(
            visa_alert=True,
            visa_severity=AlertSeverity.CRITICAL,
            visa_reasons=["transit visa required for layover in CN"],
        ))

        send_group_notification(endpoint_arn, group)

        assert "transit visa required for layover in CN" in _group_body(endpoint_arn)

    def test_visa_info_excluded(self, endpoint_arn):
        group = _group(_summary(
            visa_alert=True,
            visa_severity=AlertSeverity.INFO,
            visa_reasons=["e-visa available"],
        ))

        send_group_notification(endpoint_arn, group)

        assert _group_body(endpoint_arn) == "All 1 travelers are cleared for travel."

    def test_visa_alert_without_severity_excluded(self, endpoint_arn):
        group = _group(_summary(
            visa_alert=True,
            visa_severity=None,
            visa_reasons=["unknown"],
        ))

        send_group_notification(endpoint_arn, group)

        assert _group_body(endpoint_arn) == "All 1 travelers are cleared for travel."

    def test_visa_severity_without_alert_required_excluded(self, endpoint_arn):
        group = _group(_summary(
            visa_alert=False,
            visa_severity=AlertSeverity.WARNING,
            visa_reasons=["stale"],
        ))

        send_group_notification(endpoint_arn, group)

        assert _group_body(endpoint_arn) == "All 1 travelers are cleared for travel."


class TestGroupActionItemAggregation:
    """Action items list each affected traveler once, in order, with combined issues."""

    def test_passport_and_visa_issues_combined_for_one_traveler(self, endpoint_arn):
        group = _group(_summary(
            passport_alert=True,
            passport_severity=AlertSeverity.WARNING,
            passport_reasons=["passport expiring"],
            visa_alert=True,
            visa_severity=AlertSeverity.CRITICAL,
            visa_reasons=["visa expires before departure"],
        ))

        send_group_notification(endpoint_arn, group)

        assert _group_body(endpoint_arn) == (
            "1 of 1 travelers need action: "
            "Jane Doe - passport expiring, visa expires before departure"
        )

    def test_counts_only_travelers_needing_action(self, endpoint_arn):
        group = _group(
            _summary(
                first_name="Jane",
                passport_alert=True,
                passport_severity=AlertSeverity.WARNING,
                passport_reasons=["passport expiring"],
            ),
            _summary(first_name="Ann"),
            _summary(
                first_name="Tim",
                last_name="Smith",
                visa_alert=True,
                visa_severity=AlertSeverity.CRITICAL,
                visa_reasons=["visa required for China"],
            ),
            _summary(first_name="Bob"),
        )

        send_group_notification(endpoint_arn, group)

        assert _group_body(endpoint_arn) == (
            "2 of 4 travelers need action: "
            "Jane Doe - passport expiring; Tim Smith - visa required for China"
        )


class TestGroupMessageFormat:
    """Group pushes carry the title, confirmation number and group severity."""

    def test_apns_and_gcm_carry_title_body_and_metadata(self, endpoint_arn):
        group = _group(
            _summary(
                passport_alert=True,
                passport_severity=AlertSeverity.CRITICAL,
                passport_reasons=["passport expired"],
            ),
            group_severity=AlertSeverity.CRITICAL,
            confirmation="DL-ABC123",
        )

        send_group_notification(endpoint_arn, group)

        message = _published(endpoint_arn)[0]
        apns = json.loads(message["APNS"])
        gcm = json.loads(message["GCM"])
        title = "Delta Concierge \u2014 Group Travel Alert"
        assert apns["aps"]["alert"] == {"title": title, "body": message["default"]}
        assert apns["aps"]["sound"] == "default"
        assert apns["confirmation_number"] == "DL-ABC123"
        assert apns["group_severity"] == "CRITICAL"
        assert gcm["notification"] == {"title": title, "body": message["default"]}
        assert gcm["data"] == {
            "confirmation_number": "DL-ABC123",
            "group_severity": "CRITICAL",
        }

    def test_group_severity_none_reported_as_ok(self, endpoint_arn):
        group = _group(_summary(), group_severity=None)

        send_group_notification(endpoint_arn, group)

        message = _published(endpoint_arn)[0]
        assert json.loads(message["APNS"])["group_severity"] == "OK"
        assert json.loads(message["GCM"])["data"]["group_severity"] == "OK"

    def test_sends_only_to_primary_endpoint(self, endpoint_arn):
        sns = notif_mod.sns_client
        app_arn = sns.list_platform_applications()["PlatformApplications"][0][
            "PlatformApplicationArn"
        ]
        other_arn = sns.create_platform_endpoint(
            PlatformApplicationArn=app_arn, Token="other-token",
        )["EndpointArn"]
        group = _group(_summary())

        send_group_notification(endpoint_arn, group)

        assert len(_published(endpoint_arn)) == 1
        assert _published(other_arn) == []
