import json
import httpx
import pytest
from unittest.mock import patch
from fastapi import HTTPException
from tenacity import wait_none
from app.clients import inventory_client
from app.clients.circuit_breaker import CircuitBreaker, CircuitBreakerError

ITEMS = [("prod-001", 2), ("prod-002", 1)]


@pytest.fixture
def inventory():
    """Serve inventory calls from `replies` (responses or exceptions) and record the requests."""
    replies, requests = [], []

    def handler(request):
        requests.append(request)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def client():
        return httpx.AsyncClient(base_url="http://inventory", transport=httpx.MockTransport(handler))

    breaker = CircuitBreaker(name="test", fail_max=5, reset_timeout=30).exclude(HTTPException)
    with patch.object(inventory_client, "get_client", client), \
         patch.object(inventory_client, "inventory_breaker", breaker), \
         patch.object(inventory_client.reserve_stock.retry, "wait", wait_none()):
        yield replies, requests, breaker


async def test_reserve_sends_whole_order(inventory):
    replies, requests, _ = inventory
    replies.append(httpx.Response(200, json={}))
    await inventory_client.reserve_stock("ORD-1", ITEMS)

    assert (requests[0].method, requests[0].url.path) == ("POST", "/api/inventory/reservations")
    assert json.loads(requests[0].content) == {
        "order_number": "ORD-1",
        "items": [{"product_id": "prod-001", "quantity": 2}, {"product_id": "prod-002", "quantity": 1}],
    }

@pytest.mark.parametrize("code", [400, 404, 409])
async def test_reserve_rejection_is_final(inventory, code):
    replies, requests, breaker = inventory
    replies.append(httpx.Response(code, json={"detail": "no"}))
    with pytest.raises(HTTPException) as exc:
        await inventory_client.reserve_stock("ORD-1", ITEMS)
    assert (exc.value.status_code, exc.value.detail) == (code, "no")
    assert len(requests) == 1  # not retried
    assert breaker.fail_counter == 0

@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), httpx.ConnectError("down"), httpx.Response(500)])
async def test_reserve_retries_same_order_number(inventory, failure):
    # Safe because inventory takes the stock only once per order number
    replies, requests, _ = inventory
    replies.extend([failure, httpx.Response(200, json={})])
    await inventory_client.reserve_stock("ORD-1", ITEMS)
    assert len(requests) == 2
    assert requests[0].content == requests[1].content

async def test_reserve_raises_after_three_failures(inventory):
    replies, requests, _ = inventory
    replies.extend([httpx.ReadTimeout("slow")] * 3)
    with pytest.raises(httpx.ReadTimeout):
        await inventory_client.reserve_stock("ORD-1", ITEMS)
    assert len(requests) == 3

async def test_reserve_open_circuit_sends_nothing(inventory):
    _, requests, breaker = inventory
    for _ in range(5):
        breaker._on_failure(ConnectionError())
    with pytest.raises(CircuitBreakerError):
        await inventory_client.reserve_stock("ORD-1", ITEMS)
    assert requests == []

async def test_release_sends_whole_order(inventory):
    replies, requests, _ = inventory
    replies.append(httpx.Response(200, json={}))
    await inventory_client.release_stock("ORD-1", ITEMS)
    assert requests[0].url.path == "/api/inventory/reservations/release"
    assert json.loads(requests[0].content)["order_number"] == "ORD-1"

async def test_release_error_propagates(inventory):
    replies, _, _ = inventory
    replies.append(httpx.Response(500))
    with pytest.raises(httpx.HTTPStatusError):
        await inventory_client.release_stock("ORD-1", ITEMS)
