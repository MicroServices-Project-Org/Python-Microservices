"""
Race tests against a real Postgres. The unit tests mock the database, so they can't catch these bugs.
Skipped unless TEST_DATABASE_URL is set, e.g. postgresql+asyncpg://user:password@localhost:5432/dbname
"""
import asyncio
import os
import uuid
from unittest.mock import AsyncMock, patch
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from app.database import Base
from app.models.idempotency import OrderIdempotencyKey  # noqa: F401 (create_all needs it)
from app.models.order import Order, OrderItem, OrderStatus
from app.models.outbox import Outbox
from app.schemas.order import OrderCreate, OrderItemCreate, OrderStatusUpdate
from app.services.order_service import cancel_order, create_order, update_order_status

DB_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL is not set")

CLIENTS = 25
ROUNDS = 10  # one round can miss a race


@pytest.fixture
async def sessions():
    """Sessions on a temporary schema, so the tests can't touch any existing table."""
    schema = f"race_test_{uuid.uuid4().hex}"
    admin = create_async_engine(DB_URL, poolclass=NullPool)
    engine = create_async_engine(
        DB_URL, pool_size=CLIENTS, connect_args={"server_settings": {"search_path": schema}}
    )
    try:
        async with admin.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        make_session = async_sessionmaker(engine, expire_on_commit=False)

        # Open every connection now. Otherwise connecting staggers the requests and hides the races.
        async def connect():
            async with make_session() as db:
                await db.execute(text("SELECT pg_sleep(0.2)"))
        await asyncio.gather(*[connect() for _ in range(CLIENTS)])

        yield make_session
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await admin.dispose()


async def call(sessions, change):
    """Run one request in its own transaction, like get_db. Returns its HTTP status code."""
    async with sessions() as db:
        try:
            await change(db)
            await db.commit()
            return 200
        except HTTPException as e:
            await db.rollback()
            return e.status_code


async def add_confirmed_order(sessions):
    async with sessions() as db:
        order = Order(
            order_number=uuid.uuid4().hex, customer_name="Test", customer_email="test@example.com",
            total_amount=2, status=OrderStatus.CONFIRMED,
            items=[OrderItem(product_id="a", product_name="a", quantity=2, unit_price=1, total_price=2)],
        )
        db.add(order)
        await db.commit()
        return order


async def count_events(sessions, order_number):
    async with sessions() as db:
        return await db.scalar(
            select(func.count()).select_from(Outbox).where(Outbox.event_payload.contains(order_number))
        )


async def test_simultaneous_cancels_publish_one_event(sessions):  # #17 in LEARNINGS.md
    for _ in range(ROUNDS):
        order = await add_confirmed_order(sessions)
        codes = await asyncio.gather(
            *[call(sessions, lambda db: cancel_order(str(order.id), db)) for _ in range(CLIENTS)]
        )
        assert (codes.count(200), codes.count(400)) == (1, CLIENTS - 1)
        assert await count_events(sessions, order.order_number) == 1


async def test_cancel_racing_ship_has_one_winner(sessions):  # #17 in LEARNINGS.md
    ship = OrderStatusUpdate(status=OrderStatus.SHIPPED)
    for _ in range(ROUNDS):
        order = await add_confirmed_order(sessions)
        codes = await asyncio.gather(
            call(sessions, lambda db: cancel_order(str(order.id), db)),
            call(sessions, lambda db: update_order_status(str(order.id), ship, db)),
        )
        assert sorted(codes) == [200, 400]
        async with sessions() as db:
            final = await db.scalar(select(Order.status).where(Order.id == order.id))
        cancelled = codes[0] == 200
        assert final == (OrderStatus.CANCELLED if cancelled else OrderStatus.SHIPPED)
        # The event gives the stock back, so a shipped order must not have one
        assert await count_events(sessions, order.order_number) == (1 if cancelled else 0)


async def test_simultaneous_requests_with_one_key_create_one_order(sessions):  # #16 in LEARNINGS.md
    data = OrderCreate(
        customer_name="Test", customer_email="test@example.com",
        items=[OrderItemCreate(product_id="a", product_name="a", quantity=1, unit_price=1)],
    )
    with patch("app.services.order_service.inventory_client") as inventory:
        inventory.check_stock = AsyncMock(return_value=True)
        inventory.reserve_stock = AsyncMock()
        codes = await asyncio.gather(
            *[call(sessions, lambda db: create_order(data, db, "one-key")) for _ in range(CLIENTS)]
        )
    assert 200 in codes and set(codes) <= {200, 409}  # 409: the first request is still being processed
    inventory.reserve_stock.assert_awaited_once()
    async with sessions() as db:
        assert list(await db.scalars(select(Order.status))) == [OrderStatus.CONFIRMED]
        assert await db.scalar(select(func.count()).select_from(Outbox)) == 1
