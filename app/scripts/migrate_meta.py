"""Apply the metadata schema migration using the configured Meta MySQL connection."""

import asyncio

from app.clients.mysql_client_manager import meta_mysql_client_manager
from app.repositories.mysql.meta.migrations import (
    check_metadata_schema,
    upgrade_metadata_schema,
)


async def migrate() -> None:
    manager = meta_mysql_client_manager
    manager.init()
    try:
        async with manager.engine.begin() as connection:
            await connection.run_sync(upgrade_metadata_schema)
            await connection.run_sync(check_metadata_schema)
        print("元数据库表结构已就绪")
    finally:
        await manager.close()


if __name__ == "__main__":
    asyncio.run(migrate())
