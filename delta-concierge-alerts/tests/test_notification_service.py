"""Unit tests for the SNS push notification service."""

import json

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
from tests.conftest import make_profile


@pytest.fixture(autouse=True)
def _mock_sns():
    """Activate moto SNS mock, record publish calls, and restore module client."""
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

        published_calls: list[dict] = []
        real_publish = sns.publish

        def _recording_publish(**kwargs):
            published_calls.append(kwargs)
            return real_publish(**kwargs)

        sns.publish = _recording_publish

        orig_sns_client = notif_mod.sns_client
        notif_mod.sns_client = sns

        try:
            yield endpoint_arn, published_calls
        finally:
            notif_mod.sns_client = orig_sns_client


@pytest.fixture
def endpoint_arn(_mock_sns) -> str:
    """Expose the moto SNS endpoint ARN."""
    return _mock_sns[0]


@pytest.fixture
def published_calls(_mock_sns) -> list[dict]:
    """Expose the list of recorded SNS publish call kwargs."""
    return _mock_sns[1]


def _make_alert_record(**overrides) -> AlertRecord:
    """Build an AlertRecord with sensible defaults."""
    defaults = dict(
        alert_id="alert-001",
        skymiles_number="9999999",
        alert_type=AlertType.PASSPORT,
        severity=AlertSeverity.CRITICAL,
        reasons=["Passport expires before travel"],
        created_at="2030-01-01T00:00:00",
        itinerary_ref="DL-TEST",
    )
    defaults.update(overrides)
    return AlertRecord(**defaults)


def _make_notification_payload(endpoint_arn: str, **overrides) -> NotificationPayload:
    """Build a NotificationPayload with sensible defaults."""
    defaults = dict(
        endpoint_arn=endpoint_arn,
        alert_record=_make_alert_record(),
        title="Delta Concierge Alert",
        body="Passport expires before travel",
        push_data={"alert_id": "alert-001", "severity": "CRITICAL"},
    )
    defaults.update(overrides)
    return NotificationPayload(**defaults)


def _make_passport_eval(
    is_alert_required: bool = False,
    severity: AlertSeverity | None = None,
    reasons: list[str] | None = None,
) -> PassportEvaluation:
    """Build a PassportEvaluation with sensible defaults."""
    return PassportEvaluation(
        profile=make_profile(),
        segments_evaluated=[],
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
        profile=make_profile(),
        segments_evaluated=[],
        is_alert_required=is_alert_required,
        severity=severity,
        reasons=reasons or [],
        validation_errors=[],
    )


def _make_traveler_summary(
    skymiles_number: str = "1000001",
    first_name: str = "Jane",
    last_name: str = "Doe",
    passport_result: PassportEvaluation | None = None,
    visa_result: VisaEvaluation | None = None,
) -> TravelerAlertSummary:
    """Build a TravelerAlertSummary with sensible defaults."""
    return TravelerAlertSummary(
        skymiles_number=skymiles_number,
        first_name=first_name,
        last_name=last_name,
        passport_result=passport_result or _make_passport_eval(),
        visa_result=visa_result or _make_visa_eval(),
    )


def _make_group_result(
    traveler_summaries: list[TravelerAlertSummary] | None = None,
    confirmation_number: str = "DL-GROUP1",
    group_severity: AlertSeverity | None = None,
) -> GroupEvaluationResult:
    """Build a GroupEvaluationResult with sensible defaults."""
    return GroupEvaluationResult(
        confirmation_number=confirmation_number,
        traveler_summaries=traveler_summaries if traveler_summaries is not None else [],
        group_severity=group_severity,
    )


class TestIndividualPushNotification:
    """Individual push notifications publish platform-formatted JSON to SNS."""

    def test_publishes_apns_gcm_and_default_payload(
        self, endpoint_arn, published_calls
    ):
        payload = _make_notification_payload(endpoint_arn)

        response = send_push_notification(payload)

        assert "MessageId" in response
        assert len(published_calls) == 1
        call = published_calls[0]
        assert call["TargetArn"] == endpoint_arn
        assert call["MessageStructure"] == "json"

        envelope = json.loads(call["Message"])
        assert envelope["default"] == payload.body

        apns = json.loads(envelope["APNS"])
        assert apns["aps"]["alert"]["title"] == payload.title
        assert apns["aps"]["alert"]["body"] == payload.body
        assert apns["aps"]["sound"] == "default"
        assert apns["alert_id"] == "alert-001"
        assert apns["severity"] == "CRITICAL"

        gcm = json.loads(envelope["GCM"])
        assert gcm["notification"]["title"] == payload.title
        assert gcm["notification"]["body"] == payload.body
        assert gcm["data"] == {"alert_id": "alert-001", "severity": "CRITICAL"}

    def test_empty_push_data_omits_extra_apns_keys(
        self, endpoint_arn, published_calls
    ):
        payload = _make_notification_payload(endpoint_arn, push_data={})

        response = send_push_notification(payload)

        assert "MessageId" in response
        envelope = json.loads(published_calls[0]["Message"])
        apns = json.loads(envelope["APNS"])
        gcm = json.loads(envelope["GCM"])
        assert list(apns.keys()) == ["aps"]
        assert gcm["data"] == {}


class TestGroupNotificationAllCleared:
    """Groups with no actionable issues receive an all-cleared summary."""

    def test_all_travelers_cleared_message(self, endpoint_arn, published_calls):
        group_result = _make_group_result(
            traveler_summaries=[
                _make_traveler_summary(first_name="Jane", last_name="Doe"),
                _make_traveler_summary(
                    skymiles_number="1000002", first_name="Tim", last_name="Smith"
                ),
            ],
            group_severity=None,
        )

        response = send_group_notification(endpoint_arn, group_result)

        assert "MessageId" in response
        assert len(published_calls) == 1
        call = published_calls[0]
        assert call["TargetArn"] == endpoint_arn
        assert call["MessageStructure"] == "json"

        envelope = json.loads(call["Message"])
        expected_body = "All 2 travelers are cleared for travel."
        expected_title = "Delta Concierge \u2014 Group Travel Alert"
        assert envelope["default"] == expected_body

        apns = json.loads(envelope["APNS"])
        assert apns["aps"]["alert"]["title"] == expected_title
        assert apns["aps"]["alert"]["body"] == expected_body
        assert apns["aps"]["sound"] == "default"
        assert apns["confirmation_number"] == "DL-GROUP1"
        assert apns["group_severity"] == "OK"

        gcm = json.loads(envelope["GCM"])
        assert gcm["notification"]["title"] == expected_title
        assert gcm["notification"]["body"] == expected_body
        assert gcm["data"] == {
            "confirmation_number": "DL-GROUP1",
            "group_severity": "OK",
        }

    def test_empty_traveler_summaries_list(self, endpoint_arn, published_calls):
        group_result = _make_group_result(traveler_summaries=[], group_severity=None)

        response = send_group_notification(endpoint_arn, group_result)

        assert "MessageId" in response
        envelope = json.loads(published_calls[0]["Message"])
        assert envelope["default"] == "All 0 travelers are cleared for travel."
        apns = json.loads(envelope["APNS"])
        assert apns["group_severity"] == "OK"


class TestGroupNotificationActionItems:
    """Groups with actionable passport or visa alerts list affected travelers and reasons."""

    def test_single_traveler_with_passport_critical_issue(
        self, endpoint_arn, published_calls
    ):
        travelers = [
            _make_traveler_summary(
                first_name="Jane",
                last_name="Doe",
                passport_result=_make_passport_eval(
                    is_alert_required=True,
                    severity=AlertSeverity.CRITICAL,
                    reasons=["Passport has expired"],
                ),
            ),
            _make_traveler_summary(
                skymiles_number="1000002", first_name="Tim", last_name="Smith"
            ),
        ]
        group_result = _make_group_result(
            traveler_summaries=travelers,
            group_severity=AlertSeverity.CRITICAL,
        )

        response = send_group_notification(endpoint_arn, group_result)

        assert "MessageId" in response
        envelope = json.loads(published_calls[0]["Message"])
        assert (
            envelope["default"]
            == "1 of 2 travelers need action: Jane Doe - Passport has expired"
        )
        apns = json.loads(envelope["APNS"])
        gcm = json.loads(envelope["GCM"])
        assert apns["group_severity"] == "CRITICAL"
        assert gcm["data"]["group_severity"] == "CRITICAL"

    def test_single_traveler_with_visa_warning_issue(
        self, endpoint_arn, published_calls
    ):
        travelers = [
            _make_traveler_summary(first_name="Jane", last_name="Doe"),
            _make_traveler_summary(
                skymiles_number="1000002",
                first_name="Tim",
                last_name="Smith",
                visa_result=_make_visa_eval(
                    is_alert_required=True,
                    severity=AlertSeverity.WARNING,
                    reasons=["Visa processing time tight for CN"],
                ),
            ),
        ]
        group_result = _make_group_result(
            traveler_summaries=travelers,
            group_severity=AlertSeverity.WARNING,
        )

        send_group_notification(endpoint_arn, group_result)

        envelope = json.loads(published_calls[0]["Message"])
        assert (
            envelope["default"]
            == "1 of 2 travelers need action: Tim Smith - Visa processing time tight for CN"
        )
        apns = json.loads(envelope["APNS"])
        assert apns["group_severity"] == "WARNING"

    def test_traveler_with_both_passport_and_visa_issues(
        self, endpoint_arn, published_calls
    ):
        traveler = _make_traveler_summary(
            first_name="Jane",
            last_name="Doe",
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.WARNING,
                reasons=["Passport expiring soon"],
            ),
            visa_result=_make_visa_eval(
                is_alert_required=True,
                severity=AlertSeverity.CRITICAL,
                reasons=["No visa on file for CN"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[traveler],
            group_severity=AlertSeverity.CRITICAL,
        )

        send_group_notification(endpoint_arn, group_result)

        envelope = json.loads(published_calls[0]["Message"])
        assert (
            envelope["default"]
            == "1 of 1 travelers need action: Jane Doe - Passport expiring soon, No visa on file for CN"
        )

    def test_multiple_reasons_per_evaluation_joined_with_semicolon(
        self, endpoint_arn, published_calls
    ):
        traveler = _make_traveler_summary(
            first_name="Jane",
            last_name="Doe",
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.CRITICAL,
                reasons=["Missing passport number", "Missing passport expiry"],
            ),
            visa_result=_make_visa_eval(
                is_alert_required=True,
                severity=AlertSeverity.CRITICAL,
                reasons=["No visa for CN", "Transit visa required for JP"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[traveler],
            group_severity=AlertSeverity.CRITICAL,
        )

        send_group_notification(endpoint_arn, group_result)

        envelope = json.loads(published_calls[0]["Message"])
        assert (
            envelope["default"]
            == "1 of 1 travelers need action: Jane Doe - "
            "Missing passport number; Missing passport expiry, "
            "No visa for CN; Transit visa required for JP"
        )

    def test_multiple_travelers_needing_action(self, endpoint_arn, published_calls):
        travelers = [
            _make_traveler_summary(
                skymiles_number="1000001",
                first_name="Jane",
                last_name="Doe",
                passport_result=_make_passport_eval(
                    is_alert_required=True,
                    severity=AlertSeverity.CRITICAL,
                    reasons=["Passport expiring"],
                ),
            ),
            _make_traveler_summary(
                skymiles_number="1000002",
                first_name="Tim",
                last_name="Smith",
                visa_result=_make_visa_eval(
                    is_alert_required=True,
                    severity=AlertSeverity.CRITICAL,
                    reasons=["Visa required for CN"],
                ),
            ),
            _make_traveler_summary(
                skymiles_number="1000003",
                first_name="Alex",
                last_name="Lee",
            ),
        ]
        group_result = _make_group_result(
            traveler_summaries=travelers,
            group_severity=AlertSeverity.CRITICAL,
        )

        send_group_notification(endpoint_arn, group_result)

        envelope = json.loads(published_calls[0]["Message"])
        assert (
            envelope["default"]
            == "2 of 3 travelers need action: "
            "Jane Doe - Passport expiring; Tim Smith - Visa required for CN"
        )


class TestGroupNotificationSeverityFiltering:
    """Only WARNING and CRITICAL alerts are included in group action items."""

    def test_info_severity_excluded_from_action_items(
        self, endpoint_arn, published_calls
    ):
        traveler = _make_traveler_summary(
            first_name="Jane",
            last_name="Doe",
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.INFO,
                reasons=["Passport valid for 8 months"],
            ),
            visa_result=_make_visa_eval(
                is_alert_required=True,
                severity=AlertSeverity.INFO,
                reasons=["Entry form recommended"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[traveler],
            group_severity=AlertSeverity.INFO,
        )

        send_group_notification(endpoint_arn, group_result)

        envelope = json.loads(published_calls[0]["Message"])
        assert envelope["default"] == "All 1 travelers are cleared for travel."
        apns = json.loads(envelope["APNS"])
        assert apns["group_severity"] == "INFO"

    def test_none_severity_excluded_from_action_items(
        self, endpoint_arn, published_calls
    ):
        traveler = _make_traveler_summary(
            first_name="Jane",
            last_name="Doe",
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
            traveler_summaries=[traveler],
            group_severity=None,
        )

        send_group_notification(endpoint_arn, group_result)

        envelope = json.loads(published_calls[0]["Message"])
        assert envelope["default"] == "All 1 travelers are cleared for travel."

    def test_warning_passport_severity_included(self, endpoint_arn, published_calls):
        traveler = _make_traveler_summary(
            first_name="Jane",
            last_name="Doe",
            passport_result=_make_passport_eval(
                is_alert_required=True,
                severity=AlertSeverity.WARNING,
                reasons=["Passport expires within 6 months"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[traveler],
            group_severity=AlertSeverity.WARNING,
        )

        send_group_notification(endpoint_arn, group_result)

        envelope = json.loads(published_calls[0]["Message"])
        assert (
            envelope["default"]
            == "1 of 1 travelers need action: Jane Doe - Passport expires within 6 months"
        )

    def test_critical_visa_severity_included(self, endpoint_arn, published_calls):
        traveler = _make_traveler_summary(
            first_name="Tim",
            last_name="Smith",
            visa_result=_make_visa_eval(
                is_alert_required=True,
                severity=AlertSeverity.CRITICAL,
                reasons=["Visa for CN has expired"],
            ),
        )
        group_result = _make_group_result(
            traveler_summaries=[traveler],
            group_severity=AlertSeverity.CRITICAL,
        )

        send_group_notification(endpoint_arn, group_result)

        envelope = json.loads(published_calls[0]["Message"])
        assert (
            envelope["default"]
            == "1 of 1 travelers need action: Tim Smith - Visa for CN has expired"
        )
