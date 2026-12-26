from unittest.mock import AsyncMock, MagicMock, patch
import httpx
from sqlalchemy.dialects import postgresql
from app.models.order import Order, OrderItem, OrderStatus
from app.services import pending_orders


def make_order(number):
    return Order(order_number=number, status=OrderStatus.PENDING,
                 items=[OrderItem(product_id="prod-001", quantity=2)])

async def run(orders, release):
    """Run the job; `orders` holds what each row lock returns (None: no longer PENDING, or locked)."""
    ids = MagicMock()
    ids.scalars.return_value.all.return_value = list(range(len(orders)))
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[ids] + [
        MagicMock(scalar_one_or_none=MagicMock(return_value=o)) for o in orders])
    session = MagicMock()
    session.return_value.__aenter__ = AsyncMock(return_value=db)
    session.return_value.__aexit__ = AsyncMock(return_value=False)
    with patch.object(pending_orders, "AsyncSessionLocal", session), \
         patch.object(pending_orders.inventory_client, "release_stock", release):
        await pending_orders.release_stale_orders()
    return db


async def test_stale_order_is_released_then_cancelled():
    order = make_order("ORD-1")

    async def release(number, items):
        assert (number, items) == ("ORD-1", [("prod-001", 2)])
        assert order.status == OrderStatus.PENDING

    db = await run([order], release)
    assert order.status == OrderStatus.CANCELLED
    db.commit.assert_awaited_once()
    db.add.assert_not_called()  # the customer never had a confirmed order, so no event

async def test_failed_release_leaves_order_pending_and_continues():
    first, second = make_order("ORD-1"), make_order("ORD-2")
    await run([first, second], AsyncMock(side_effect=[httpx.ConnectError("down"), None]))
    assert first.status == OrderStatus.PENDING  # retried on the next poll
    assert second.status == OrderStatus.CANCELLED

async def test_order_confirmed_meanwhile_is_left_alone():
    release = AsyncMock()
    await run([None], release)
    release.assert_not_awaited()

async def test_queries_only_old_pending_orders_and_locks_them():
    db = await run([make_order("ORD-1")], AsyncMock())
    find, lock = (str(c.args[0].compile(dialect=postgresql.dialect())) for c in db.execute.await_args_list)
    assert "orders.status =" in find and "orders.created_at <" in find
    assert "orders.status =" in lock and "SKIP LOCKED" in lock
