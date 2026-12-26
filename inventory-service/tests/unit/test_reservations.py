import httpx
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql
from app.database import get_db
from app.main import app
from app.services import inventory_service
from app.services.inventory_service import release_order, reserve_order

RESERVED, CANCELLED = "ORD-1_STOCK_RESERVED", "ORD-1_ORDER_CANCELLED"


def make_db(*seen_keys):
    """AsyncSession mock: execute returns the lock, then the order's processed_events keys, then rows."""
    keys = MagicMock()
    keys.scalars.return_value.all.return_value = list(seen_keys)
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(side_effect=[MagicMock(), keys] + [MagicMock(rowcount=1)] * 5)
    return db

def sql(call) -> str:
    return str(call.args[0].compile(dialect=postgresql.dialect()))


async def test_reserve_locks_order_then_takes_every_item_and_commits():
    db = make_db()
    with patch.object(inventory_service, "reduce_stock", AsyncMock()) as reduce:
        assert await reserve_order("ORD-1", [("b", 1), ("a", 2)], db) is True
    assert "pg_advisory_xact_lock" in sql(db.execute.await_args_list[0])
    # Sorted, so two orders with the same products can't deadlock
    assert [c.args[:2] for c in reduce.await_args_list] == [("a", 2), ("b", 1)]
    assert db.add.call_args.args[0].event_key == RESERVED
    db.commit.assert_awaited_once()

async def test_reserve_adds_up_repeated_products():
    with patch.object(inventory_service, "reduce_stock", AsyncMock()) as reduce:
        await reserve_order("ORD-1", [("a", 2), ("a", 3)], make_db())
    assert [c.args[:2] for c in reduce.await_args_list] == [("a", 5)]

async def test_reserve_same_order_twice_takes_stock_once():
    db = make_db(RESERVED)
    with patch.object(inventory_service, "reduce_stock", AsyncMock()) as reduce:
        assert await reserve_order("ORD-1", [("a", 2)], db) is False
    reduce.assert_not_awaited()

@pytest.mark.parametrize("keys", [(CANCELLED,), (RESERVED, CANCELLED)])
async def test_reserve_after_release_raises_409(keys):
    # A delayed request must not take stock for an order that was already given up on
    with patch.object(inventory_service, "reduce_stock", AsyncMock()) as reduce, pytest.raises(HTTPException) as exc:
        await reserve_order("ORD-1", [("a", 2)], make_db(*keys))
    assert exc.value.status_code == 409
    reduce.assert_not_awaited()

async def test_reserve_short_item_commits_nothing():
    db = make_db()
    short = HTTPException(status_code=400, detail="Insufficient stock. Available: 0, Requested: 1")
    with patch.object(inventory_service, "reduce_stock", AsyncMock(side_effect=[None, short])), \
         pytest.raises(HTTPException) as exc:
        await reserve_order("ORD-1", [("a", 2), ("b", 1)], db)
    assert exc.value.status_code == 400
    assert "product b" in exc.value.detail
    db.commit.assert_not_awaited()

async def test_release_gives_back_reserved_stock():
    db = make_db(RESERVED)
    with patch.object(inventory_service, "restock_cancelled_order", AsyncMock(return_value=1)) as restock:
        assert await release_order("ORD-1", [("a", 2)], db) is True
    assert "pg_advisory_xact_lock" in sql(db.execute.await_args_list[0])
    restock.assert_awaited_once_with("ORD-1", [("a", 2)], db)
    db.commit.assert_awaited_once()

async def test_release_without_reservation_only_blocks_a_late_one():
    db = make_db()
    with patch.object(inventory_service, "restock_cancelled_order", AsyncMock()) as restock:
        assert await release_order("ORD-1", [("a", 2)], db) is False
    restock.assert_not_awaited()
    assert db.add.call_args.args[0].event_key == CANCELLED
    db.commit.assert_awaited_once()

async def test_release_twice_restocks_once():
    db = make_db(RESERVED, CANCELLED)
    with patch.object(inventory_service, "restock_cancelled_order", AsyncMock()) as restock:
        assert await release_order("ORD-1", [("a", 2)], db) is False
    restock.assert_not_awaited()


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()

@pytest.mark.parametrize("path,func", [("", "reserve_order"), ("/release", "release_order")])
async def test_routes(client, path, func):
    body = {"order_number": "ORD-1", "items": [{"product_id": "a", "quantity": 2}]}
    with patch.object(inventory_service, func, AsyncMock(return_value=True)) as service:
        response = await client.post(f"/api/inventory/reservations{path}", json=body)
    assert response.status_code == 200
    assert service.await_args.args[:2] == ("ORD-1", [("a", 2)])

@pytest.mark.parametrize("body", [
    {"order_number": "ORD-1", "items": []},
    {"order_number": "", "items": [{"product_id": "a", "quantity": 1}]},
    {"order_number": "ORD-1", "items": [{"product_id": "a", "quantity": 0}]},
])
async def test_reserve_rejects_bad_body(client, body):
    assert (await client.post("/api/inventory/reservations", json=body)).status_code == 422
