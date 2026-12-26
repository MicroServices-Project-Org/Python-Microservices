from sqlalchemy import Column, DateTime, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import UUID
from app.database import Base


class OrderIdempotencyKey(Base):
    """
    Idempotency-Key headers already used, so a repeated request returns the original order.
    A separate table, because create_all can't add a column to the existing orders table.
    """
    __tablename__ = "order_idempotency_keys"

    key = Column(String(255), primary_key=True)
    request_hash = Column(String(64), nullable=False)  # detects a key reused for a different order
    order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
