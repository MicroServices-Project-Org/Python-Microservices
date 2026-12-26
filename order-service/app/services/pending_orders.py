import asyncio
import logging
from datetime import timedelta
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload
from app.clients import inventory_client
from app.config import settings
from app.database import AsyncSessionLocal
from app.models.order import Order, OrderStatus

logger = logging.getLogger(__name__)


async def start_pending_order_job():
    """Every poll interval, clean up orders that create_order never finished."""
    while True:
        try:
            await release_stale_orders()
        except Exception as e:
            logger.error("Pending-order job failed, retrying on the next poll: %r", e)
        await asyncio.sleep(settings.PENDING_ORDER_POLL_INTERVAL_SECONDS)


async def release_stale_orders():
    """
    An order still PENDING after the timeout was interrupted (crash, inventory timeout,
    failed commit), and its stock may be reserved. Release the stock, then cancel the order.
    No order-cancelled event: the customer was never told it was confirmed.
    """
    cutoff = func.now() - timedelta(seconds=settings.PENDING_ORDER_TIMEOUT_SECONDS)
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Order.id)
            .where(Order.status == OrderStatus.PENDING, Order.created_at < cutoff)
            .order_by(Order.created_at)
            .limit(50)
        )
        order_ids = list(result.scalars().all())

    for order_id in order_ids:
        try:
            await _release_order(order_id)
        except Exception as e:  # stays PENDING, so the next poll tries again
            logger.warning("Could not release stock of pending order %s: %r", order_id, e)


async def _release_order(order_id):
    async with AsyncSessionLocal() as db:
        # Locked until commit, so create_order can't confirm the order while its stock is released.
        # skip_locked: create_order (or another replica) is finishing this order right now.
        result = await db.execute(
            select(Order)
            .options(selectinload(Order.items))
            .where(Order.id == order_id, Order.status == OrderStatus.PENDING)
            .with_for_update(skip_locked=True)
        )
        order = result.scalar_one_or_none()
        if order is None:
            return
        await inventory_client.release_stock(
            order.order_number, [(i.product_id, i.quantity) for i in order.items]
        )
        order.status = OrderStatus.CANCELLED
        await db.commit()
        logger.info("Cancelled unfinished order %s and released its stock", order.order_number)
