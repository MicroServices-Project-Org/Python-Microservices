import asyncio
import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import selectinload
from fastapi import HTTPException, status
from app.models.order import Order, OrderItem, OrderStatus
from app.models.outbox import Outbox
from app.models.idempotency import OrderIdempotencyKey
from app.schemas.order import OrderCreate, OrderStatusUpdate
from app.clients import inventory_client
from app.config import settings

logger = logging.getLogger(__name__)

# Changes a client may make. PENDING is missing on purpose: it means "stock not settled yet",
# so only create_order and the pending-order job move orders out of it.
ALLOWED_STATUS_CHANGES = {
    OrderStatus.CONFIRMED: {OrderStatus.SHIPPED, OrderStatus.CANCELLED},
    OrderStatus.SHIPPED: {OrderStatus.DELIVERED},
}


def _generate_order_number() -> str:
    now = datetime.now(timezone.utc)
    return f"ORD-{now.strftime('%Y%m%d')}-{str(uuid.uuid4())[:8].upper()}"


def _build_order_event(order: Order, event_type: str) -> dict:
    """Build the Kafka event payload for an order."""
    return {
        "event_type": event_type,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "order_number": order.order_number,
        "customer_name": order.customer_name,
        "customer_email": order.customer_email,
        "total_amount": order.total_amount,
        "items": [
            {
                "product_id": i.product_id,
                "product_name": i.product_name,
                "quantity": i.quantity,
                "price": i.unit_price,
            }
            for i in order.items
        ],
    }


async def _save_to_outbox(db: AsyncSession, topic: str, payload: dict):
    """
    Save an event to the outbox table within the current transaction.
    The outbox worker will pick it up and publish to Kafka.
    """
    outbox_event = Outbox(
        topic=topic,
        event_payload=json.dumps(payload),
    )
    db.add(outbox_event)


async def _finish_pending_order(order: Order, new_status: OrderStatus, db: AsyncSession) -> bool:
    """
    Move a PENDING order to its final status, without committing. Returns False if the
    pending-order job got there first. The row lock makes the two wait for each other.
    """
    result = await db.execute(select(Order.status).where(Order.id == order.id).with_for_update())
    if result.scalar_one() != OrderStatus.PENDING:
        return False
    order.status = new_status
    await db.flush()
    await db.refresh(order, ["updated_at", "items"])  # see _change_status
    return True


def _request_hash(data: OrderCreate) -> str:
    return hashlib.sha256(data.model_dump_json().encode()).hexdigest()


async def _find_original_order(key: str, data: OrderCreate, db: AsyncSession) -> Optional[Order]:
    """
    Return the order already created with this Idempotency-Key, or None if the key is new.
    Raises if the key can't be answered with a confirmed order.
    """
    result = await db.execute(select(OrderIdempotencyKey).where(OrderIdempotencyKey.key == key))
    saved = result.scalar_one_or_none()
    if saved is None:
        return None
    if saved.request_hash != _request_hash(data):
        raise HTTPException(
            status_code=422,
            detail="This Idempotency-Key was already used for a different order",
        )
    order = await get_order(str(saved.order_id), db)
    if order.status == OrderStatus.PENDING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Order {order.order_number} is still being processed. Try again shortly with the same key.",
        )
    if order.status == OrderStatus.CANCELLED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Order {order.order_number} was cancelled. Use a new Idempotency-Key to order again.",
        )
    return order


async def create_order(
    data: OrderCreate, db: AsyncSession, idempotency_key: Optional[str] = None
) -> Order:
    # Before the stock check: the original order may have taken the last item
    if idempotency_key:
        original = await _find_original_order(idempotency_key, data, db)
        if original:
            return original

    # Shared by both inventory steps, so we answer before the gateway gives up on us
    deadline = asyncio.get_running_loop().time() + settings.INVENTORY_DEADLINE_SECONDS

    # Step 1 — Check stock for all items
    for item in data.items:
        try:
            async with asyncio.timeout_at(deadline):
                in_stock = await inventory_client.check_stock(item.product_id, item.quantity)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Inventory service unavailable, order not placed",
            )
        if not in_stock:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Insufficient stock for product: {item.product_name}",
            )

    # Step 2 — Calculate total
    total = sum(i.quantity * i.unit_price for i in data.items)

    # Step 3 — Save the order as PENDING, and commit before reserving stock. If anything
    # goes wrong after that (even a crash), pending_orders.py finds the row and releases the stock.
    order = Order(
        order_number=_generate_order_number(),
        customer_name=data.customer_name,
        customer_email=data.customer_email,
        total_amount=round(total, 2),
        status=OrderStatus.PENDING,
    )
    db.add(order)
    await db.flush()

    # Step 4 — Save order items
    for item in data.items:
        order_item = OrderItem(
            order_id=order.id,
            product_id=item.product_id,
            product_name=item.product_name,
            quantity=item.quantity,
            unit_price=item.unit_price,
            total_price=round(item.quantity * item.unit_price, 2),
        )
        db.add(order_item)

    await db.flush()
    await db.refresh(order, ["items"])

    if idempotency_key:
        # Saved with the order. If a request with the same key is saving its order right now,
        # this waits for it, inserts nothing, and we return that order instead.
        claimed = await db.execute(
            pg_insert(OrderIdempotencyKey)
            .values(key=idempotency_key, request_hash=_request_hash(data), order_id=order.id)
            .on_conflict_do_nothing()
            .returning(OrderIdempotencyKey.key)
        )
        if claimed.scalar_one_or_none() is None:
            await db.rollback()
            return await _find_original_order(idempotency_key, data, db)
    await db.commit()

    # Step 5 — Reserve stock for the whole order
    unconfirmed = HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=f"Order {order.order_number} could not be confirmed. Check its status before trying again.",
    )
    try:
        async with asyncio.timeout_at(deadline):
            await inventory_client.reserve_stock(
                order.order_number, [(i.product_id, i.quantity) for i in data.items]
            )
    except HTTPException:
        # Refused, so no stock was taken
        await _finish_pending_order(order, OrderStatus.CANCELLED, db)
        await db.commit()
        raise
    except Exception as e:
        logger.warning("Order %s left PENDING, reservation result unknown: %r", order.order_number, e)
        raise unconfirmed

    # Step 6 — Confirm the order and save its event to the outbox (SAME TRANSACTION).
    # Committed here because get_db commits after the response is sent, too late to report a failure.
    try:
        confirmed = await _finish_pending_order(order, OrderStatus.CONFIRMED, db)
        if confirmed:
            await _save_to_outbox(db, settings.KAFKA_ORDER_TOPIC, _build_order_event(order, "ORDER_PLACED"))
            await db.commit()
    except Exception as e:
        await db.rollback()
        logger.error("Order %s could not be confirmed after reserving stock: %r", order.order_number, e)
        raise unconfirmed
    if not confirmed:
        logger.warning("Order %s was given up on before it could be confirmed", order.order_number)
        raise unconfirmed

    logger.info("Order %s confirmed, event saved to outbox", order.order_number)
    return order


async def get_order(order_id: str, db: AsyncSession, for_update: bool = False) -> Order:
    try:
        oid = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid order ID")

    query = select(Order).options(selectinload(Order.items)).where(Order.id == oid)
    if for_update:
        query = query.with_for_update()
    result = await db.execute(query)
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail=f"Order {order_id} not found")
    return order


async def get_orders_by_email(email: str, db: AsyncSession) -> list[Order]:
    result = await db.execute(
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.customer_email == email)
        .order_by(Order.created_at.desc())
    )
    return list(result.scalars().all())


async def get_all_orders(db: AsyncSession) -> list[Order]:
    result = await db.execute(
        select(Order)
        .options(selectinload(Order.items))
        .order_by(Order.created_at.desc())
    )
    return list(result.scalars().all())


async def update_order_status(
    order_id: str, data: OrderStatusUpdate, db: AsyncSession
) -> Order:
    # Locked, so that e.g. a cancel and a ship at the same time can't both succeed
    order = await get_order(order_id, db, for_update=True)
    if data.status == order.status:
        return order
    return await _change_status(order, data.status, db)


async def cancel_order(order_id: str, db: AsyncSession) -> Order:
    order = await get_order(order_id, db, for_update=True)
    return await _change_status(order, OrderStatus.CANCELLED, db)


async def _change_status(order: Order, new_status: OrderStatus, db: AsyncSession) -> Order:
    """Change the status of an order whose row is locked, and commit. Raises 400 if not allowed."""
    if new_status not in ALLOWED_STATUS_CHANGES.get(order.status, set()):
        if new_status == OrderStatus.CANCELLED:
            detail = f"Cannot cancel order with status {order.status.value}"
        else:
            detail = f"Cannot change status from {order.status.value} to {new_status.value}"
        raise HTTPException(status_code=400, detail=detail)

    order.status = new_status
    await db.flush()
    # updated_at is set by the DB on UPDATE (onupdate=func.now()), so the flush expires it.
    # Reload it here: a lazy load during response serialization raises MissingGreenlet (500).
    await db.refresh(order, ["updated_at", "items"])

    if new_status == OrderStatus.CANCELLED:
        # Tells inventory to give the stock back
        await _save_to_outbox(
            db, settings.KAFKA_ORDER_CANCELLED_TOPIC, _build_order_event(order, "ORDER_CANCELLED")
        )
    # Committed here because get_db commits after the response is sent
    await db.commit()
    logger.info("Order %s is now %s", order.order_number, new_status.value)
    return order
