from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_NAME: str = "order-service"
    APP_PORT: int = 8002

    # PostgreSQL
    POSTGRES_USER: str = "admin"
    POSTGRES_PASSWORD: str = "password"
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5433
    POSTGRES_DB: str = "order_db"

    # Inventory Service
    INVENTORY_SERVICE_URL: str = "http://localhost:8003"
    # Total time one order may spend on inventory calls, retries included.
    # Keep it below the gateway's 10s read timeout (TIMEOUT in api-gateway/app/main.py)
    INVENTORY_DEADLINE_SECONDS: float = 8

    # Kafka
    KAFKA_BOOTSTRAP_SERVERS: str = "localhost:9092"
    KAFKA_ORDER_TOPIC: str = "order-placed"
    KAFKA_ORDER_CANCELLED_TOPIC: str = "order-cancelled"

    # Outbox Worker
    OUTBOX_POLL_INTERVAL_SECONDS: int = 5
    OUTBOX_RETENTION_DAYS: int = 7

    # Orders still PENDING after the timeout are cancelled and their stock released.
    # Keep the timeout longer than INVENTORY_DEADLINE_SECONDS, plus time for the database
    PENDING_ORDER_TIMEOUT_SECONDS: int = 120
    PENDING_ORDER_POLL_INTERVAL_SECONDS: int = 15

    @property
    def DATABASE_URL(self) -> str:
        return (
            f"postgresql+asyncpg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )

    model_config = SettingsConfigDict(env_file=".env")


settings = Settings()