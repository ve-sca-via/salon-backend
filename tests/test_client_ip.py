"""
client_ip(): the rate-limit key (audit F-07).

On prod, uvicorn's ProxyHeadersMiddleware runs with trusted_hosts="*", so the
connection IP it reports is the caller-controlled leftmost X-Forwarded-For
entry -- verified on 2026-12-18 with a spoofed header on /health. These tests
pin which sources client_ip() may believe and when.
"""
import pytest
from starlette.requests import Request

from app.core import rate_limit
from app.core.rate_limit import client_ip

SECRET = "s3cret-shared-with-the-web-app"


def _req(headers: dict, peer: str = "10.0.0.5") -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": (peer, 1234),
    }
    return Request(scope)


@pytest.fixture
def cfg(monkeypatch):
    def _set(secret="", header=""):
        monkeypatch.setattr(rate_limit.settings, "TRUSTED_PROXY_SECRET", secret)
        monkeypatch.setattr(rate_limit.settings, "CLIENT_IP_HEADER", header)
    return _set


def test_defaults_keep_the_connection_ip(cfg):
    cfg()
    r = _req({"X-Lubist-Client-IP": "203.0.113.7", "do-connecting-ip": "198.51.100.1"})
    assert client_ip(r) == "10.0.0.5"


def test_web_app_ip_is_used_with_the_right_secret(cfg):
    cfg(secret=SECRET)
    r = _req({"X-Lubist-Client-IP": "203.0.113.7", "X-Lubist-Proxy-Key": SECRET})
    assert client_ip(r) == "203.0.113.7"


@pytest.mark.parametrize("key", ["", "wrong", SECRET + "x"])
def test_web_app_ip_is_ignored_without_the_right_secret(cfg, key):
    cfg(secret=SECRET)
    r = _req({"X-Lubist-Client-IP": "203.0.113.7", "X-Lubist-Proxy-Key": key})
    assert client_ip(r) == "10.0.0.5"


def test_web_app_header_is_ignored_when_no_secret_is_configured(cfg):
    """An empty secret must not match an empty/absent key."""
    cfg(secret="")
    r = _req({"X-Lubist-Client-IP": "203.0.113.7", "X-Lubist-Proxy-Key": ""})
    assert client_ip(r) == "10.0.0.5"


def test_platform_header_is_used_only_when_configured(cfg):
    cfg(header="do-connecting-ip")
    assert client_ip(_req({"do-connecting-ip": "198.51.100.1"})) == "198.51.100.1"


def test_web_app_ip_wins_over_platform_header(cfg):
    """Through the web app the platform header holds Vercel's IP, not the user's."""
    cfg(secret=SECRET, header="do-connecting-ip")
    r = _req({
        "X-Lubist-Client-IP": "203.0.113.7",
        "X-Lubist-Proxy-Key": SECRET,
        "do-connecting-ip": "54.0.0.1",
    })
    assert client_ip(r) == "203.0.113.7"


@pytest.mark.parametrize("bad", ["not-an-ip", "203.0.113.7, 10.0.0.1", ""])
def test_malformed_values_fall_back(cfg, bad):
    cfg(secret=SECRET, header="do-connecting-ip")
    r = _req({"X-Lubist-Client-IP": bad, "X-Lubist-Proxy-Key": SECRET, "do-connecting-ip": bad})
    assert client_ip(r) == "10.0.0.5"


def test_ipv6_is_normalised(cfg):
    cfg(secret=SECRET)
    r = _req({"X-Lubist-Client-IP": "2409:40E0::0001", "X-Lubist-Proxy-Key": SECRET})
    assert client_ip(r) == "2409:40e0::1"


def test_limiter_uses_client_ip():
    assert rate_limit.limiter._key_func is client_ip
