from fastapi import Depends, FastAPI

from api.models import (
    SpecifiedLinksScrapeTask,
    SitemapCollectScrapperTask,
    EntireSourceScrapperTask,
    UploadedFileTask,
    LinkToScrape,
    SpecifiedApiFilesScrapeTask,
)
from worker.tasks import (
    specified_links_scrapper_task,
    sitemap_collect_scrapper_task,
    entire_source_scrapped_task,
    uploaded_file_task,
    specified_api_files_scrapper_task,
)
from api.models import EestiScrapperTask
from api.service_keys import require_service_key
from worker.tasks import eesti_scrapper_task

# Every endpoint checks the caller's key first (api/service_keys.py).
app = FastAPI(dependencies=[Depends(require_service_key)])


@app.post("/specified-pages-scrapper-task")
def trigger_specified_pages_scrapper_task(task: SpecifiedLinksScrapeTask) -> None:
    # Always ignore stopping for manual file refresh
    task.ignore_stopping = True
    specified_links_scrapper_task.delay(task.model_dump(mode="json"))  # type: ignore[attr-defined]


@app.post("/uploaded-file")
def trigger_uploaded_file_task(task: UploadedFileTask) -> None:
    links = []
    for url in task.urls:
        for download in task.download_files:
            if download.path == url.path:
                if download.download_url is None:
                    continue

                url.url = download.download_url
                links.append(LinkToScrape(**url.model_dump()))
    task_to_run = SpecifiedLinksScrapeTask(**{**task.model_dump(), "urls": links})
    uploaded_file_task.delay(task_to_run.model_dump(mode="json"))  # type: ignore[attr-defined]


@app.post("/sitemap-collect-scrapper-task")
def trigger_sitemap_collect_scrapper_task(task: SitemapCollectScrapperTask) -> None:
    sitemap_collect_scrapper_task.delay(task.model_dump(mode="json"))  # type: ignore[attr-defined]


@app.post("/entire-source-scrapper-task")
def trigger_entire_source_scrapper_task(task: EntireSourceScrapperTask) -> None:
    entire_source_scrapped_task.delay(task.model_dump(mode="json"))  # type: ignore[attr-defined]


@app.post("/eesti-scrapper-task")
def trigger_eesti_scrapper_task(task: EestiScrapperTask) -> None:
    eesti_scrapper_task.delay(task.model_dump(mode="json"))  # type: ignore[attr-defined]


@app.post("/specified-api-files-scrapper-task")
def trigger_specified_api_files_scrapper_task(
    task: SpecifiedApiFilesScrapeTask,
) -> None:
    # Always ignore stopping for manual file refresh
    task.ignore_stopping = True
    specified_api_files_scrapper_task.delay(task.model_dump(mode="json"))  # type: ignore[attr-defined]
