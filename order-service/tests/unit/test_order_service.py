import json
import httpx
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
from datetime import datetime, timezone
from fastapi import HTTPException
from app.services.order_service import (
    create_order, get_order, get_all_orders,
    get_orders_by_email, update_order_status, cancel_order
)
from app.clients.circuit_breaker import CircuitBreakerError
from app.schemas.order import OrderCreate, OrderItemCreate, OrderStatusUpdate
from app.models.order import Order, OrderStatus
from app.models.outbox import Outbox

# ─── Helpers ─────────────────────────────────────────────────────────────────

def make_mock_item(product_id="prod-001", quantity=2, unit_price=999.99):
    item = MagicMock()
    item.id = uuid4()
    item.order_id = uuid4()
    item.product_id = product_id
    item.product_name = "iPhone 15 Pro"
    item.quantity = quantity
    item.unit_price = unit_price
    item.total_price = round(quantity * unit_price, 2)
    return item

def make_mock_order(status=OrderStatus.CONFIRMED):
    order = MagicMock()
    order.id = uuid4()
    order.order_number = "ORD-20260221-ABC12345"
    order.customer_name = "Yash Vyas"
    order.customer_email = "yash@example.com"
    order.total_amount = 1999.98
    order.status = status
    order.items = [make_mock_item()]
    order.created_at = datetime.now(timezone.utc)
    order.updated_at = datetime.now(timezone.utc)
    return order

def make_mock_db():
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    db.delete = AsyncMock()
    # create_order re-reads the status under a row lock before changing it
    db.execute = AsyncMock(return_value=MagicMock(scalar_one=MagicMock(return_value=OrderStatus.PENDING)))
    return db

def added(db, model):
    return [c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], model)]

SAMPLE_ORDER = OrderCreate(
    customer_name="Yash Vyas",
    customer_email="yash@example.com",
    items=[
        OrderItemCreate(
            product_id="prod-001",
            product_name="iPhone 15 Pro",
            quantity=2,
            unit_price=999.99
        )
    ]
)

SAMPLE_ORDER_MULTI = OrderCreate(
    customer_name="Yash Vyas",
    customer_email="yash@example.com",
    items=[
        OrderItemCreate(
            product_id="prod-001",
            product_name="iPhone 15 Pro",
            quantity=2,
            unit_price=999.99
        ),
        OrderItemCreate(
            product_id="prod-002",
            product_name="AirPods Pro",
            quantity=1,
            unit_price=249.99
        )
    ]
)


# ─── create_order ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_create_order_success():
    db = make_mock_db()

    async def mock_refresh(obj, attrs=None):
        if hasattr(obj, 'items'):
            obj.items = [make_mock_item()]

    db.refresh = mock_refresh

    with patch("app.services.order_service.inventory_client.check_stock", AsyncMock(return_value=True)), \
         patch("app.services.order_service.inventory_client.reserve_stock", AsyncMock(return_value=None)):
        result = await create_order(SAMPLE_ORDER, db)

    db.add.assert_called()
    db.flush.assert_called()

@pytest.mark.asyncio
async def test_create_order_calculates_total_correctly():
    db = make_mock_db()

    async def mock_refresh(obj, attrs=None):
        if hasattr(obj, 'items'):
            obj.items = [make_mock_item(quantity=2, unit_price=999.99)]

    db.refresh = mock_refresh

    with patch("app.services.order_service.inventory_client.check_stock", AsyncMock(return_value=True)), \
         patch("app.services.order_service.inventory_client.reserve_stock", AsyncMock(return_value=None)):
        result = await create_order(SAMPLE_ORDER, db)

    assert result.total_amount == 1999.98

@pytest.mark.asyncio
async def test_create_order_multi_item_total():
    db = make_mock_db()

    async def mock_refresh(obj, attrs=None):
        if hasattr(obj, 'items'):
            obj.items = [
                make_mock_item("prod-001", 2, 999.99),
                make_mock_item("prod-002", 1, 249.99)
            ]
    db.refresh = mock_refresh

    with patch("app.services.order_service.inventory_client.check_stock", AsyncMock(return_value=True)), \
         patch("app.services.order_service.inventory_client.reserve_stock", AsyncMock(return_value=None)):
        result = await create_order(SAMPLE_ORDER_MULTI, db)

    # 2 * 999.99 + 1 * 249.99 = 2249.97
    assert result.total_amount == 2249.97

@pytest.mark.asyncio
async def test_create_order_insufficient_stock_raises_400():
    db = make_mock_db()

    with patch("app.services.order_service.inventory_client.check_stock", AsyncMock(return_value=False)):
        with pytest.raises(HTTPException) as exc:
            await create_order(SAMPLE_ORDER, db)

    assert exc.value.status_code == 400
    assert "Insufficient stock" in exc.value.detail

@pytest.mark.asyncio
async def test_create_order_checks_all_items():
    db = make_mock_db()
    check_mock = AsyncMock(return_value=True)

    async def mock_refresh(obj, attrs=None):
        if hasattr(obj, 'items'):
            obj.items = []
    db.refresh = mock_refresh

    with patch("app.services.order_service.inventory_client.check_stock", check_mock), \
         patch("app.services.order_service.inventory_client.reserve_stock", AsyncMock(return_value=None)):
        await create_order(SAMPLE_ORDER_MULTI, db)

    assert check_mock.call_count == 2

@pytest.mark.asyncio
async def test_create_order_stops_on_first_out_of_stock():
    db = make_mock_db()
    # First item out of stock
    check_mock = AsyncMock(side_effect=[False, True])

    with patch("app.services.order_service.inventory_client.check_stock", check_mock):
        with pytest.raises(HTTPException) as exc:
            await create_order(SAMPLE_ORDER_MULTI, db)

    assert exc.value.status_code == 400
    # Should stop after first failure — only called once
    assert check_mock.call_count == 1

@pytest.mark.asyncio
async def test_create_order_reserves_all_items_in_one_call():
    db = make_mock_db()
    reserve_mock = AsyncMock(return_value=None)

    async def mock_refresh(obj, attrs=None):
        if hasattr(obj, 'items'):
            obj.items = [
                make_mock_item("prod-001", 2, 999.99),
                make_mock_item("prod-002", 1, 249.99)
            ]
    db.refresh = mock_refresh

    with patch("app.services.order_service.inventory_client.check_stock", AsyncMock(return_value=True)), \
         patch("app.services.order_service.inventory_client.reserve_stock", reserve_mock):
        order = await create_order(SAMPLE_ORDER_MULTI, db)

    reserve_mock.assert_awaited_once_with(order.order_number, [("prod-001", 2), ("prod-002", 1)])

@pytest.mark.asyncio
async def test_create_order_saves_event_to_outbox():
    """
    Order Service uses the outbox pattern: instead of publishing directly to Kafka,
    it saves an Outbox row in the same transaction. A background worker reads the
    outbox and publishes asynchronously.
    """
    db = make_mock_db()

    async def mock_refresh(obj, attrs=None):
        if hasattr(obj, 'items'):
            obj.items = [make_mock_item()]
    db.refresh = mock_refresh

    with patch("app.services.order_service.inventory_client.check_stock", AsyncMock(return_value=True)), \
         patch("app.services.order_service.inventory_client.reserve_stock", AsyncMock(return_value=None)):
        await create_order(SAMPLE_ORDER, db)

    # Among all the db.add() calls (Order, OrderItems, Outbox), find the Outbox one.
    added_objects = [call.args[0] for call in db.add.call_args_list]
    outbox_events = [
        o for o in added_objects
        if hasattr(o, "topic") and hasattr(o, "event_payload")
    ]
    assert len(outbox_events) == 1, "Exactly one outbox event should be saved for the order"

    outbox = outbox_events[0]
    payload = json.loads(outbox.event_payload)
    assert payload["event_type"] == "ORDER_PLACED"
    assert "order_number" in payload
    assert "customer_email" in payload
    assert "items" in payload
    assert payload["customer_email"] == "yash@example.com"

@pytest.mark.asyncio
async def test_create_order_generates_unique_order_number():
    db1 = make_mock_db()
    db2 = make_mock_db()

    async def mock_refresh(obj, attrs=None):
        if hasattr(obj, 'items'):
            obj.items = [make_mock_item()]

    db1.refresh = mock_refresh
    db2.refresh = mock_refresh

    with patch("app.services.order_service.inventory_client.check_stock", AsyncMock(return_value=True)), \
         patch("app.services.order_service.inventory_client.reserve_stock", AsyncMock(return_value=None)):
        order1 = await create_order(SAMPLE_ORDER, db1)
        order2 = await create_order(SAMPLE_ORDER, db2)

    assert order1.order_number != order2.order_number
    assert order1.order_number.startswith("ORD-")
    assert order2.order_number.startswith("ORD-")

@pytest.mark.asyncio
async def test_create_order_status_is_confirmed():
    db = make_mock_db()

    async def mock_refresh(obj, attrs=None):
        if hasattr(obj, 'items'):
            obj.items = [make_mock_item()]
    db.refresh = mock_refresh

    with patch("app.services.order_service.inventory_client.check_stock", AsyncMock(return_value=True)), \
         patch("app.services.order_service.inventory_client.reserve_stock", AsyncMock(return_value=None)):
        result = await create_order(SAMPLE_ORDER, db)

    assert result.status == OrderStatus.CONFIRMED


# ─── create_order: reservation outcomes ──────────────────────────────────────

def patch_inventory(reserve):
    return patch.multiple("app.services.order_service.inventory_client",
                          check_stock=AsyncMock(return_value=True), reserve_stock=reserve)

@pytest.mark.asyncio
async def test_create_order_commits_pending_order_before_reserving():
    # A crash after the reservation must leave a row for the recovery job to find
    db = make_mock_db()

    async def reserve(order_number, items):
        db.commit.assert_awaited_once()
        assert added(db, Order)[0].status == OrderStatus.PENDING
        assert added(db, Outbox) == []

    with patch_inventory(reserve):
        order = await create_order(SAMPLE_ORDER, db)
    assert order.status == OrderStatus.CONFIRMED
    assert db.commit.await_count == 2  # committed here, not after the response is sent

@pytest.mark.asyncio
async def test_create_order_rejected_reservation_cancels_order_without_event():
    db = make_mock_db()
    rejected = AsyncMock(side_effect=HTTPException(status_code=400, detail="Insufficient stock"))

    with patch_inventory(rejected), pytest.raises(HTTPException) as exc:
        await create_order(SAMPLE_ORDER_MULTI, db)
    assert exc.value.status_code == 400
    assert added(db, Order)[0].status == OrderStatus.CANCELLED
    assert added(db, Outbox) == []
    assert db.commit.await_count == 2

@pytest.mark.asyncio
@pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), httpx.ConnectError("down"), CircuitBreakerError("open")])
async def test_create_order_unknown_reservation_result_stays_pending(error):
    # Inventory may have taken the stock, so the recovery job has to release it
    db = make_mock_db()

    with patch_inventory(AsyncMock(side_effect=error)), pytest.raises(HTTPException) as exc:
        await create_order(SAMPLE_ORDER, db)
    assert exc.value.status_code == 503
    order = added(db, Order)[0]
    assert order.status == OrderStatus.PENDING
    assert order.order_number in exc.value.detail
    assert added(db, Outbox) == []

@pytest.mark.asyncio
async def test_create_order_failed_confirmation_returns_503():
    db = make_mock_db()
    db.commit = AsyncMock(side_effect=[None, ConnectionError("db down")])

    with patch_inventory(AsyncMock(return_value=None)), pytest.raises(HTTPException) as exc:
        await create_order(SAMPLE_ORDER, db)
    assert exc.value.status_code == 503
    db.rollback.assert_awaited()

@pytest.mark.asyncio
async def test_create_order_not_confirmed_if_recovery_job_cancelled_it_first():
    db = make_mock_db()
    db.execute.return_value.scalar_one.return_value = OrderStatus.CANCELLED

    with patch_inventory(AsyncMock(return_value=None)), pytest.raises(HTTPException) as exc:
        await create_order(SAMPLE_ORDER, db)
    assert exc.value.status_code == 503
    assert added(db, Outbox) == []


# ─── PENDING orders belong to create_order and the recovery job ──────────────

def db_returning(order):
    db = make_mock_db()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=order)))
    return db

@pytest.mark.asyncio
async def test_cancel_pending_order_raises_400():
    db = db_returning(make_mock_order(status=OrderStatus.PENDING))
    with pytest.raises(HTTPException) as exc:
        await cancel_order(str(uuid4()), db)
    assert exc.value.status_code == 400
    db.add.assert_not_called()  # its stock may not be reserved, so nothing may restock it

# ─── get_order ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_get_order_success():
    db = make_mock_db()
    mock_order = make_mock_order()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_order
    db.execute = AsyncMock(return_value=mock_result)

    result = await get_order(str(mock_order.id), db)
    assert result.order_number == "ORD-20260221-ABC12345"

@pytest.mark.asyncio
async def test_get_order_not_found_raises_404():
    db = make_mock_db()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=mock_result)

    with pytest.raises(HTTPException) as exc:
        await get_order(str(uuid4()), db)
    assert exc.value.status_code == 404

@pytest.mark.asyncio
async def test_get_order_invalid_id_raises_400():
    db = make_mock_db()

    with pytest.raises(HTTPException) as exc:
        await get_order("not-a-uuid", db)
    assert exc.value.status_code == 400


# ─── get_all_orders ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_get_all_orders_returns_list():
    db = make_mock_db()
    orders = [make_mock_order(), make_mock_order()]
    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = orders
    db.execute = AsyncMock(return_value=mock_result)

    result = await get_all_orders(db)
    assert len(result) == 2

@pytest.mark.asyncio
async def test_get_all_orders_empty():
    db = make_mock_db()
    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(return_value=mock_result)

    result = await get_all_orders(db)
    assert result == []


# ─── get_orders_by_email ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_get_orders_by_email_returns_list():
    db = make_mock_db()
    orders = [make_mock_order(), make_mock_order()]
    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = orders
    db.execute = AsyncMock(return_value=mock_result)

    result = await get_orders_by_email("yash@example.com", db)
    assert len(result) == 2

@pytest.mark.asyncio
async def test_get_orders_by_email_empty():
    db = make_mock_db()
    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(return_value=mock_result)

    result = await get_orders_by_email("nobody@example.com", db)
    assert result == []


# ─── update_order_status ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_update_order_status_success():
    db = make_mock_db()
    mock_order = make_mock_order(status=OrderStatus.CONFIRMED)
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_order
    db.execute = AsyncMock(return_value=mock_result)

    async def mock_refresh(obj, attrs=None):
        pass
    db.refresh = mock_refresh

    result = await update_order_status(
        str(mock_order.id),
        OrderStatusUpdate(status=OrderStatus.SHIPPED),
        db
    )
    assert result.status == OrderStatus.SHIPPED

@pytest.mark.asyncio
async def test_update_order_status_refreshes_updated_at():
    db = make_mock_db()
    mock_order = make_mock_order(status=OrderStatus.CONFIRMED)
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_order
    db.execute = AsyncMock(return_value=mock_result)

    await update_order_status(str(mock_order.id), OrderStatusUpdate(status=OrderStatus.SHIPPED), db)
    db.refresh.assert_awaited_once_with(mock_order, ["updated_at", "items"])

@pytest.mark.asyncio
async def test_update_order_status_not_found_raises_404():
    db = make_mock_db()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=mock_result)

    with pytest.raises(HTTPException) as exc:
        await update_order_status(
            str(uuid4()),
            OrderStatusUpdate(status=OrderStatus.SHIPPED),
            db
        )
    assert exc.value.status_code == 404


# ─── cancel_order ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_cancel_order_success():
    db = make_mock_db()
    mock_order = make_mock_order(status=OrderStatus.CONFIRMED)
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_order
    db.execute = AsyncMock(return_value=mock_result)

    async def mock_refresh(obj, attrs=None):
        pass
    db.refresh = mock_refresh

    result = await cancel_order(str(mock_order.id), db)
    assert result.status == OrderStatus.CANCELLED

@pytest.mark.asyncio
async def test_cancel_order_refreshes_updated_at():
    # updated_at is expired by the flush (DB onupdate); it must be reloaded before serialization
    db = make_mock_db()
    mock_order = make_mock_order(status=OrderStatus.CONFIRMED)
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_order
    db.execute = AsyncMock(return_value=mock_result)
    db.refresh = AsyncMock()

    await cancel_order(str(mock_order.id), db)
    db.refresh.assert_awaited_once_with(mock_order, ["updated_at", "items"])

@pytest.mark.asyncio
async def test_cancel_already_cancelled_order_raises_400():
    db = make_mock_db()
    mock_order = make_mock_order(status=OrderStatus.CANCELLED)
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_order
    db.execute = AsyncMock(return_value=mock_result)

    with pytest.raises(HTTPException) as exc:
        await cancel_order(str(mock_order.id), db)
    assert exc.value.status_code == 400
    db.add.assert_not_called()  # no second order-cancelled event in the outbox

@pytest.mark.asyncio
async def test_cancel_shipped_order_raises_400():
    db = make_mock_db()
    mock_order = make_mock_order(status=OrderStatus.SHIPPED)
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_order
    db.execute = AsyncMock(return_value=mock_result)

    with pytest.raises(HTTPException) as exc:
        await cancel_order(str(mock_order.id), db)
    assert exc.value.status_code == 400
    assert "Cannot cancel" in exc.value.detail

@pytest.mark.asyncio
async def test_cancel_delivered_order_raises_400():
    db = make_mock_db()
    mock_order = make_mock_order(status=OrderStatus.DELIVERED)
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_order
    db.execute = AsyncMock(return_value=mock_result)

    with pytest.raises(HTTPException) as exc:
        await cancel_order(str(mock_order.id), db)
    assert exc.value.status_code == 400

@pytest.mark.asyncio
async def test_cancel_order_not_found_raises_404():
    db = make_mock_db()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=mock_result)

    with pytest.raises(HTTPException) as exc:
        await cancel_order(str(uuid4()), db)
    assert exc.value.status_code == 404


# ─── Status changes: which are allowed, and what they publish (#17) ──────────

ALLOWED = {
    (OrderStatus.CONFIRMED, OrderStatus.SHIPPED),
    (OrderStatus.CONFIRMED, OrderStatus.CANCELLED),
    (OrderStatus.SHIPPED, OrderStatus.DELIVERED),
}

@pytest.mark.asyncio
@pytest.mark.parametrize("current,new", [
    (a, b) for a in OrderStatus for b in OrderStatus if a != b and (a, b) not in ALLOWED
])
async def test_update_status_rejects_invalid_change(current, new):
    order = make_mock_order(status=current)
    db = db_returning(order)
    with pytest.raises(HTTPException) as exc:
        await update_order_status(str(uuid4()), OrderStatusUpdate(status=new), db)
    assert exc.value.status_code == 400
    assert order.status == current
    db.add.assert_not_called()

@pytest.mark.asyncio
@pytest.mark.parametrize("current,new", sorted(ALLOWED))
async def test_update_status_allows_valid_change(current, new):
    db = db_returning(make_mock_order(status=current))
    result = await update_order_status(str(uuid4()), OrderStatusUpdate(status=new), db)
    assert result.status == new
    db.commit.assert_awaited_once()

@pytest.mark.asyncio
@pytest.mark.parametrize("current", list(OrderStatus))
async def test_update_status_to_same_status_changes_nothing(current):
    db = db_returning(make_mock_order(status=current))
    result = await update_order_status(str(uuid4()), OrderStatusUpdate(status=current), db)
    assert result.status == current
    db.add.assert_not_called()  # repeating CANCELLED must not publish a second event

@pytest.mark.asyncio
async def test_both_ways_of_cancelling_publish_one_order_cancelled_event():
    for cancel in (
        lambda db: cancel_order(str(uuid4()), db),
        lambda db: update_order_status(str(uuid4()), OrderStatusUpdate(status=OrderStatus.CANCELLED), db),
    ):
        order = make_mock_order(status=OrderStatus.CONFIRMED)
        db = db_returning(order)
        await cancel(db)
        [event] = added(db, Outbox)
        assert event.topic == "order-cancelled"
        payload = json.loads(event.event_payload)
        assert payload["order_number"] == order.order_number
        assert [i["quantity"] for i in payload["items"]] == [i.quantity for i in order.items]

@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    lambda db: cancel_order(str(uuid4()), db),
    lambda db: update_order_status(str(uuid4()), OrderStatusUpdate(status=OrderStatus.SHIPPED), db),
])
async def test_status_changes_lock_the_order_row(change):
    # Without the lock, a cancel and a ship at the same time both succeed
    db = db_returning(make_mock_order(status=OrderStatus.CONFIRMED))
    await change(db)
    assert "FOR UPDATE" in str(db.execute.await_args_list[0].args[0])
