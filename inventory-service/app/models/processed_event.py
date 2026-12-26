from sqlalchemy import Column, String, DateTime, func
from app.database import Base


class ProcessedEvent(Base):
    """Order events and stock reservations already applied, so a repeat isn't applied twice."""
    __tablename__ = "processed_events"

    event_key = Column(String, primary_key=True)  # "<order_number>_STOCK_RESERVED" or "<order_number>_ORDER_CANCELLED"
    processed_at = Column(DateTime(timezone=True), server_default=func.now())
