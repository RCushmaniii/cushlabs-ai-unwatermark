"""The in-app rate limiter must key on the real client IP.

Production topology: Caddy (host) → 127.0.0.1:8000 → container, so every
request's peer is the Docker gateway 172.18.0.1 and the real client is in
X-Forwarded-For. Before this fix all users shared one bucket.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("ANTHROPIC_API_KEY", "test-key-for-ci")

from fastapi.testclient import TestClient  # noqa: E402
from starlette.requests import Request  # noqa: E402

from unwatermark import web  # noqa: E402

GATEWAY = ("172.18.0.1", 50000)  # what the app sees behind Caddy
PUBLIC = ("8.8.8.8", 50000)  # a client reaching the app directly


def _request(peer: str | None, xff: str | None = None) -> Request:
    headers = [(b"x-forwarded-for", xff.encode())] if xff is not None else []
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": headers,
        "client": (peer, 1234) if peer is not None else None,
    }
    return Request(scope)


class TestClientIp:
    def test_private_peer_uses_forwarded_ip(self):
        assert web._client_ip(_request("172.18.0.1", "198.51.100.7")) == "198.51.100.7"

    def test_loopback_peer_uses_forwarded_ip(self):
        assert web._client_ip(_request("127.0.0.1", "198.51.100.7")) == "198.51.100.7"

    def test_right_most_forwarded_entry_wins(self):
        # The left entries are whatever the client claimed; the nearest proxy appends last.
        req = _request("172.18.0.1", "1.1.1.1, 198.51.100.7")
        assert web._client_ip(req) == "198.51.100.7"

    def test_public_peer_ignores_spoofed_header(self):
        assert web._client_ip(_request("8.8.8.8", "1.1.1.1")) == "8.8.8.8"

    @pytest.mark.parametrize("xff", ["", "garbage", "198.51.100.7, not-an-ip", " , "])
    def test_bad_header_falls_back_to_peer(self, xff):
        assert web._client_ip(_request("172.18.0.1", xff)) == "172.18.0.1"

    def test_ipv6_forwarded(self):
        assert web._client_ip(_request("172.18.0.1", "2001:db8::1")) == "2001:db8::1"

    @pytest.mark.parametrize("peer", [None, "", "testclient"])
    def test_never_raises_on_odd_peers(self, peer):
        assert web._client_ip(_request(peer, "198.51.100.7"))


@pytest.fixture
def fresh_limiter():
    web.limiter.enabled = True
    web.limiter.reset()
    yield
    web.limiter.reset()


def _post(client: TestClient, xff: str | None = None):
    headers = {"X-Forwarded-For": xff} if xff else {}
    # An unsupported type is rejected cheaply with a 400 after the limiter counts it.
    return client.post("/process", files={"file": ("a.exe", b"MZ")}, headers=headers)


def test_users_behind_caddy_get_separate_buckets(fresh_limiter):
    client = TestClient(web.app, client=GATEWAY)
    for _ in range(10):
        assert _post(client, "198.51.100.7").status_code == 400
    blocked = _post(client, "198.51.100.7")
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"].isdigit()
    # A different user behind the same proxy is unaffected.
    assert _post(client, "198.51.100.8").status_code == 400


def test_rotating_spoofed_header_does_not_bypass(fresh_limiter):
    client = TestClient(web.app, client=PUBLIC)
    codes = [_post(client, f"10.0.0.{i}").status_code for i in range(11)]
    assert codes[-1] == 429


def test_limits_include_hourly_caps():
    assert "hour" in web.PROCESS_RATE_LIMIT
    assert "hour" in web.ANALYZE_RATE_LIMIT
