"""Push delivery error handling: status extraction, cleanup, retry policy, timeout.

``requests.Response.__bool__`` is ``Response.ok``, so a real 4xx/5xx response is
falsy. The old code read the status with ``e.response.status_code if e.response
else None``, which turned every HTTP error into ``status_code=None``: dead
subscriptions (404/410) were never removed and every error was retried.
These tests use real ``requests.Response`` objects (not truthy MagicMocks) so the
bug cannot hide. All values are synthetic.
"""
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from pywebpush import WebPushException

from app.models.push_subscription import PushSubscription
from app.services import push_notification_service as pns
from app.utils.vapid import ensure_vapid_keys

FAKE_HOST = "push.example.invalid"
FAKE_ENDPOINT = f"https://{FAKE_HOST}/wp/FAKE-ENDPOINT-abc123XYZ"
FAKE_TOKEN = "FAKE-TOKEN-zz9xq-0123456789abcdef0123456789"
LOGGER = pns.logger.name


def make_response(status, body="", reason="", headers=None):
    resp = requests.Response()
    resp.status_code = status
    resp.reason = reason
    resp.encoding = "utf-8"
    resp._content = body.encode("utf-8")
    if headers:
        resp.headers.update(headers)
    return resp


def push_error(status, body="", reason="", headers=None):
    return WebPushException(
        f"Push failed: {status} {reason}", response=make_response(status, body, reason, headers)
    )


def record_blob(record) -> str:
    skip = {"args", "asctime", "created", "exc_info", "exc_text", "filename", "funcName",
            "levelname", "levelno", "lineno", "message", "module", "msecs", "msg", "name",
            "pathname", "process", "processName", "relativeCreated", "stack_info",
            "thread", "threadName", "taskName"}
    extras = sorted((k, v) for k, v in vars(record).items() if k not in skip)
    return "\n".join([record.getMessage(), repr(extras)])


@pytest.fixture
def subscription(db_session):
    ensure_vapid_keys(db_session)
    sub = PushSubscription(endpoint=FAKE_ENDPOINT, p256dh_key="p256dh-synthetic-key",
                           auth_key="auth-synthetic-key")
    db_session.add(sub)
    db_session.commit()
    return sub


@pytest.fixture
def service(db_session):
    return pns.PushNotificationService(db_session)


async def send(service, subscription):
    return await service.send_notification(subscription_id=subscription.id, title="t", body="b")


def exists(db_session, sub_id):
    return db_session.query(PushSubscription).filter(PushSubscription.id == sub_id).first() is not None


class TestFalsyResponseStatus:
    def test_real_error_responses_are_falsy(self):
        """Documents the premise: the old truthiness check dropped every 4xx/5xx."""
        for status in (400, 403, 404, 410, 429, 500, 503):
            assert not make_response(status)
        assert make_response(201)

    @pytest.mark.parametrize("status", [400, 401, 403, 404, 410, 413, 429, 500, 503])
    def test_http_status_reads_falsy_response(self, status):
        assert pns._http_status(make_response(status)) == status

    def test_http_status_none_cases(self):
        assert pns._http_status(None) is None
        assert pns._http_status(MagicMock(status_code="bad")) is None
        assert pns._http_status(object()) is None

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_status_code_reported_for_falsy_response(
            self, mock_webpush, _sleep, service, subscription, caplog):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        mock_webpush.side_effect = push_error(403, '{"error":"forbidden"}', "Forbidden")
        result = await send(service, subscription)
        assert result.success is False
        assert result.status_code == 403  # was None before the fix
        final = [r for r in caplog.records if r.levelno == logging.ERROR and r.name == LOGGER]
        assert final and final[-1].status_code == 403

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_no_response_still_has_none_status(
            self, mock_webpush, _sleep, service, subscription):
        mock_webpush.side_effect = WebPushException("Invalid p256dh key specified")
        result = await send(service, subscription)
        assert result.success is False and result.status_code is None


class TestExpiredSubscriptionCleanup:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [404, 410])
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_dead_subscription_deleted_without_retry(
            self, mock_webpush, mock_sleep, status, service, subscription, db_session):
        sub_id = subscription.id
        mock_webpush.side_effect = push_error(status, "NotRegistered", "Gone")
        result = await send(service, subscription)
        assert result.success is False
        assert result.status_code == status
        assert result.subscription_id == sub_id
        assert result.retries == 0
        assert mock_webpush.call_count == 1
        mock_sleep.assert_not_called()
        assert not exists(db_session, sub_id)

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_broadcast_removes_only_dead_subscription(
            self, mock_webpush, _sleep, service, subscription, db_session):
        other = PushSubscription(endpoint=f"https://{FAKE_HOST}/wp/OTHER-xyz",
                                 p256dh_key="p256dh-other-key", auth_key="auth-other-key")
        db_session.add(other)
        db_session.commit()
        dead_id, ok_id = subscription.id, other.id

        def side_effect(**kwargs):
            if kwargs["subscription_info"]["endpoint"] == FAKE_ENDPOINT:
                raise push_error(410, "", "Gone")
            return MagicMock()

        mock_webpush.side_effect = side_effect
        results = await service.broadcast_notification(title="t", body="b")
        assert {r.subscription_id: r.success for r in results} == {dead_id: False, ok_id: True}
        assert not exists(db_session, dead_id)
        assert exists(db_session, ok_id)


class TestRetryPolicy:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 401, 403, 413])
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_other_4xx_not_retried_and_subscription_kept(
            self, mock_webpush, mock_sleep, status, service, subscription, db_session, caplog):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        sub_id = subscription.id
        mock_webpush.side_effect = push_error(status, "denied", "Denied")
        result = await send(service, subscription)
        assert result.success is False and result.status_code == status
        assert result.retries == 0
        assert mock_webpush.call_count == 1
        mock_sleep.assert_not_called()
        assert exists(db_session, sub_id)  # only 404/410 delete
        errors = [r for r in caplog.records if r.levelno == logging.ERROR and r.name == LOGGER]
        assert errors and "not retrying" in errors[-1].getMessage()

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_5xx_retried_then_succeeds(
            self, mock_webpush, mock_sleep, service, subscription):
        mock_webpush.side_effect = [push_error(503, "", "Unavailable"),
                                    push_error(500, "", "Error"), MagicMock()]
        result = await send(service, subscription)
        assert result.success is True and result.retries == 2
        assert mock_webpush.call_count == 3
        assert [c.args[0] for c in mock_sleep.call_args_list] == [2, 4]

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_5xx_exhausts_retries_and_keeps_subscription(
            self, mock_webpush, mock_sleep, service, subscription, db_session):
        sub_id = subscription.id
        mock_webpush.side_effect = push_error(503, "", "Unavailable")
        result = await send(service, subscription)
        assert result.success is False and result.status_code == 503
        assert mock_webpush.call_count == pns.MAX_RETRIES + 1
        assert result.retries == pns.MAX_RETRIES
        assert exists(db_session, sub_id)

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_network_error_retried(
            self, mock_webpush, mock_sleep, service, subscription):
        mock_webpush.side_effect = [requests.exceptions.ConnectionError("boom"),
                                    requests.exceptions.Timeout("slow"), MagicMock()]
        result = await send(service, subscription)
        assert result.success is True and result.retries == 2
        assert mock_webpush.call_count == 3

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_429_retried_honoring_capped_retry_after(
            self, mock_webpush, mock_sleep, service, subscription):
        mock_webpush.side_effect = [
            push_error(429, "", "Too Many Requests", {"Retry-After": "7"}),
            push_error(429, "", "Too Many Requests", {"Retry-After": "9999"}),
            push_error(429, "", "Too Many Requests"),
            MagicMock(),
        ]
        result = await send(service, subscription)
        assert result.success is True and result.retries == 3
        assert [c.args[0] for c in mock_sleep.call_args_list] == [
            7, pns.MAX_RETRY_AFTER_SECONDS, 8]

    @pytest.mark.parametrize("raw,expected", [
        ("5", 5.0), ("0", 0.0), ("-3", None), ("Wed, 21 Oct 2026 07:28:00 GMT", None), (None, None)])
    def test_retry_after_parsing(self, raw, expected):
        headers = {} if raw is None else {"Retry-After": raw}
        assert pns._retry_after_seconds(make_response(429, headers=headers)) == expected


class TestRequestTimeout:
    @pytest.mark.asyncio
    @patch.object(pns, "webpush")
    async def test_timeout_passed_to_webpush(self, mock_webpush, service, subscription):
        mock_webpush.return_value = MagicMock()
        await send(service, subscription)
        mock_webpush.assert_called_once()
        assert mock_webpush.call_args.kwargs["timeout"] == pns.PUSH_REQUEST_TIMEOUT_SECONDS
        assert 0 < pns.PUSH_REQUEST_TIMEOUT_SECONDS <= 30

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_timeout_passed_on_every_retry(
            self, mock_webpush, _sleep, service, subscription):
        mock_webpush.side_effect = push_error(500, "", "Error")
        await send(service, subscription)
        assert mock_webpush.call_count == pns.MAX_RETRIES + 1
        for call in mock_webpush.call_args_list:
            assert call.kwargs["timeout"] == pns.PUSH_REQUEST_TIMEOUT_SECONDS


class TestErrorLogging:
    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_logs_status_host_and_sanitized_truncated_detail(
            self, mock_webpush, _sleep, service, subscription, caplog):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        body = (f"bad request for {FAKE_ENDPOINT} token={FAKE_TOKEN} "
                f"see https://{FAKE_HOST}/docs?x=1 " + "A" * 40 + " " + "detail " * 200)
        mock_webpush.side_effect = push_error(403, body, "Forbidden")
        await send(service, subscription)
        records = [r for r in caplog.records if r.name == LOGGER and r.levelno >= logging.WARNING]
        assert records
        final = records[-1]
        assert final.status_code == 403
        assert final.endpoint_host == FAKE_HOST
        detail = final.error_detail
        assert detail.startswith("Forbidden")
        assert len(detail) <= pns.MAX_LOGGED_ERROR_DETAIL_CHARS + 3
        for r in records:
            blob = record_blob(r)
            assert FAKE_ENDPOINT not in blob
            assert "FAKE-ENDPOINT" not in blob
            assert FAKE_TOKEN not in blob and "FAKE-TOKEN" not in blob
            assert "https://" not in blob and "/wp/" not in blob
            assert "A" * 32 not in blob
            assert r.exc_info is None

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_subscription_keys_redacted_from_detail(
            self, mock_webpush, _sleep, service, subscription, caplog):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        mock_webpush.side_effect = push_error(
            400, "bad keys p256dh-synthetic-key and auth-synthetic-key", "Bad Request")
        await send(service, subscription)
        for r in caplog.records:
            if r.name == LOGGER:
                blob = record_blob(r)
                assert "p256dh-synthetic-key" not in blob and "auth-synthetic-key" not in blob

    def test_sanitizer_handles_missing_and_non_string_parts(self):
        assert pns._sanitize_push_error_detail(None) is None
        assert pns._sanitize_push_error_detail(MagicMock()) is None  # non-str reason/text
        assert pns._sanitize_push_error_detail(make_response(500)) is None
        assert pns._sanitize_push_error_detail(make_response(500, "x\n\ty\x00z", "Err")) == "Err x yz"

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_exception_text_not_logged_without_response(
            self, mock_webpush, _sleep, service, subscription, caplog):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        mock_webpush.side_effect = RuntimeError(f"failed {FAKE_ENDPOINT} {FAKE_TOKEN}")
        result = await send(service, subscription)
        assert result.success is False
        for r in caplog.records:
            if r.name == LOGGER:
                blob = record_blob(r)
                assert "FAKE-ENDPOINT" not in blob and "FAKE-TOKEN" not in blob


LEAKY_NETWORK_MESSAGE = (
    f"HTTPSConnectionPool(host='{FAKE_HOST}', port=443): Max retries exceeded with url: "
    f"/wp/FAKE-ENDPOINT-abc123XYZ?token={FAKE_TOKEN} "
    "(Caused by ConnectTimeoutError(<urllib3.connection.HTTPSConnection object>, "
    "'Connection to push.example.invalid timed out. (connect timeout=10)'))"
)


def assert_no_leak(text):
    assert text is not None
    for needle in (FAKE_ENDPOINT, "FAKE-ENDPOINT", FAKE_TOKEN, "FAKE-TOKEN",
                   "https://", "/wp/", "p256dh-synthetic", "auth-synthetic"):
        assert needle not in text, text


class TestClientSafeErrorSummary:
    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_network_exception_error_is_class_name_only(
            self, mock_webpush, _sleep, service, subscription):
        mock_webpush.side_effect = requests.exceptions.ConnectTimeout(LEAKY_NETWORK_MESSAGE)
        result = await send(service, subscription)
        assert result.success is False
        assert result.error == "ConnectTimeout"
        assert_no_leak(result.error)

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_http_error_is_status_plus_short_reason(
            self, mock_webpush, _sleep, service, subscription):
        body = f"denied for {FAKE_ENDPOINT} {FAKE_TOKEN}"
        mock_webpush.side_effect = push_error(403, body, "Forbidden")
        result = await send(service, subscription)
        assert result.error == "HTTP 403 Forbidden"
        assert_no_leak(result.error)

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_reason_is_redacted_and_bounded(
            self, mock_webpush, _sleep, service, subscription):
        reason = f"Bad {FAKE_ENDPOINT} " + "x" * 500
        mock_webpush.side_effect = push_error(400, "", reason)
        result = await send(service, subscription)
        assert result.error.startswith("HTTP 400 ")
        assert len(result.error) <= len("HTTP 400 ") + 60
        assert_no_leak(result.error)

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_webpush_exception_without_response_is_class_name(
            self, mock_webpush, _sleep, service, subscription):
        mock_webpush.side_effect = WebPushException(LEAKY_NETWORK_MESSAGE)
        result = await send(service, subscription)
        assert result.error == "WebPushException"

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_410_result_error_is_generic(
            self, mock_webpush, _sleep, service, subscription):
        mock_webpush.side_effect = push_error(410, FAKE_ENDPOINT, "Gone")
        result = await send(service, subscription)
        assert result.error == "Subscription expired/invalid (HTTP 410)"

    @pytest.mark.asyncio
    async def test_gather_exception_result_is_class_name(self, service, subscription):
        with patch.object(service, "_send_to_subscription",
                          new=AsyncMock(side_effect=RuntimeError(LEAKY_NETWORK_MESSAGE))):
            results = await service.broadcast_notification(title="t", body="b")
            event_results = await service.broadcast_event_notification(title="t", body="b")
        for r in list(results) + list(event_results):
            assert r.error == "RuntimeError"
            assert_no_leak(r.error)

    def test_safe_error_summary_never_uses_exception_text(self):
        assert pns._safe_error_summary(RuntimeError(FAKE_TOKEN)) == "RuntimeError"
        assert pns._safe_error_summary(None) == "Push delivery failed"
        assert pns._safe_error_summary(None, 503, make_response(503)) == "HTTP 503"


class TestCleanupFailuresDoNotRaise:
    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_failed_delete_commit_rolls_back_and_returns(
            self, mock_webpush, _sleep, service, subscription, db_session, caplog):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        sub_id = subscription.id
        mock_webpush.side_effect = push_error(410, "", "Gone")
        real_rollback = db_session.rollback
        with patch.object(db_session, "commit",
                          side_effect=RuntimeError(f"db down {FAKE_ENDPOINT}")), \
             patch.object(db_session, "rollback", side_effect=real_rollback) as rb:
            result = await send(service, subscription)
        assert result.success is False and result.status_code == 410
        assert result.subscription_id == sub_id
        assert mock_webpush.call_count == 1
        rb.assert_called()
        # Rolled back: session still usable and the row was not removed.
        assert exists(db_session, sub_id)
        logged = [r for r in caplog.records if r.getMessage() == "Failed to remove invalid subscription"]
        assert logged and logged[0].error_type == "RuntimeError"
        for r in caplog.records:
            if r.name == LOGGER:
                assert_no_leak(record_blob(r))

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_rollback_failure_is_swallowed(
            self, mock_webpush, _sleep, service, subscription, db_session):
        mock_webpush.side_effect = push_error(404, "", "Not Found")
        with patch.object(db_session, "commit", side_effect=RuntimeError("x")), \
             patch.object(db_session, "rollback", side_effect=RuntimeError("y")):
            result = await send(service, subscription)
        assert result.success is False and result.status_code == 404

    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_failed_last_used_commit_does_not_retry_or_fail_delivery(
            self, mock_webpush, mock_sleep, service, subscription, db_session):
        mock_webpush.return_value = MagicMock()
        with patch.object(db_session, "commit", side_effect=RuntimeError("db down")):
            result = await send(service, subscription)
        assert result.success is True and result.retries == 0
        assert mock_webpush.call_count == 1  # no duplicate notification
        mock_sleep.assert_not_called()


class TestSanitizerNeverMasksSendError:
    @pytest.mark.asyncio
    @patch.object(pns.asyncio, "sleep", new_callable=AsyncMock)
    @patch.object(pns, "webpush")
    async def test_sanitizer_failure_keeps_original_status(
            self, mock_webpush, _sleep, service, subscription):
        mock_webpush.side_effect = push_error(403, "body", "Forbidden")
        with patch.object(pns, "_redact_text", side_effect=RuntimeError("sanitizer bug")):
            result = await send(service, subscription)
        assert result.success is False
        assert result.status_code == 403
        assert result.error == "HTTP 403"  # reason dropped, still safe
        assert mock_webpush.call_count == 1

    def test_sanitize_detail_returns_none_on_internal_error(self):
        with patch.object(pns, "_redact_text", side_effect=RuntimeError("boom")):
            assert pns._sanitize_push_error_detail(make_response(500, "b", "r")) is None
