import httpx
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from fastapi import HTTPException, status
from app.config import settings
from app.clients.circuit_breaker import CircuitBreaker, CircuitBreakerError


# ─── Circuit Breaker ──────────────────────────────────────────────────────────
# Opens after 5 consecutive failures, resets after 30 seconds
inventory_breaker = CircuitBreaker(name="inventory-service", fail_max=5, reset_timeout=30)
inventory_breaker.exclude(HTTPException)  # Don't count 404/400 as failures


# ─── HTTP Client ──────────────────────────────────────────────────────────────
def get_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=settings.INVENTORY_SERVICE_URL,
        timeout=httpx.Timeout(connect=3.0, read=5.0, write=3.0, pool=5.0),
    )


# ─── Raw HTTP calls ──────────────────────────────────────────────────────────

async def _raw_check_stock(product_id: str, quantity: int) -> bool:
    """Raw HTTP call to check stock."""
    async with get_client() as client:
        print(f"📡 Checking stock: {product_id} (qty: {quantity})")
        response = await client.get(
            f"/api/inventory/{product_id}/check",
            params={"quantity": quantity},
        )
        if response.status_code == 404:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Product {product_id} not found in inventory",
            )
        response.raise_for_status()
        result = response.json().get("in_stock", False)
        print(f"✅ Stock check result: {product_id} → in_stock={result}")
        return result


async def _raw_reservation_call(path: str, order_number: str, items: list[tuple[str, int]]) -> None:
    async with get_client() as client:
        response = await client.post(
            path,
            json={
                "order_number": order_number,
                "items": [{"product_id": p, "quantity": q} for p, q in items],
            },
        )
    if response.is_client_error:
        try:
            detail = response.json()["detail"]
        except (ValueError, KeyError, TypeError):
            detail = "Inventory service rejected the request"
        raise HTTPException(status_code=response.status_code, detail=detail)
    response.raise_for_status()


# ─── Retry callback ──────────────────────────────────────────────────────────

def _log_retry(retry_state):
    print(
        f"🔄 Retry attempt {retry_state.attempt_number}/3 "
        f"for inventory call — waiting {retry_state.next_action.sleep:.1f}s"
    )


# ─── Check Stock (Retry → Circuit Breaker → Timeout) ─────────────────────────

@retry(
    retry=retry_if_exception_type((httpx.TransportError, CircuitBreakerError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    before_sleep=_log_retry,
    reraise=True,
)
async def check_stock(product_id: str, quantity: int) -> bool:
    """
    Call Inventory Service to verify stock.

    Resilience layers (outermost to innermost):
    1. Retry — retries up to 3 times on transient network errors
    2. Circuit Breaker — opens after 5 consecutive failures, fails fast for 30s
    3. Timeout — 3s connect, 5s read
    """
    try:
        return await inventory_breaker.call(_raw_check_stock, product_id, quantity)

    except CircuitBreakerError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Inventory service is temporarily unavailable. Please try again later.",
        )
    except HTTPException:
        raise  # Business errors pass through
    except (httpx.TimeoutException, httpx.ConnectError) as e:
        print(f"❌ Inventory Service unreachable for {product_id}: {e}")
        raise  # Let tenacity retry — if all retries exhausted, outer handler catches


# ─── Reserve / Release Stock ─────────────────────────────────────────────────

@retry(
    retry=retry_if_exception_type((httpx.TransportError, httpx.HTTPStatusError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    before_sleep=_log_retry,
    reraise=True,
)
async def reserve_stock(order_number: str, items: list[tuple[str, int]]) -> None:
    """
    Take the stock for a whole order, all or nothing. Retried, because inventory takes
    the stock only once per order_number.

    Raises HTTPException (4xx) if inventory refused. Any other exception means the
    result is unknown: the stock may have been taken, so release_stock must follow.
    """
    await inventory_breaker.call(
        _raw_reservation_call, "/api/inventory/reservations", order_number, items
    )


async def release_stock(order_number: str, items: list[tuple[str, int]]) -> None:
    """
    Give back an unconfirmed order's stock, if it was taken. Safe to repeat. Not
    retried here: the pending-order job calls it again on its next run.
    """
    await inventory_breaker.call(
        _raw_reservation_call, "/api/inventory/reservations/release", order_number, items
    )
