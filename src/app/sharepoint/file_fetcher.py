import asyncio
import json
import time
from pathlib import Path

import httpx
from azure.identity.aio import ClientSecretCredential
from loguru import logger
from sql_app.database import get_async_db
from sql_app.models import SharePointSolutionDoc
from sqlalchemy import select

from app.ai.processing import process_documents
from app.config import settings
from app.httpx_client import create_sharepoint_client
from app.refresh import refresh_by_sharepoint_article_id
from app.sharepoint.models import Folder, Image


async def sync_sharepoint_files() -> None:
    bearer_token = await get_az_token()

    async with create_sharepoint_client(bearer_token) as client:
        site_id = await get_site_id(client)
        if not site_id:
            logger.error(
                f"Failed to get site ID for SharePoint site {settings.sharepoint_site_name}"
            )
            return

        drive_id = await get_drive_id(client, site_id=site_id)
        if not drive_id:
            logger.error(
                f"Failed to get drive ID for SharePoint site {settings.sharepoint_site_name}"
            )
            return

        root_children = await get_root_children(client, drive_id=drive_id)
        if not root_children:
            logger.warning(
                f"No root children found for SharePoint site {settings.sharepoint_site_name}. Nothing to sync."
            )
            return

        files = await grab_all_files(
            client, drive_id=drive_id, root_children=root_children
        )

        if not files:
            return

        # No reason to grab a files content if the file does not require updating
        # We use the below function to check that
        async with asyncio.TaskGroup() as tg:
            task_results = [
                tg.create_task(check_if_file_requires_updating(file))
                for file in files
            ]

        files = [
            result for task in task_results if (result := task.result()) is not None
        ]

        if not files:
            logger.info(
                "Looks like no files requiring updating at this time. Thumbs up to staying up-to-date."
            )
            return

        logger.info(f"Getting file contents from {len(files)} files")
        images = await get_file_contents(
            client, drive_id=drive_id, files=files
        )

    for file in files:
        file.group_id = settings.group_id

    async with asyncio.TaskGroup() as tg:
        task_results = [
            tg.create_task(file.add_or_update_to_database()) for file in files
        ]

    file_ids = [
        result
        for file_id in task_results
        if (result := file_id.result()) is not None
    ]

    files = []

    files = await refresh_by_sharepoint_article_id(file_ids)

    sharepoint_ids = {file.sharepoint_id for file in files}

    # We will get rid of images for SharePoint docs that do not require updating
    cleaned_images = [
        image for image in images if image.sharepoint_id in sharepoint_ids
    ]

    await process_documents(documents=files, images=cleaned_images)


async def check_if_file_requires_updating(
    file: SharePointSolutionDoc,
) -> SharePointSolutionDoc | None:
    async with get_async_db() as db:
        local_file = (
            await db.execute(
                select(SharePointSolutionDoc).where(
                    SharePointSolutionDoc.sharepoint_id == file.sharepoint_id
                )
            )
        ).scalar_one_or_none()

        if not local_file:
            return file

        if file.last_modified > local_file.last_modified:
            return file

        return None


async def get_az_token() -> str:
    token = check_old_token()

    if not token:
        scope = "https://graph.microsoft.com/.default"
        async with ClientSecretCredential(
            tenant_id=settings.tenant_id.get_secret_value(),
            client_id=settings.client_id.get_secret_value(),
            client_secret=settings.secret_id_value.get_secret_value()
        ) as client:
            response = await client.get_token(scope)

        token = response.token
        expires = response.expires_on

        save_new_token(token, expires)

    return token


async def get_site_id(client: httpx.AsyncClient) -> str | None:
    url = f"sites/{settings.sharepoint_domain}.sharepoint.com:/sites/{settings.sharepoint_site_name}"

    for _ in range(3):
        try:
            response = await client.get(url)
            response.raise_for_status()

        except httpx.TimeoutException:
            logger.error(
                f"Timeout while getting site ID for SharePoint site {settings.sharepoint_site_name}"
            )
            await asyncio.sleep(5)
            continue

        except httpx.HTTPStatusError:
            logger.error(
                f"HTTP error {response.status_code} | When getting site id for SharePoint Site {settings.sharepoint_site_name}"
            )
            await asyncio.sleep(5)
            continue

        if response.is_success:
            logger.info(
                f"Successfully retrieved site ID for SharePoint site {settings.sharepoint_site_name}"
            )
            return response.json().get("id")

    logger.error(
        f"Failed to get site ID for SharePoint site {settings.sharepoint_site_name} after 3 attempts"
    )
    return None


async def get_drive_id(client: httpx.AsyncClient, site_id: str) -> str | None:
    url = f"sites/{site_id}/drives"

    for _ in range(3):
        try:
            response = await client.get(url)
            response.raise_for_status()

        except httpx.TimeoutException:
            logger.error(
                f"A timeout error occured when getting drive id for SharePoint Site {settings.sharepoint_site_name} | Site ID: {site_id}"
            )
            await asyncio.sleep(5)
            continue

        except httpx.HTTPStatusError:
            logger.error(
                f"HTTP error {response.status_code} | When getting drive ID for SharePoint Site {settings.sharepoint_site_name} | Site ID: {site_id}"
            )
            await asyncio.sleep(5)
            continue

        if response.is_success:
            response = response.json()["value"]

            for drive in response:
                drive_name: str = drive.get("name")
                if drive_name.lower() == "documents".lower():
                    logger.info(
                        f"Successfully retrieved Documents drive for SharePoint site {settings.sharepoint_site_name} | Drive ID: {drive.get('id')}"
                    )
                    return drive.get("id")

    return None


async def get_root_children(
    client: httpx.AsyncClient, drive_id: str
) -> dict | None:
    url = f"drives/{drive_id}{f'{settings.sharepoint_site_root_dir}' if settings.sharepoint_site_root_dir == '/root/children' else f'/root:{settings.sharepoint_site_root_dir}:/children'}"

    for _ in range(3):
        try:
            response = await client.get(url)
            response.raise_for_status()

        except httpx.TimeoutException:
            logger.error(
                f"A timeout error occured when getting file info for SharePoint Site {settings.sharepoint_site_name} | Drive ID: {drive_id}"
            )
            await asyncio.sleep(5)
            continue

        except httpx.HTTPStatusError:
            logger.error(
                f"HTTP error {response.status_code} | When getting root children for SharePoint site {settings.sharepoint_site_name} | Drive ID: {drive_id}"
            )
            await asyncio.sleep(5)
            continue

        if response.is_success:
            root_children = response.json()["value"]
            logger.info(
                f"Successfully retrieved {len(root_children)} root children for SharePoint site {settings.sharepoint_site_name} | Drive ID: {drive_id}"
            )
            return root_children

    logger.error(
        f"Failed to get root children for SharePoint site {settings.sharepoint_site_name} | Drive ID: {drive_id} after 3 attempts"
    )
    return None


async def grab_all_files(
    client: httpx.AsyncClient, drive_id: str, root_children: list[dict]
) -> list[SharePointSolutionDoc]:
    logger.info(
        f"Getting all files from Drive ID {drive_id} located in SharePoint site {settings.sharepoint_site_name}"
    )

    sharepoint_files: list[SharePointSolutionDoc] = []

    process_filetypes = {".docx"}

    current_children = root_children
    folders_to_process: list[Folder] = []

    """
    This loop keeps searching through the SharePoint folders until there are no
    more folders to check.
    In each pass, it adds supported files to the result and collects any folders it finds.
    It then fetches the children of those folders and checks them in the next pass.
    Clearing the folder list after each pass prevents folders from being processed repeatedly.
    """
    while True:
        if not current_children:
            break

        # We are grabbing all files and folders in the current level of folders we are in
        # E.g. if we start at root, pos. 0, then we check all files on 0, then if more folders
        # exist, we check the next level, 1. And grab all files/folders that live at that level,
        # no matter the folder.
        # We seperate each item based off if it's a file or folder
        for item in current_children:
            if item.get("file"):
                file = SharePointSolutionDoc.convert_from_json(item)
                if file.file_extension in process_filetypes:
                    logger.info(f"Found file {file.name}")
                    sharepoint_files.append(file)

            if item.get("folder"):
                folder = Folder.convert_from_json(item)
                logger.info(f"Found directory {folder.name}")
                folders_to_process.append(folder)

        # Now that the current level has been checked, let's clear it out
        # Cause we will be re-using it and adding to it new stuff, if there is any
        current_children = []

        if not folders_to_process:
            break

        # Now all folders grabbed from the current level will be checked and we will grab all items within them
        for folder in folders_to_process:
            folder_children = await folder.get_nested_children(
                client, drive_id=drive_id
            )
            if folder_children:
                current_children.extend(folder_children)

        # Now they've been all processed we must clear the list because it get's reused in the loop
        folders_to_process = []

    logger.info(
        f"Done grabbing files. Found {len(sharepoint_files)} in SharePoint Site '{settings.sharepoint_site_name}'"
    )

    return sharepoint_files


async def get_file_contents(
    client: httpx.AsyncClient,
    *,
    drive_id: str,
    files: list[SharePointSolutionDoc],
) -> list[Image]:
    task_results: list[asyncio.Task] = []
    all_images: list[dict] = []
    async with (
        asyncio.TaskGroup() as tg,
    ):
        # Need to switch over to /beta/ cause for some reason /v1.0/ requires an unkown authentication
        # and beta does not need different auth
        for file in files:
            result = tg.create_task(
                file.grab_file_content(client, drive_id=drive_id)
            )

            task_results.append(result)

    for result in task_results:
        images = result.result()

        if images:
            all_images.extend(images)

    images = []
    image_models = []
    if all_images:
        for image in all_images:
            image_models.append(Image.model_validate(image))

    return image_models


def check_old_token() -> str | None:
    try:
        with Path.open("./mstoken.json", "r") as file:
            info = json.load(file)

    except FileNotFoundError:
        return None

    now = int(time.time())

    expires = info.get("expires")

    if expires < now:
        return None

    return info.get("token")


def save_new_token(token: str, expires: int) -> None:
    payload = {"token": token, "expires": expires}

    with Path.open("./mstoken.json", "w") as file:
        json.dump(payload, file, indent=4)
