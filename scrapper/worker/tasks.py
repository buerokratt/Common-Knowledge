import shlex
import subprocess

from celery import Celery

# Not used here: an invalid value in the environment must stop the worker from
# starting. The scrapers run as separate processes, where it would only make
# every task fail and leave its source in the running status.
import scrapper.settings  # noqa: F401
from api.config import settings
from api.models import (
    SpecifiedLinksScrapeTask,
    SitemapCollectScrapperTask,
    EntireSourceScrapperTask,
    EestiScrapperTask,
    SpecifiedApiFilesScrapeTask,
)
from worker.utils import un_json

app = Celery("ckb", broker=settings.broker_url.unicode_string())


@app.task
@un_json(SpecifiedLinksScrapeTask)
def specified_links_scrapper_task(task: SpecifiedLinksScrapeTask) -> None:
    dumped_version = task.model_dump_json()
    escaped_version = shlex.quote(dumped_version)

    p = subprocess.Popen(["python", "run_specified_links_scrapper.py", escaped_version])
    p.wait()


@app.task
@un_json(SpecifiedLinksScrapeTask)
def uploaded_file_task(task: SpecifiedLinksScrapeTask) -> None:
    dumped_version = task.model_dump_json()
    escaped_version = shlex.quote(dumped_version)

    p = subprocess.Popen(["python", "run_uploaded_file.py", escaped_version])
    p.wait()


@app.task
@un_json(SitemapCollectScrapperTask)
def sitemap_collect_scrapper_task(task: SitemapCollectScrapperTask) -> None:
    dumped_version = task.model_dump_json()
    escaped_version = shlex.quote(dumped_version)

    p = subprocess.Popen(["python", "run_sitemap_collect_scrapper.py", escaped_version])
    p.wait()


@app.task
@un_json(EntireSourceScrapperTask)
def entire_source_scrapped_task(task: EntireSourceScrapperTask) -> None:
    dumped_version = task.model_dump_json()
    escaped_version = shlex.quote(dumped_version)

    p = subprocess.Popen(["python", "run_entire_source_scrapper.py", escaped_version])
    p.wait()


@app.task
@un_json(EestiScrapperTask)
def eesti_scrapper_task(task: EestiScrapperTask) -> None:
    dumped_version = task.model_dump_json()
    escaped_version = shlex.quote(dumped_version)

    p = subprocess.Popen(["python", "run_eesti_scrapper.py", escaped_version])
    p.wait()


@app.task
@un_json(SpecifiedApiFilesScrapeTask)
def specified_api_files_scrapper_task(task: SpecifiedApiFilesScrapeTask) -> None:
    dumped_version = task.model_dump_json()
    escaped_version = shlex.quote(dumped_version)

    p = subprocess.Popen(
        ["python", "run_specified_api_files_scrapper.py", escaped_version]
    )
    p.wait()
