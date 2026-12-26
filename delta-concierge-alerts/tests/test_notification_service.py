"""Unit tests for the SNS push notification service.

Covers individual push notifications (send_push_notification) and group
summary notifications (send_group_notification), including APNS/GCM payload
formatting, severity filtering, multi-traveler aggregation, and clean-group
handling.
"""

import json
from datetime import date

import boto3
import moto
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
from tests.conftest import make_profile, make_segment


# ------------------------------------------------------------------
# Fixtures
# ------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_aws():
    """Activate moto SNS mock, wrap publish to record calls, and restore after."""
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

        published: list[dict] = []
        real_publish = sns.publish

        def _recording_publish(**kwargs):
            published.append(kwargs)
            return real_publish(**kwargs)

        sns.publish = _recording_publish

        orig_sns_client = notif_mod.sns_client
        notif_mod.sns_client = sns

        try:
            yield endpoint_arn, published
        finally:
            notif_mod.sns_client = orig_sns_client


@pytest.fixture
def endpoint_arn(_mock_aws) -> str:
    """Expose the moto SNS endpoint ARN."""
    return _mock_aws[0]


@pytest.fixture
def published_messages(_mock_aws) -> list[dict]:
    """Expose captured kwargs passed to sns_client.publish."""
    return _mock_aws[1]


# ------------------------------------------------------------------
# Test data builders
# ------------------------------------------------------------------


def _make_alert_record(**overrides) -> AlertRecord:
    """Build an AlertRecord with sensible far-future defaults."""
    defaults = {
        "alert_id": "alert-001",
        "skymiles_number": "9999999",
        "alert_type": AlertType.PASSPORT,
        "severity": AlertSeverity.CRITICAL,
        "reasons": ["Passport expires before travel date"],
        "created_at": "2030-01-15T12:00:00",
        "itinerary_ref": "DL-2030",
    }
    defaults.update(overrides)
    return AlertRecord(**defaults)


def _make_payload(endpoint_arn: str, **overrides) -> NotificationPayload:
    """Build a NotificationPayload with sensible defaults."""
    defaults = {
        "endpoint_arn": endpoint_arn,
        "alert_record": _make_alert_record(),
        "title": "Delta Concierge — Passport Alert",
        "body": "Your passport expires before departure.",
        "push_data": {
            "alert_id": "alert-001",
            "alert_type": "PASSPORT",
            "severity": "CRITICAL",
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
        profile=make_profile(passport_expiry=date(2032, 6, 1)),
        segments_evaluated=[
            make_segment(
                destination="DE",
                departure=date(2030, 5, 1),
                arrival=date(2030, 5, 2),
            )
        ],
        is_alert_required=is_alert_required,
        severity=severity,
        reasons=reasons or [],
        validation_errors=[],
    )


def _make_visa_eval(
    is_alert_required: bool = False,
    severity: AlertSeverity | None = None,
    reasons: list[str] | None = None,
) -> VisaEvaluation:
    """Build a VisaEvaluation with sensible defaults."""
    return VisaEvaluation(
        profile=make_profile(passport_expiry=date(2032, 6, 1)),
        segments_evaluated=[
            make_segment(
                destination="CN",
                departure=date(2030, 5, 1),
                arrival=date(2030, 5, 2),
            )
        ],
        is_alert_required=is_alert_required,
        severity=severity,
        reasons=reasons or [],
        validation_errors=[],
    )


def _make_traveler_summary(
    first_name: str = "Jane",
    last_name: str = "Doe",
    skymiles_number: str = "1000001",
    passport_result: PassportEvaluation | None = None,
    visa_result: VisaEvaluation | None = None,
) -> TravelerAlertSummary:
    """Build a TravelerAlertSummary with clean evaluations by default."""
    return TravelerAlertSummary(
        skymiles_number=skymiles_number,
        first_name=first_name,
        last_name=last_name,
        passport_result=passport_result or _make_passport_eval(),
        visa_result=visa_result or _make_visa_eval(),
    )


def _make_group_result(
    traveler_summaries: list[TravelerAlertSummary],
    confirmation_number: str = "DL-GRP1",
    group_severity: AlertSeverity | None = None,
) -> GroupEvaluationResult:
    """Build a GroupEvaluationResult with sensible defaults."""
    return GroupEvaluationResult(
        confirmation_number=confirmation_number,
        traveler_summaries=traveler_summaries,
        group_severity=group_severity,
    )


# ------------------------------------------------------------------
# Individual push notifications
# ------------------------------------------------------------------


class TestSendPushNotification:
    """Individual push notifications publish valid APNS/GCM JSON to SNS."""

    def test_publishes_to_target_endpoint_and_returns_message_id(
        self, endpoint_arn, published_messages
    ):
        payload = _make_payload(endpoint_arn)

        response = send_push_notification(payload)

        assert "MessageId" in response
        assert response["ResponseMetadata"]["HTTPStatusCode"] == 200
        assert len(published_messages) == 1
        assert published_messages[0]["TargetArn"] == endpoint_arn
        assert published_messages[0]["MessageStructure"] == "json"

    def test_apns_payload_includes_alert_sound_and_push_data(
        self, endpoint_arn, published_messages
    ):
        payload = _make_payload(endpoint_arn)

        send_push_notification(payload)

        outer = json.loads(published_messages[0]["Message"])
        apns = json.loads(outer["APNS"])
        assert apns["aps"]["alert"]["title"] == payload.title
        assert apns["aps"]["alert"]["body"] == payload.body
        assert apns["aps"]["sound"] == "default"
        assert apns["alert_id"] == "alert-001"
        assert apns["alert_type"] == "PASSPORT"
        assert apns["severity"] == "CRITICAL"

    def test_gcm_payload_includes_notification_and_data(
        self, endpoint_arn, published_messages
    ):
        payload = _make_payload(endpoint_arn)

        send_push_notification(payload)

        outer = json.loads(published_messages[0]["Message"])
        gcm = json.loads(outer["GCM"])
        assert gcm["notification"]["title"] == payload.title
        assert gcm["notification"]["body"] == payload.body
        assert gcm["data"] == payload.push_data

    def test_default_message_matches_body(self, endpoint_arn, published_messages):
        payload = _make_payload(endpoint_arn, body="Visa missing for CN.")

        send_push_notification(payload)

        outer = json.loads(published_messages[0]["Message"])
        assert outer["default"] == "Visa missing for CN."

    def test_empty_push_data_produces_valid_apns_and_gcm_payloads(
        self, endpoint_arn, published_messages
    ):
        payload = _make_payload(endpoint_arn, push_data={})

        send_push_notification(payload)

        outer = json.loads(published_messages[0]["Message"])
        apns = json.loads(outer["APNS"])
        gcm = json.loads(outer["GCM"])
        assert set(apns.keys()) == {"aps"}
        assert gcm["data"] == {}


# ------------------------------------------------------------------
# Group notifications: all-clear & excluded severities
# ------------------------------------------------------------------


class TestGroupNotificationAllClear:
    """Groups without WARNING/CRITICAL issues receive an all-clear summary."""

    def test_all_travelers_cleared_formats_summary_and_ok_severity(
        self, endpoint_arn, published_messages
    ):
        group_result = _make_group_result(
            traveler_summaries=[
                _make_traveler_summary(first_name="Jane", last_name="Doe"),
                _make_traveler_summary(
                    first_name="Tim", last_name="Smith", skymiles_number="1000002"
                ),
            ],
            group_severity=None,
        )

        response = send_group_notification(endpoint_arn, group_result)

        assert "MessageId" in response
        outer = json.loads(published_messages[0]["Message"])
        apns = json.loads(outer["APNS"])
        gcm = json.loads(outer["GCM"])
        assert outer["default"] == "All 2 travelers are cleared for travel."
        assert apns["group_severity"] == "OK"
        assert gcm["data"]["group_severity"] == "OK"

    def test_empty_traveler_summaries_sends_zero_cleared_message(
        self, endpoint_arn, published_messages
    ):
        group_result = _make_group_result(traveler_summaries=[], group_severity=None)

        send_group_notification(endpoint_arn, group_result)

        outer = json.loads(published_messages[0]["Message"])
        assert outer["default"] == "All 0 travelers are cleared for travel."

    def test_info_severity_alerts_excluded_from_action_items(
        self, endpoint_arn, published_messages
    ):
        summary = _make_traveler_summary(
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.INFO,
                reasons=["Passport valid for 8 months"],
            ),
            visa_result=_make_visa_eval(
                is_alert_required=True,
                severity=AlertSeverity.INFO,
                reasons=["Visa exemption applies"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            group_severity=AlertSeverity.INFO,
        )

        send_group_notification(endpoint_arn, group_result)

        outer = json.loads(published_messages[0]["Message"])
        assert outer["default"] == "All 1 travelers are cleared for travel."

    def test_none_severity_alerts_excluded_from_action_items(
        self, endpoint_arn, published_messages
    ):
        summary = _make_traveler_summary(
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=None,
                reasons=["Unclassified passport note"],
            ),
            visa_result=_make_visa_eval(
                is_alert_required=True,
                severity=None,
                reasons=["Unclassified visa note"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            group_severity=None,
        )

        send_group_notification(endpoint_arn, group_result)

        outer = json.loads(published_messages[0]["Message"])
        assert outer["default"] == "All 1 travelers are cleared for travel."


# ------------------------------------------------------------------
# Group notifications: action-required formatting & aggregation
# ------------------------------------------------------------------


class TestGroupNotificationActionRequired:
    """WARNING and CRITICAL passport/visa issues are summarized per traveler."""

    def test_single_traveler_critical_passport_issue(
        self, endpoint_arn, published_messages
    ):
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

        send_group_notification(endpoint_arn, group_result)

        outer = json.loads(published_messages[0]["Message"])
        assert (
            outer["default"]
            == "1 of 1 travelers need action: Jane Doe - Passport has expired"
        )

    def test_single_traveler_warning_passport_issue(
        self, endpoint_arn, published_messages
    ):
        summary = _make_traveler_summary(
            first_name="Jane",
            last_name="Doe",
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.WARNING,
                reasons=["Passport expires within 6 months"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            group_severity=AlertSeverity.WARNING,
        )

        send_group_notification(endpoint_arn, group_result)

        outer = json.loads(published_messages[0]["Message"])
        assert (
            outer["default"]
            == "1 of 1 travelers need action: Jane Doe - Passport expires within 6 months"
        )

    def test_single_traveler_critical_visa_issue(
        self, endpoint_arn, published_messages
    ):
        summary = _make_traveler_summary(
            first_name="Tim",
            last_name="Smith",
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

        send_group_notification(endpoint_arn, group_result)

        outer = json.loads(published_messages[0]["Message"])
        assert (
            outer["default"]
            == "1 of 1 travelers need action: Tim Smith - No visa on file for CN"
        )

    def test_single_traveler_warning_visa_issue(
        self, endpoint_arn, published_messages
    ):
        summary = _make_traveler_summary(
            first_name="Tim",
            last_name="Smith",
            visa_result=_make_visa_eval(
                is_alert_required=True,
                severity=AlertSeverity.WARNING,
                reasons=["Transit visa recommended for layover"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            group_severity=AlertSeverity.WARNING,
        )

        send_group_notification(endpoint_arn, group_result)

        outer = json.loads(published_messages[0]["Message"])
        assert (
            outer["default"]
            == "1 of 1 travelers need action: Tim Smith - Transit visa recommended for layover"
        )

    def test_traveler_with_both_passport_and_visa_issues_joins_with_comma(
        self, endpoint_arn, published_messages
    ):
        summary = _make_traveler_summary(
            first_name="Jane",
            last_name="Doe",
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.CRITICAL,
                reasons=["Passport expiring"],
            ),
            visa_result=_make_visa_eval(
                is_alert_required=True,
                severity=AlertSeverity.CRITICAL,
                reasons=["Visa required for CN"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            group_severity=AlertSeverity.CRITICAL,
        )

        send_group_notification(endpoint_arn, group_result)

        outer = json.loads(published_messages[0]["Message"])
        assert (
            outer["default"]
            == "1 of 1 travelers need action: Jane Doe - Passport expiring, Visa required for CN"
        )

    def test_multiple_reasons_within_single_evaluation_joined_with_semicolon(
        self, endpoint_arn, published_messages
    ):
        summary = _make_traveler_summary(
            first_name="Jane",
            last_name="Doe",
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.CRITICAL,
                reasons=["Missing passport number", "Missing passport expiry"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            group_severity=AlertSeverity.CRITICAL,
        )

        send_group_notification(endpoint_arn, group_result)

        outer = json.loads(published_messages[0]["Message"])
        assert (
            outer["default"]
            == "1 of 1 travelers need action: Jane Doe - Missing passport number; Missing passport expiry"
        )

    def test_mixed_group_counts_only_travelers_needing_action(
        self, endpoint_arn, published_messages
    ):
        travelers = [
            _make_traveler_summary(
                first_name="Jane",
                last_name="Doe",
                skymiles_number="1000001",
                passport_result=_make_passport_eval(
                    is_alert_required=True,
                    severity=AlertSeverity.WARNING,
                    reasons=["Passport expiring"],
                ),
            ),
            _make_traveler_summary(
                first_name="Alex",
                last_name="Lee",
                skymiles_number="1000002",
            ),
            _make_traveler_summary(
                first_name="Tim",
                last_name="Smith",
                skymiles_number="1000003",
                visa_result=_make_visa_eval(
                    is_alert_required=True,
                    severity=AlertSeverity.CRITICAL,
                    reasons=["Visa required for CN"],
                ),
            ),
            _make_traveler_summary(
                first_name="Sara",
                last_name="Park",
                skymiles_number="1000004",
            ),
        ]
        group_result = _make_group_result(
            traveler_summaries=travelers,
            group_severity=AlertSeverity.CRITICAL,
        )

        send_group_notification(endpoint_arn, group_result)

        outer = json.loads(published_messages[0]["Message"])
        assert (
            outer["default"]
            == "2 of 4 travelers need action: Jane Doe - Passport expiring; Tim Smith - Visa required for CN"
        )


# ------------------------------------------------------------------
# Group notifications: SNS / APNS / GCM envelope structure
# ------------------------------------------------------------------


class TestGroupNotificationMessageStructure:
    """Group notification publishes well-formed APNS and GCM envelopes."""

    def test_apns_and_gcm_carry_title_confirmation_and_severity(
        self, endpoint_arn, published_messages
    ):
        summary = _make_traveler_summary(
            first_name="Jane",
            last_name="Doe",
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.CRITICAL,
                reasons=["Passport expired"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            confirmation_number="DL-9988",
            group_severity=AlertSeverity.CRITICAL,
        )

        response = send_group_notification(endpoint_arn, group_result)

        assert "MessageId" in response
        assert response["ResponseMetadata"]["HTTPStatusCode"] == 200
        assert published_messages[0]["TargetArn"] == endpoint_arn
        assert published_messages[0]["MessageStructure"] == "json"

        outer = json.loads(published_messages[0]["Message"])
        expected_title = "Delta Concierge \u2014 Group Travel Alert"
        expected_body = "1 of 1 travelers need action: Jane Doe - Passport expired"

        apns = json.loads(outer["APNS"])
        assert apns["aps"]["alert"]["title"] == expected_title
        assert apns["aps"]["alert"]["body"] == expected_body
        assert apns["aps"]["sound"] == "default"
        assert apns["confirmation_number"] == "DL-9988"
        assert apns["group_severity"] == "CRITICAL"

        gcm = json.loads(outer["GCM"])
        assert gcm["notification"]["title"] == expected_title
        assert gcm["notification"]["body"] == expected_body
        assert gcm["data"] == {
            "confirmation_number": "DL-9988",
            "group_severity": "CRITICAL",
        }

    def test_warning_group_severity_serialized_in_apns_and_gcm(
        self, endpoint_arn, published_messages
    ):
        summary = _make_traveler_summary(
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.WARNING,
                reasons=["Passport nearing expiry"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[summary],
            confirmation_number="DL-WARN",
            group_severity=AlertSeverity.WARNING,
        )

        send_group_notification(endpoint_arn, group_result)

        outer = json.loads(published_messages[0]["Message"])
        apns = json.loads(outer["APNS"])
        gcm = json.loads(outer["GCM"])
        assert apns["group_severity"] == "WARNING"
        assert gcm["data"]["group_severity"] == "WARNING"
