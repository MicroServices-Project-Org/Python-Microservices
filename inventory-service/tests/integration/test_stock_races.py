"""
Race tests against a real Postgres. The unit tests mock the database, so they can't catch these bugs.
Skipped unless TEST_DATABASE_URL is set, e.g. postgresql+asyncpg://user:password@localhost:5432/dbname
"""
import asyncio
import os
import uuid
import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from app.database import Base
from app.models.inventory import Inventory
from app.models.processed_event import ProcessedEvent  # noqa: F401 (create_all needs it)
from app.services.inventory_service import reduce_stock, release_order, reserve_order, restock

DB_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL is not set")

CLIENTS = 25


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


async def call(sessions, func, *args):
    """Run one request in its own transaction, like get_db. Returns its HTTP status code."""
    async with sessions() as db:
        try:
            await func(*args, db)
            await db.commit()
            return 200
        except HTTPException as e:
            await db.rollback()
            return e.status_code


async def add_products(sessions, **stock):
    async with sessions() as db:
        db.add_all([Inventory(product_id=p, product_name=p, quantity=q) for p, q in stock.items()])
        await db.commit()


async def quantity(sessions, product_id):
    async with sessions() as db:
        return await db.scalar(select(Inventory.quantity).where(Inventory.product_id == product_id))


async def test_simultaneous_buyers_cannot_oversell(sessions):  # #14 in LEARNINGS.md
    await add_products(sessions, a=5)
    codes = await asyncio.gather(*[call(sessions, reduce_stock, "a", 1) for _ in range(CLIENTS)])
    assert (codes.count(200), codes.count(400)) == (5, 20)
    assert await quantity(sessions, "a") == 0


async def test_simultaneous_restocks_all_count(sessions):  # #14 in LEARNINGS.md
    await add_products(sessions, a=0)
    codes = await asyncio.gather(*[call(sessions, restock, "a", 1) for _ in range(CLIENTS)])
    assert set(codes) == {200}
    assert await quantity(sessions, "a") == CLIENTS


async def test_simultaneous_reduce_and_restock_lose_no_update(sessions):  # #14 in LEARNINGS.md
    await add_products(sessions, a=100)
    codes = await asyncio.gather(
        *[call(sessions, func, "a", 1) for _ in range(12) for func in (reduce_stock, restock)]
    )
    assert set(codes) == {200}
    assert await quantity(sessions, "a") == 100


async def test_same_order_reserved_and_released_many_times_counts_once(sessions):  # #15 in LEARNINGS.md
    await add_products(sessions, a=100)
    codes = await asyncio.gather(*[call(sessions, reserve_order, "X", [("a", 2)]) for _ in range(CLIENTS)])
    assert set(codes) == {200}
    assert await quantity(sessions, "a") == 98
    codes = await asyncio.gather(*[call(sessions, release_order, "X", [("a", 2)]) for _ in range(CLIENTS)])
    assert set(codes) == {200}
    assert await quantity(sessions, "a") == 100


async def test_reserve_racing_release_leaves_stock_balanced(sessions):  # #15 in LEARNINGS.md
    await add_products(sessions, a=100)
    for _ in range(5):
        orders = [uuid.uuid4().hex for _ in range(12)]
        codes = await asyncio.gather(
            *[call(sessions, func, o, [("a", 1)]) for o in orders for func in (reserve_order, release_order)]
        )
        assert set(codes) <= {200, 409}  # 409: released before the reservation arrived
        assert await quantity(sessions, "a") == 100


async def test_orders_listing_products_in_opposite_order_do_not_deadlock(sessions):  # #15 in LEARNINGS.md
    await add_products(sessions, a=1000, b=1000)
    for _ in range(5):
        # A deadlock raises DBAPIError out of gather
        codes = await asyncio.gather(*[
            call(sessions, reserve_order, uuid.uuid4().hex, items)
            for _ in range(12) for items in ([("a", 1), ("b", 1)], [("b", 1), ("a", 1)])
        ])
        assert set(codes) == {200}
    assert [await quantity(sessions, p) for p in "ab"] == [880, 880]
