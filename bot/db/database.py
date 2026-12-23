from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.config import settings

engine = create_async_engine(
    settings.database_url,
    echo=False,
    # High-concurrency settings for SQLite under 10k users
    connect_args={"check_same_thread": False, "timeout": 30.0} if "sqlite" in settings.database_url else {},
)

AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def init_db() -> None:
    """Create all tables and configure SQLite for high concurrency."""
    from bot.db.models import Base  # noqa: PLC0415
    from sqlalchemy import text  # noqa: PLC0415

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    if "sqlite" in settings.database_url:
        async with AsyncSessionLocal() as session:
            # WAL journal allows unlimited concurrent readers alongside writers
            await session.execute(text("PRAGMA journal_mode=WAL"))
            # 30-second busy timeout prevents 'database is locked' under concurrent load
            await session.execute(text("PRAGMA busy_timeout=30000"))
            # NORMAL synchronous is 5-10x faster and safe with WAL mode
            await session.execute(text("PRAGMA synchronous=NORMAL"))
            # 64MB memory cache for SQLite index/data pages
            await session.execute(text("PRAGMA cache_size=-64000"))

            migrations = [
                "ALTER TABLE orders ADD COLUMN custom_config_name VARCHAR(64)",
                "ALTER TABLE orders ADD COLUMN original_amount_toman INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE orders ADD COLUMN discount_code VARCHAR(32)",
                "ALTER TABLE orders ADD COLUMN discount_amount_toman INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE discounts ADD COLUMN discount_type VARCHAR(10) NOT NULL DEFAULT 'PERCENT'",
                "ALTER TABLE discounts ADD COLUMN fixed_amount_toman INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE discounts ADD COLUMN max_discount_toman INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE discounts ADD COLUMN min_order_toman INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE discounts ADD COLUMN per_user_limit INTEGER NOT NULL DEFAULT 1",
                "ALTER TABLE discounts ADD COLUMN applies_to VARCHAR(16) NOT NULL DEFAULT 'ALL'",
                "ALTER TABLE discounts ADD COLUMN target_os VARCHAR(16) NOT NULL DEFAULT 'ALL'",
                "ALTER TABLE discounts ADD COLUMN first_purchase_only BOOLEAN NOT NULL DEFAULT 0",
                "ALTER TABLE discounts ADD COLUMN target_user_id BIGINT",
                "ALTER TABLE discounts ADD COLUMN description VARCHAR(256) NOT NULL DEFAULT ''",
                "ALTER TABLE discounts ADD COLUMN starts_at DATETIME",
                "ALTER TABLE discounts ADD COLUMN created_at DATETIME",
                "ALTER TABLE discounts ADD COLUMN updated_at DATETIME",
                "CREATE INDEX IF NOT EXISTS ix_orders_discount_code ON orders (discount_code)",
                "CREATE INDEX IF NOT EXISTS ix_discount_usages_lookup ON discount_usages (discount_code, user_id, status)",
                "CREATE INDEX IF NOT EXISTS ix_discount_usages_expiry ON discount_usages (status, receipt_submitted, created_at)",
            ]
            for stmt in migrations:
                try:
                    await session.execute(text(stmt))
                    await session.commit()
                except Exception:
                    await session.rollback()
            await session.commit()


async def get_session() -> AsyncSession:
    async with AsyncSessionLocal() as session:
        yield session
