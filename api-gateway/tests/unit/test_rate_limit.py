"""
Rate limits are per client. Behind a proxy, uvicorn takes the client address from X-Forwarded-For,
but only if the proxy is in FORWARDED_ALLOW_IPS (set in k8s/apps/api-gateway.yaml).
"""
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from httpx import ASGITransport, AsyncClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from app.main import app
from app.middleware.rate_limit import limiter

AI_LIMIT = 15  # RATE_LIMIT_AI default
PROXY = "10.244.0.7"


@pytest.fixture(autouse=True)
def fresh_limits():
    limiter.reset()
    yield
    limiter.reset()


async def send(count, peer, forwarded_for=None):
    """Send requests from `peer` the way uvicorn hands them to the app. Returns the status codes."""
    wrapped = ProxyHeadersMiddleware(app, trusted_hosts="10.244.0.0/16")
    headers = {"X-Forwarded-For": forwarded_for} if forwarded_for else {}
    downstream = MagicMock(status_code=200, content=b"{}", headers={"content-type": "application/json"})
    with patch("app.main.http_client", MagicMock(request=AsyncMock(return_value=downstream))):
        transport = ASGITransport(app=wrapped, client=(peer, 1234))
        async with AsyncClient(transport=transport, base_url="http://test", headers=headers) as client:
            return [(await client.get("/api/ai/x")).status_code for _ in range(count)]


async def test_clients_behind_the_proxy_have_separate_limits():
    assert await send(AI_LIMIT + 1, PROXY, "203.0.113.1") == [200] * AI_LIMIT + [429]
    assert await send(1, PROXY, "203.0.113.2") == [200]


async def test_header_is_ignored_when_not_sent_by_the_proxy():
    assert await send(AI_LIMIT, "198.51.100.9", "203.0.113.1") == [200] * AI_LIMIT
    assert await send(1, "198.51.100.9", "203.0.113.2") == [429]


async def test_fake_address_added_before_the_proxy_is_ignored():
    # The proxy appends the real address, so only the last untrusted one counts
    assert await send(AI_LIMIT, PROXY, "1.1.1.1, 203.0.113.1") == [200] * AI_LIMIT
    assert await send(1, PROXY, "2.2.2.2, 203.0.113.1") == [429]
