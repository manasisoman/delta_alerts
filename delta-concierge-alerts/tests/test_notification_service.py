"""Unit tests for the SNS push notification service."""

import json
from datetime import date

import boto3
import moto
from moto.core import DEFAULT_ACCOUNT_ID
from moto.sns.models import sns_backends
import pytest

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
from tests.conftest import make_profile


@pytest.fixture(autouse=True)
def _mock_sns():
    """Activate moto SNS mock and patch module-level sns_client for every test."""
    with moto.mock_aws():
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

        orig_sns_client = notif_mod.sns_client
        notif_mod.sns_client = sns

        try:
            yield endpoint_arn
        finally:
            notif_mod.sns_client = orig_sns_client


@pytest.fixture
def endpoint_arn(_mock_sns):
    """Expose the moto SNS endpoint ARN created by _mock_sns."""
    return _mock_sns


def _get_published_messages(endpoint_arn: str) -> dict[str, dict]:
    """Return all SNS messages published to an endpoint keyed by MessageId."""
    backend = sns_backends[DEFAULT_ACCOUNT_ID]["us-east-1"]
    raw_messages = backend.platform_endpoints[endpoint_arn].messages
    return {msg_id: json.loads(raw) for msg_id, raw in raw_messages.items()}


def _make_alert_record(**overrides) -> AlertRecord:
    """Build an AlertRecord with sensible defaults."""
    defaults = {
        "alert_id": "ALERT-001",
        "skymiles_number": "1234567890",
        "alert_type": AlertType.VISA,
        "severity": AlertSeverity.CRITICAL,
        "reasons": ["No visa on file for CN"],
        "created_at": "2030-01-01T00:00:00",
        "itinerary_ref": "DL-TEST",
    }
    defaults.update(overrides)
    return AlertRecord(**defaults)


def _make_payload(endpoint_arn: str, **overrides) -> NotificationPayload:
    """Build a NotificationPayload with sensible defaults."""
    defaults = {
        "endpoint_arn": endpoint_arn,
        "alert_record": _make_alert_record(),
        "title": "Delta Concierge — Visa Alert",
        "body": "No visa on file for CN",
        "push_data": {
            "alert_id": "ALERT-001",
            "alert_type": "VISA",
            "severity": "CRITICAL",
            "itinerary_ref": "DL-TEST",
        },
    }
    defaults.update(overrides)
    return NotificationPayload(**defaults)


def _make_passport_eval(
    is_alert_required: bool = False,
    severity: AlertSeverity | None = None,
    reasons: list[str] | None = None,
) -> PassportEvaluation:
    """Build a PassportEvaluation with sensible defaults."""
    return PassportEvaluation(
        profile=make_profile(passport_expiry=date(2032, 1, 1)),
        segments_evaluated=[],
        is_alert_required=is_alert_required,
        severity=severity,
        reasons=reasons if reasons is not None else [],
        validation_errors=[],
    )


def _make_visa_eval(
    is_alert_required: bool = False,
    severity: AlertSeverity | None = None,
    reasons: list[str] | None = None,
) -> VisaEvaluation:
    """Build a VisaEvaluation with sensible defaults."""
    return VisaEvaluation(
        profile=make_profile(passport_expiry=date(2032, 1, 1)),
        segments_evaluated=[],
        is_alert_required=is_alert_required,
        severity=severity,
        reasons=reasons if reasons is not None else [],
        validation_errors=[],
    )


def _make_traveler_summary(
    skymiles_number: str = "1000001",
    first_name: str = "Jane",
    last_name: str = "Doe",
    passport_result: PassportEvaluation | None = None,
    visa_result: VisaEvaluation | None = None,
) -> TravelerAlertSummary:
    """Build a TravelerAlertSummary with clean defaults."""
    return TravelerAlertSummary(
        skymiles_number=skymiles_number,
        first_name=first_name,
        last_name=last_name,
        passport_result=passport_result or _make_passport_eval(),
        visa_result=visa_result or _make_visa_eval(),
    )


def _make_group_result(
    traveler_summaries: list[TravelerAlertSummary] | None = None,
    confirmation_number: str = "DL-GRP-1",
    group_severity: AlertSeverity | None = None,
) -> GroupEvaluationResult:
    """Build a GroupEvaluationResult with sensible defaults."""
    return GroupEvaluationResult(
        confirmation_number=confirmation_number,
        traveler_summaries=(
            traveler_summaries
            if traveler_summaries is not None
            else [_make_traveler_summary()]
        ),
        group_severity=group_severity,
    )


class TestPushNotificationDelivery:
    """Per-traveler push notifications publish properly formatted APNS, GCM, and default payloads."""

    def test_publishes_to_sns_and_returns_message_id(self, endpoint_arn):
        payload = _make_payload(endpoint_arn)

        response = send_push_notification(payload)

        assert "MessageId" in response
        messages = _get_published_messages(endpoint_arn)
        assert response["MessageId"] in messages

    def test_formats_default_apns_and_gcm_payloads(self, endpoint_arn):
        payload = _make_payload(endpoint_arn)

        response = send_push_notification(payload)

        envelope = _get_published_messages(endpoint_arn)[response["MessageId"]]
        assert envelope["default"] == payload.body

        apns = json.loads(envelope["APNS"])
        assert apns["aps"] == {
            "alert": {"title": payload.title, "body": payload.body},
            "sound": "default",
        }
        assert apns["alert_id"] == "ALERT-001"
        assert apns["alert_type"] == "VISA"
        assert apns["severity"] == "CRITICAL"
        assert apns["itinerary_ref"] == "DL-TEST"

        gcm = json.loads(envelope["GCM"])
        assert gcm["notification"] == {"title": payload.title, "body": payload.body}
        assert gcm["data"] == payload.push_data

    def test_empty_push_data_produces_valid_platform_payloads(self, endpoint_arn):
        payload = _make_payload(endpoint_arn, push_data={})

        response = send_push_notification(payload)

        envelope = _get_published_messages(endpoint_arn)[response["MessageId"]]
        apns = json.loads(envelope["APNS"])
        gcm = json.loads(envelope["GCM"])
        assert set(apns.keys()) == {"aps"}
        assert gcm["data"] == {}


class TestGroupNotificationCleared:
    """Groups with no WARNING or CRITICAL issues report all travelers cleared."""

    def test_all_travelers_cleared_body_and_ok_severity(self, endpoint_arn):
        summaries = [
            _make_traveler_summary(skymiles_number="1", first_name="Jane", last_name="Doe"),
            _make_traveler_summary(skymiles_number="2", first_name="John", last_name="Smith"),
        ]
        group_result = _make_group_result(
            traveler_summaries=summaries,
            group_severity=None,
        )

        response = send_group_notification(endpoint_arn, group_result)

        envelope = _get_published_messages(endpoint_arn)[response["MessageId"]]
        assert envelope["default"] == "All 2 travelers are cleared for travel."
        assert json.loads(envelope["APNS"])["group_severity"] == "OK"
        assert json.loads(envelope["GCM"])["data"]["group_severity"] == "OK"

    def test_empty_traveler_list_reports_zero_cleared(self, endpoint_arn):
        group_result = _make_group_result(
            traveler_summaries=[],
            group_severity=None,
        )

        response = send_group_notification(endpoint_arn, group_result)

        envelope = _get_published_messages(endpoint_arn)[response["MessageId"]]
        assert envelope["default"] == "All 0 travelers are cleared for travel."

    def test_info_severity_alerts_excluded_from_action_items(self, endpoint_arn):
        summary = _make_traveler_summary(
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.INFO,
                reasons=["Passport expires within 6 months"],
            ),
            visa_result=_make_visa_eval(
                is_alert_required=True,
                severity=AlertSeverity.INFO,
                reasons=["Visa validity advisory"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            group_severity=AlertSeverity.INFO,
        )

        response = send_group_notification(endpoint_arn, group_result)

        envelope = _get_published_messages(endpoint_arn)[response["MessageId"]]
        assert envelope["default"] == "All 1 travelers are cleared for travel."
        assert json.loads(envelope["APNS"])["group_severity"] == "INFO"

    def test_none_severity_alerts_excluded_from_action_items(self, endpoint_arn):
        summary = _make_traveler_summary(
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=None,
                reasons=["Unclassified passport notice"],
            ),
            visa_result=_make_visa_eval(
                is_alert_required=True,
                severity=None,
                reasons=["Unclassified visa notice"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            group_severity=None,
        )

        response = send_group_notification(endpoint_arn, group_result)

        envelope = _get_published_messages(endpoint_arn)[response["MessageId"]]
        assert envelope["default"] == "All 1 travelers are cleared for travel."


class TestGroupNotificationActionRequired:
    """WARNING and CRITICAL passport and visa issues are summarized per traveler."""

    def test_passport_critical_issue_included_in_summary(self, endpoint_arn):
        summary = _make_traveler_summary(
            first_name="Jane",
            last_name="Doe",
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.CRITICAL,
                reasons=["Passport has expired"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            group_severity=AlertSeverity.CRITICAL,
        )

        response = send_group_notification(endpoint_arn, group_result)

        envelope = _get_published_messages(endpoint_arn)[response["MessageId"]]
        assert envelope["default"] == (
            "1 of 1 travelers need action: Jane Doe - Passport has expired"
        )

    def test_passport_warning_with_multiple_reasons_joined_by_semicolon(self, endpoint_arn):
        summary = _make_traveler_summary(
            first_name="Jane",
            last_name="Doe",
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.WARNING,
                reasons=["Passport nearing expiry", "Renew before return flight"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            group_severity=AlertSeverity.WARNING,
        )

        response = send_group_notification(endpoint_arn, group_result)

        envelope = _get_published_messages(endpoint_arn)[response["MessageId"]]
        assert envelope["default"] == (
            "1 of 1 travelers need action: "
            "Jane Doe - Passport nearing expiry; Renew before return flight"
        )

    def test_visa_critical_issue_included_in_summary(self, endpoint_arn):
        summary = _make_traveler_summary(
            first_name="Tim",
            last_name="Lee",
            visa_result=_make_visa_eval(
                is_alert_required=True,
                severity=AlertSeverity.CRITICAL,
                reasons=["No visa on file for CN"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            group_severity=AlertSeverity.CRITICAL,
        )

        response = send_group_notification(endpoint_arn, group_result)

        envelope = _get_published_messages(endpoint_arn)[response["MessageId"]]
        assert envelope["default"] == (
            "1 of 1 travelers need action: Tim Lee - No visa on file for CN"
        )

    def test_visa_warning_with_multiple_reasons_joined_by_semicolon(self, endpoint_arn):
        summary = _make_traveler_summary(
            first_name="Tim",
            last_name="Lee",
            visa_result=_make_visa_eval(
                is_alert_required=True,
                severity=AlertSeverity.WARNING,
                reasons=["Transit visa may be required", "Verify layover rules"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            group_severity=AlertSeverity.WARNING,
        )

        response = send_group_notification(endpoint_arn, group_result)

        envelope = _get_published_messages(endpoint_arn)[response["MessageId"]]
        assert envelope["default"] == (
            "1 of 1 travelers need action: "
            "Tim Lee - Transit visa may be required; Verify layover rules"
        )

    def test_both_passport_and_visa_issues_combined_with_comma(self, endpoint_arn):
        summary = _make_traveler_summary(
            first_name="Jane",
            last_name="Doe",
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.CRITICAL,
                reasons=["Passport has expired"],
            ),
            visa_result=_make_visa_eval(
                is_alert_required=True,
                severity=AlertSeverity.CRITICAL,
                reasons=["No visa on file for CN"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            group_severity=AlertSeverity.CRITICAL,
        )

        response = send_group_notification(endpoint_arn, group_result)

        envelope = _get_published_messages(endpoint_arn)[response["MessageId"]]
        assert envelope["default"] == (
            "1 of 1 travelers need action: "
            "Jane Doe - Passport has expired, No visa on file for CN"
        )

    def test_mixed_group_counts_only_travelers_needing_action(self, endpoint_arn):
        summaries = [
            _make_traveler_summary(
                skymiles_number="1",
                first_name="Alice",
                last_name="Clean",
            ),
            _make_traveler_summary(
                skymiles_number="2",
                first_name="Bob",
                last_name="Info",
                passport_result=_make_passport_eval(
                    is_alert_required=True,
                    severity=AlertSeverity.INFO,
                    reasons=["Expires within 6 months"],
                ),
            ),
            _make_traveler_summary(
                skymiles_number="3",
                first_name="Carol",
                last_name="Passport",
                passport_result=_make_passport_eval(
                    is_alert_required=True,
                    severity=AlertSeverity.CRITICAL,
                    reasons=["Passport has expired"],
                ),
            ),
            _make_traveler_summary(
                skymiles_number="4",
                first_name="Dave",
                last_name="Visa",
                visa_result=_make_visa_eval(
                    is_alert_required=True,
                    severity=AlertSeverity.WARNING,
                    reasons=["Transit visa required for CN"],
                ),
            ),
        ]
        group_result = _make_group_result(
            traveler_summaries=summaries,
            group_severity=AlertSeverity.CRITICAL,
        )

        response = send_group_notification(endpoint_arn, group_result)

        envelope = _get_published_messages(endpoint_arn)[response["MessageId"]]
        assert envelope["default"] == (
            "2 of 4 travelers need action: "
            "Carol Passport - Passport has expired; "
            "Dave Visa - Transit visa required for CN"
        )


class TestGroupNotificationPlatformPayloads:
    """Group notifications populate APNS and GCM envelopes with title, body, and metadata."""

    def test_group_notification_sets_title_apns_and_gcm_fields(self, endpoint_arn):
        summary = _make_traveler_summary(
            first_name="Jane",
            last_name="Doe",
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.WARNING,
                reasons=["Passport expires soon"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            confirmation_number="DL-GRP-99",
            group_severity=AlertSeverity.WARNING,
        )

        response = send_group_notification(endpoint_arn, group_result)

        assert "MessageId" in response
        envelope = _get_published_messages(endpoint_arn)[response["MessageId"]]
        expected_title = "Delta Concierge \u2014 Group Travel Alert"
        expected_body = "1 of 1 travelers need action: Jane Doe - Passport expires soon"

        assert envelope["default"] == expected_body

        apns = json.loads(envelope["APNS"])
        assert apns == {
            "aps": {
                "alert": {"title": expected_title, "body": expected_body},
                "sound": "default",
            },
            "confirmation_number": "DL-GRP-99",
            "group_severity": "WARNING",
        }

        gcm = json.loads(envelope["GCM"])
        assert gcm == {
            "notification": {"title": expected_title, "body": expected_body},
            "data": {
                "confirmation_number": "DL-GRP-99",
                "group_severity": "WARNING",
            },
        }
