import asyncio
import httpx
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime, timezone
from uuid import uuid4
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.idempotency import OrderIdempotencyKey
from app.models.order import Order, OrderStatus
from app.schemas.order import OrderCreate
from app.services import order_service
from app.services.order_service import _request_hash, create_order

BODY = {"customer_name": "A", "customer_email": "a@example.com",
        "items": [{"product_id": "p1", "product_name": "P", "quantity": 2, "unit_price": 5.0}]}
DATA = OrderCreate(**BODY)


def result(value):
    return MagicMock(scalar_one_or_none=MagicMock(return_value=value), scalar_one=MagicMock(return_value=value))

def saved_key(data=DATA):
    return OrderIdempotencyKey(key="k1", request_hash=_request_hash(data), order_id=uuid4())

def make_db(*results):
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(side_effect=[result(r) for r in results])
    return db

def inventory(check=None, reserve=None):
    return patch.multiple("app.services.order_service.inventory_client",
                          check_stock=check or AsyncMock(return_value=True),
                          reserve_stock=reserve or AsyncMock(return_value=None))


async def test_new_key_is_saved_with_the_pending_order():
    db = make_db(None, "k1", OrderStatus.PENDING)  # lookup, insert, status lock
    with inventory():
        order = await create_order(DATA, db, "k1")
    assert order.status == OrderStatus.CONFIRMED
    insert = db.execute.await_args_list[1].args[0]
    assert "ON CONFLICT DO NOTHING" in str(insert.compile(dialect=postgresql.dialect()))
    assert insert.compile(dialect=postgresql.dialect()).params["key"] == "k1"

async def test_repeated_key_returns_original_order_without_touching_stock():
    original = Order(order_number="ORD-1", status=OrderStatus.CONFIRMED)
    check, reserve = AsyncMock(), AsyncMock()
    db = make_db(saved_key(), original)
    with inventory(check, reserve):
        assert await create_order(DATA, db, "k1") is original
    check.assert_not_awaited()  # the original may have taken the last item
    reserve.assert_not_awaited()
    db.add.assert_not_called()

@pytest.mark.parametrize("status,text", [
    (OrderStatus.PENDING, "still being processed"), (OrderStatus.CANCELLED, "new Idempotency-Key"),
])
async def test_repeated_key_for_unconfirmed_order_raises_409(status, text):
    db = make_db(saved_key(), Order(order_number="ORD-1", status=status))
    with inventory(), pytest.raises(HTTPException) as exc:
        await create_order(DATA, db, "k1")
    assert exc.value.status_code == 409
    assert "ORD-1" in exc.value.detail and text in exc.value.detail

async def test_key_reused_for_a_different_order_raises_422():
    other = OrderCreate(**{**BODY, "customer_name": "B"})
    with inventory(), pytest.raises(HTTPException) as exc:
        await create_order(DATA, make_db(saved_key(other)), "k1")
    assert exc.value.status_code == 422

async def test_simultaneous_request_with_same_key_wins():
    # Not there on the first lookup, but the insert conflicts: another request just saved it
    original = Order(order_number="ORD-1", status=OrderStatus.CONFIRMED)
    reserve = AsyncMock()
    db = make_db(None, None, saved_key(), original)
    with inventory(reserve=reserve):
        assert await create_order(DATA, db, "k1") is original
    db.rollback.assert_awaited_once()  # drops the duplicate order
    db.commit.assert_not_awaited()
    reserve.assert_not_awaited()


# ─── time limit ──────────────────────────────────────────────────────────────

async def hang(*args):
    await asyncio.sleep(30)

async def test_slow_reservation_is_cut_off_and_stays_pending():
    db = make_db()
    with inventory(reserve=hang), patch.object(settings, "INVENTORY_DEADLINE_SECONDS", 0.05), \
         pytest.raises(HTTPException) as exc:
        await create_order(DATA, db)
    assert exc.value.status_code == 503
    assert db.add.call_args_list[0].args[0].status == OrderStatus.PENDING

async def test_slow_stock_check_is_cut_off_before_anything_is_saved():
    db = make_db()
    with inventory(check=hang), patch.object(settings, "INVENTORY_DEADLINE_SECONDS", 0.05), \
         pytest.raises(HTTPException) as exc:
        await create_order(DATA, db)
    assert exc.value.status_code == 503
    db.add.assert_not_called()

def test_deadline_is_below_the_gateway_timeout():
    assert settings.INVENTORY_DEADLINE_SECONDS < 10  # TIMEOUT read=10.0 in api-gateway/app/main.py


# ─── route ───────────────────────────────────────────────────────────────────

@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()

@pytest.mark.parametrize("headers,key", [({"Idempotency-Key": "k1"}, "k1"), ({}, None)])
async def test_route_passes_header(client, headers, key):
    now = datetime.now(timezone.utc)
    order = Order(id=uuid4(), order_number="ORD-1", customer_name="A", customer_email="a@example.com",
                  total_amount=10, status=OrderStatus.CONFIRMED, items=[], created_at=now, updated_at=now)
    with patch.object(order_service, "create_order", AsyncMock(return_value=order)) as create:
        response = await client.post("/api/orders", json=BODY, headers=headers)
    assert response.status_code == 201
    assert create.await_args.args[2] == key

@pytest.mark.parametrize("key", ["", "x" * 256])
async def test_route_rejects_bad_key(client, key):
    assert (await client.post("/api/orders", json=BODY, headers={"Idempotency-Key": key})).status_code == 422
