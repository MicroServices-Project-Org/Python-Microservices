import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI
from app.config import settings
from app.database import engine, Base
from app.routes.order_routes import router as order_router
from app.kafka.producer import start_producer, stop_producer
from app.services.outbox_worker import start_outbox_worker
from app.services.pending_orders import start_pending_order_job
from prometheus_fastapi_instrumentator import Instrumentator
from app.logging_config import setup_logging
from app.tracing_config import setup_tracing

setup_logging("order-service")

# ─── Lifespan ─────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Create tables (including outbox)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    print(f"✅ Connected to PostgreSQL: {settings.POSTGRES_DB}")

    # Start Kafka producer
    try:
        await start_producer()
    except Exception as e:
        print(f"⚠️  Kafka unavailable — outbox worker will start the producer when Kafka is back: {e}")

    # Start background tasks: outbox publishing, and cleanup of unfinished orders
    tasks = [
        asyncio.create_task(start_outbox_worker()),
        asyncio.create_task(start_pending_order_job()),
    ]

    yield

    # Shutdown
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await stop_producer()
    await engine.dispose()
    print("🔌 Order service shutdown complete")

app = FastAPI(
    title="Order Service",
    description="Manages customer orders with guaranteed event delivery via outbox pattern",
    version="2.0.0",
    lifespan=lifespan,
)

Instrumentator().instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)

setup_tracing("order-service", app)

app.include_router(order_router, prefix="/api/orders", tags=["Orders"])


@app.get("/health")
async def health():
    return {"status": "UP", "service": settings.APP_NAME}