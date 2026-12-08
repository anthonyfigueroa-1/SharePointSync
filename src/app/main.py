import asyncio

from loguru import logger

from app.sharepoint.file_fetcher import sync_sharepoint_files


async def main():
    logger.info("Running SharePoint sync")
    await sync_sharepoint_files()

    logger.info("All done, enjoy the sync :)")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Exiting SPS")
