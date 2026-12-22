"""MSG91 provider path of OTPService, against a mocked MSG91 widget API."""
import json

import httpx
import pytest
from fastapi import HTTPException

from app.core.config import settings
from app.services.otp_service import OTPService


@pytest.fixture
def msg91(monkeypatch):
    monkeypatch.setattr(settings, "OTP_DEV_MODE", False)
    monkeypatch.setattr(settings, "OTP_PROVIDER", "msg91")
    monkeypatch.setattr(settings, "MSG91_AUTHKEY", "test-key")
    monkeypatch.setattr(settings, "MSG91_WIDGET_ID", "test-widget")
    calls, replies = [], []

    def handler(request: httpx.Request):
        calls.append((request.url.path, request.headers["authkey"], json.loads(request.content)))
        return replies.pop(0)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    return calls, replies


async def test_send_returns_req_id_as_verification_id(msg91):
    calls, replies = msg91
    replies.append(httpx.Response(200, json={"type": "success", "message": "req-123"}))

    result = await OTPService.send_otp("9876543210", "91")

    assert result["verification_id"] == "req-123"
    assert result["phone"] == "+91******3210"
    assert calls == [("/api/v5/widget/sendOtp", "test-key",
                      {"widgetId": "test-widget", "identifier": "919876543210"})]


async def test_send_error_in_200_body_is_503(msg91):
    _, replies = msg91
    replies.append(httpx.Response(200, json={"type": "error", "message": "Invalid widget"}))

    with pytest.raises(HTTPException) as exc:
        await OTPService.send_otp("9876543210", "91")
    assert exc.value.status_code == 503


async def test_verify_success_and_wrong_code(msg91):
    calls, replies = msg91
    replies.append(httpx.Response(200, json={"type": "success", "message": "OTP verified successfully"}))
    replies.append(httpx.Response(200, json={"type": "error", "message": "OTP not match", "code": 705}))

    assert await OTPService.verify_otp("req-123", "111111") is True
    assert await OTPService.verify_otp("req-123", "222222") is False
    assert calls[0][2] == {"widgetId": "test-widget", "reqId": "req-123", "otp": "111111"}


async def test_missing_credentials_is_503(msg91, monkeypatch):
    monkeypatch.setattr(settings, "MSG91_AUTHKEY", "")
    with pytest.raises(HTTPException) as exc:
        await OTPService.send_otp("9876543210", "91")
    assert exc.value.status_code == 503
