from sql_app.database import get_async_db
from sql_app.models import SharePointSolutionDoc
from sqlalchemy import select


async def refresh_by_sharepoint_id(
    sharepoint_ids: list[str],
) -> list[SharePointSolutionDoc]:
    async with get_async_db() as db:
        return (
            (
                await db.execute(
                    select(SharePointSolutionDoc).where(
                        SharePointSolutionDoc.id.in_(sharepoint_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
