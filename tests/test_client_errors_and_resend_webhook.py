"""Crash reports and email bounces: the log lines the Better Stack alerts watch for."""
import base64
import hashlib
import hmac
import json
import logging
import time

import pytest

from app.core.config import settings
from app.services import email_webhook_service

CRASH = "/api/client-errors"
RESEND = "/api/webhooks/resend"
KEY = b"0123456789abcdef01234567"
SECRET = "whsec_" + base64.b64encode(KEY).decode()


@pytest.fixture()
def activity(monkeypatch):
    calls = []

    async def log(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(email_webhook_service.ActivityLogService, "log", log)
    monkeypatch.setattr(settings, "RESEND_WEBHOOK_SECRET", SECRET)
    return calls


def _send(client, event, *, key=KEY, at=None, prefix=""):
    body = json.dumps(event).encode()
    stamp = str(int(time.time() if at is None else at))
    signature = base64.b64encode(hmac.new(key, f"msg_1.{stamp}.".encode() + body, hashlib.sha256).digest()).decode()
    return client.post(RESEND, content=body, headers={
        "svix-id": "msg_1", "svix-timestamp": stamp, "svix-signature": f"{prefix}v1,{signature}"})


def _bounce():
    return {"type": "email.bounced", "data": {
        "to": ["owner@example.com"], "subject": "Complete your registration",
        "bounce": {"message": "Mailbox does not exist", "type": "Permanent"}}}


def _records(caplog, logger):
    return [r for r in caplog.records if r.name == logger]


def test_bounce_raises_an_error_line_and_a_dashboard_entry(client, activity, caplog):
    response = _send(client, _bounce())
    assert response.status_code == 200 and response.json()["action"] == "bounced_logged"
    [record] = _records(caplog, "app.services.email_webhook_service")
    assert record.levelno == logging.ERROR
    assert "owner@example.com" in record.message and "Mailbox does not exist" in record.message
    assert activity[0]["action"] == "email_failed"


def test_failed_email_reports_its_reason(client, activity, caplog):
    _send(client, {"type": "email.failed", "data": {"to": ["a@example.com"], "failed": {"reason": "quota"}}})
    [record] = _records(caplog, "app.services.email_webhook_service")
    assert record.levelno == logging.ERROR and "quota" in record.message


def test_delivered_email_is_ignored(client, activity, caplog):
    assert _send(client, {"type": "email.delivered", "data": {}}).json()["action"] == "ignored"
    assert not _records(caplog, "app.services.email_webhook_service") and not activity


def test_second_signature_is_accepted_while_a_secret_rotates(client, activity):
    assert _send(client, _bounce(), prefix="v1,b2xk ").status_code == 200


@pytest.mark.parametrize("options", [{"key": b"wrong"}, {"at": 0}], ids=["wrong secret", "replayed"])
def test_unverified_event_is_rejected(client, activity, options):
    assert _send(client, _bounce(), **options).status_code == 400
    assert not activity


def test_missing_secret_asks_resend_to_retry_without_a_payment_alert(client, activity, monkeypatch, caplog):
    monkeypatch.setattr(settings, "RESEND_WEBHOOK_SECRET", "")
    assert _send(client, _bounce()).status_code == 503
    assert all(r.levelno < logging.ERROR for r in _records(caplog, "app.api.webhooks"))


def test_crash_is_logged_without_the_query_string(client, caplog):
    response = client.post(CRASH, json={"app": "admin", "message": "x is\nundefined", "stack": "at Page",
                                        "path": "/reset?token=secret"})
    assert response.status_code == 204
    [record] = _records(caplog, "app.api.client_errors")
    assert record.levelno == logging.ERROR
    assert record.message == "admin crash on /reset: x is undefined"


def test_stale_tab_after_a_deploy_does_not_alert(client, caplog):
    client.post(CRASH, json={"app": "website", "message": "ChunkLoadError: Loading chunk 12 failed"})
    [record] = _records(caplog, "app.api.client_errors")
    assert record.levelno == logging.WARNING


@pytest.mark.parametrize("body", [{"app": "other", "message": "x"}, {"app": "admin", "message": ""},
                                  {"app": "admin", "message": "x" * 1001}])
def test_malformed_crash_report_is_refused(client, body):
    assert client.post(CRASH, json=body).status_code == 422
