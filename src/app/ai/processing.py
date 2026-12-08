import asyncio
import re

import openai
from loguru import logger
from sql_app.database import get_async_db
from sql_app.models import (
    SharePointSolutionDoc,
    SharePointSolutionDocEmbedding,
    SharePointSolutionDocImage,
)
from sqlalchemy import and_, delete, select

from app.ai.client import create_async_openai_client
from app.ai.models import EmbeddingResponse, ImageResponse
from app.sharepoint.models import Image

sem = asyncio.Semaphore(10)


async def process_documents(
    *, documents: list[SharePointSolutionDoc], images: list[Image]
) -> None:
    document_ids_being_updated = {file.id for file in documents}

    async with (
        create_async_openai_client() as client,
        asyncio.TaskGroup() as tg,
    ):
        tg.create_task(process_document_names(client, documents=documents))
        tg.create_task(
            process_document_descriptions(client, documents=documents)
        )
        tg.create_task(
            process_document_images(
                client,
                images=images,
                document_ids_being_updated=document_ids_being_updated,
            )
        )


async def process_document_descriptions(
    client: openai.AsyncOpenAI, *, documents: list[SharePointSolutionDoc]
) -> None:
    async def process(
        client: openai.AsyncClient,
        *,
        article: SharePointSolutionDoc,
        paragraph: str,
        chunk_id: int,
    ) -> None:
        async with sem, get_async_db() as db:
            article_embedding = (
                await db.execute(
                    select(SharePointSolutionDocEmbedding).where(
                        and_(
                            SharePointSolutionDocEmbedding.article_id
                            == article.id,
                            SharePointSolutionDocEmbedding.source
                            == "description",
                            SharePointSolutionDocEmbedding.chunk_id
                            == chunk_id,
                        )
                    )
                )
            ).scalar_one_or_none()

            if article_embedding and article_embedding.text == paragraph:
                return

            paragraph_embedding = await EmbeddingResponse.embed_text(
                client, text=paragraph
            )

            if not paragraph_embedding:
                logger.error(
                    f"Failed to create description embedding for SharePoint document ID#{article.id} for text chunk {chunk_id}"
                )
                return

            if not paragraph_embedding.embedding:
                logger.error(
                    f"Description embedding is empty for SharePoint document ID#{article.id} for text chunk {chunk_id}"
                )
                return

            if not article_embedding:
                article_embedding = SharePointSolutionDocEmbedding(
                    article_id=article.id,
                    source="description",
                    chunk_id=chunk_id,
                    embedding=paragraph_embedding.embedding,
                    text=paragraph,
                )
                db.add(article_embedding)
                logger.info(
                    f"Created embedding body for FreshService article ID# {article.id} for text chunk {chunk_id}"
                )

            else:
                article_embedding.article_chunck_id = chunk_id
                article_embedding.text = paragraph
                article_embedding.embedding = paragraph_embedding.embedding
                logger.info(
                    f"Updated embedding body for FreshService article ID# {article.id} for text chunk {chunk_id}"
                )

            await db.commit()

    re_case = r"(.[^\n]+)"
    # Number below came from an average amount of characters contained within a paragraph, from a simple google search.
    paragraph_embedding_threshold = 479

    async with asyncio.TaskGroup() as tg:
        for article in documents:
            chunk_id = 1
            text_to_embed = []

            if not article.content_text:
                continue

            # I think it just makes more sense to delete all description embeddings prior to processing. To avoid stale stuff.
            async with get_async_db() as db:
                await db.execute(
                    delete(SharePointSolutionDocEmbedding)
                    .where(and_(
                        SharePointSolutionDocEmbedding.article_id == article.id,
                        SharePointSolutionDocEmbedding.source == "description"
                    ))
                )

                await db.commit()

                logger.info(
                    f"Deleted existing description embeddings for SharePoint document ID#{article.id}"
                )

            for text in re.finditer(re_case, article.content_text):
                text_to_embed.append(text.group(0))
                paragraph = "\n".join(text_to_embed)
                if len(paragraph) >= paragraph_embedding_threshold:
                    text_to_embed = []
                    # We need to move the below into a sub function... cause we need to process whatever remenant text there is after most other text is processed
                    tg.create_task(
                        process(
                            client,
                            article=article,
                            paragraph=paragraph,
                            chunk_id=chunk_id,
                        )
                    )

                    chunk_id += 1

            # This if is to process the tail end of text leftover, so all text in an article is processed
            if text_to_embed:
                tg.create_task(
                    process(
                        client,
                        article=article,
                        paragraph="\n".join(text_to_embed),
                        chunk_id=chunk_id,
                    )
                )


async def process_document_names(
    client: openai.AsyncOpenAI, *, documents: list[SharePointSolutionDoc]
) -> None:
    async def process(
        client: openai.AsyncOpenAI, *, document: SharePointSolutionDoc
    ) -> None:
        async with sem, get_async_db() as db:
            local_copy = (
                await db.execute(
                    select(SharePointSolutionDocEmbedding).where(
                        and_(
                            SharePointSolutionDocEmbedding.article_id
                            == document.id,
                            SharePointSolutionDocEmbedding.source == "title",
                            SharePointSolutionDocEmbedding.chunk_id.is_(None),
                        )
                    )
                )
            ).scalar_one_or_none()

            if local_copy and local_copy.text == document.name:
                return

            embedding = await EmbeddingResponse.embed_text(
                client, text=document.name
            )

            if not embedding or not embedding.embedding:
                logger.error(
                    f"Failed to create title embedding for SharePoint document ID#{document.id}"
                )
                return

            if not local_copy:
                new_embedding = SharePointSolutionDocEmbedding()
                new_embedding.article_id = document.id
                new_embedding.text = document.name
                new_embedding.embedding = embedding.embedding
                new_embedding.source = "title"
                db.add(new_embedding)

                logger.info(
                    f"Created title embedding for SharePoint document ID#{document.id}"
                )

            else:
                local_copy.text = document.name
                local_copy.embedding = embedding.embedding

                logger.info(
                    f"Updated title embedding for SharePoint document ID#{document.id}"
                )

            await db.commit()

    async with asyncio.TaskGroup() as tg:
        for document in documents:
            tg.create_task(process(client, document=document))


async def process_document_images(
    client: openai.AsyncOpenAI,
    *,
    images: list[Image],
    document_ids_being_updated: set[int] | list[int],
) -> None:
    async def process_metadata(
        client: openai.AsyncOpenAI, *, image: Image
    ) -> SharePointSolutionDocImage | None:
        async with sem, get_async_db() as db:
            article_id = (
                await db.execute(
                    select(SharePointSolutionDoc.id).where(
                        SharePointSolutionDoc.sharepoint_id
                        == image.sharepoint_id
                    )
                )
            ).scalar_one_or_none()

            if not article_id:
                logger.error(
                    f"Could not find a SharePoint document for image {image.sharepoint_id}"
                )
                return None

            image_extension = image.get_image_extension()

            if not image_extension:
                logger.error(
                    f"Image, {image.name} is not of a supported file type."
                )
                return None

            image_response = await ImageResponse.process_image(
                client, image=image.image, image_extension=image_extension
            )

            if not image_response:
                return None

            image_orm = SharePointSolutionDocImage()
            image_orm.article_id = article_id
            image_orm.description = image_response.description

            db.add(image_orm)
            await db.commit()
            await db.refresh(image_orm)
            logger.info(
                f"Created image metadata for SharePoint document ID#{image_orm.article_id}"
            )

            return image_orm

    async def process_embedding(
        client: openai.AsyncOpenAI, *, image: SharePointSolutionDocImage
    ) -> None:
        async with sem, get_async_db() as db:
            embedding_response = await EmbeddingResponse.embed_text(
                client, text=image.description
            )

            if not embedding_response:
                return

            embedding_orm = SharePointSolutionDocEmbedding()
            embedding_orm.article_id = image.article_id
            embedding_orm.text = image.description
            embedding_orm.source = "image"
            embedding_orm.image_id = image.id
            embedding_orm.embedding = embedding_response.embedding

            db.add(embedding_orm)
            await db.commit()

            logger.info(
                f"Created image embedding for SharePoint document ID#{embedding_orm.article_id}"
            )

    async with get_async_db() as db:
        await db.execute(
            delete(SharePointSolutionDocImage).where(
                SharePointSolutionDocImage.article_id.in_(document_ids_being_updated)
            )
        )

        await db.commit()
        logger.info(
            f"Deleted existing image metadata and image embeddings for {len(document_ids_being_updated)} documents"
        )

    image_objects: list[asyncio.Task] = []

    async with asyncio.TaskGroup() as tg:
        for image in images:
            image_object = tg.create_task(
                process_metadata(client, image=image)
            )
            image_objects.append(image_object)

    create_embeddings_for_images = [
        image.result() for image in image_objects if image.result() is not None
    ]

    async with asyncio.TaskGroup() as tg:
        for image in create_embeddings_for_images:
            tg.create_task(process_embedding(client, image=image))
