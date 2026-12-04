import asyncio
import sys

from loguru import logger
from sql_app.models import SharePointSolutionDoc

from app.refresh import refresh_by_sharepoint_id
from app.sharepoint.file_fetcher import sync_sharepoint_files
from app.ai.processing import process_documents


async def main():
    logger.info("Running SharePoint sync")
    await sync_sharepoint_files()

    logger.info("All done, enjoy the sync :)")



if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Exiting SPS")
