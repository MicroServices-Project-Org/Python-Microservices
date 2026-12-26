from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime
from uuid import UUID

class InventoryCreate(BaseModel):
    product_id: str
    product_name: str
    quantity: int = Field(..., ge=0)

class InventoryUpdate(BaseModel):
    product_name: Optional[str] = None
    quantity: Optional[int] = Field(None, ge=0)

class StockReduceRequest(BaseModel):
    quantity: int = Field(..., gt=0, description="Quantity to reduce from stock")

class StockRestockRequest(BaseModel):
    quantity: int = Field(..., gt=0, description="Quantity to add to stock")

class ReservationItem(BaseModel):
    product_id: str
    quantity: int = Field(..., gt=0)

class ReservationRequest(BaseModel):
    order_number: str = Field(..., min_length=1)
    items: list[ReservationItem] = Field(..., min_length=1)

class ReservationResponse(BaseModel):
    order_number: str
    changed: bool = Field(..., description="False if this call had nothing left to do (e.g. a retry)")

class InventoryResponse(BaseModel):
    id: UUID
    product_id: str
    product_name: str
    quantity: int
    reserved_qty: int
    available_qty: int
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True