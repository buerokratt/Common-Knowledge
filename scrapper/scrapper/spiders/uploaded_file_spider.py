from collections.abc import AsyncIterator

import requests
from scrapy import Request
from scrapy.http import Response

from scrapper.items import ScrappedItem
from scrapper.spiders.specified_pages_spider import SpecifiedPagesSpider


class UploadedFileSpider(SpecifiedPagesSpider):
    name = "uploaded_file"
    uses_object_storage = True

    def get_meta(self) -> dict:
        """
        Override to disable Playwright for uploaded files.
        Uploaded files from S3 should use direct HTTP download.
        """
        return {}

    async def parse(
        self, response: Response, **kwargs: object
    ) -> AsyncIterator[ScrappedItem | Request]:
        assert response.request is not None

        requests.post(
            f"{self.settings.get('CKB_RUUTER_INTERNAL')}/pipeline/delete-file-sync",
            json={
                "source_file_id": response.request.meta["source_file"].id,
            },
        )

        # async yield from super().parse(response, **kwargs)
        async for obj in super().parse(response, **kwargs):
            yield obj
