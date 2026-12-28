# Scrapper Service

A web scraping service built with Scrapy and FastAPI that collects data from various sources including websites, APIs, and uploaded files. The service supports multiple scraping strategies and processes data for the Common Knowledge Base.

## Overview

The scrapper service is responsible for:
- Scraping content from websites and APIs
- Processing uploaded files 
- Generating metadata for scraped content
- Handling different content types (HTML, documents, etc.)
- Providing background task processing via Celery

## Architecture

```
scrapper/
├── api/                    # FastAPI application
│   ├── app.py             # Main API endpoints
│   ├── models.py          # Pydantic models for API requests
│   ├── config.py          # Configuration settings
│   └── utils.py           # Utility functions
├── scrapper/              # Scrapy project
│   ├── spiders/           # Spider implementations
│   │   ├── base_spider.py         # Base spider class
│   │   ├── eesti_spider.py        # Estonian government sites
│   │   ├── entire_source_spider.py # Full website scraping
│   │   ├── sitemap_collect_spider.py # Sitemap-based scraping
│   │   ├── specified_api_files_spider.py # API file scraping
│   │   ├── specified_pages_spider.py # Specific page scraping
│   │   └── uploaded_file_spider.py # Uploaded file processing
│   ├── items.py           # Scrapy item definitions
│   ├── pipelines.py       # Data processing pipelines
│   ├── middlewares.py     # Custom middlewares
│   ├── settings.py        # Scrapy settings
│   └── utils.py           # Utility functions
├── worker/                # Celery worker tasks
│   ├── tasks.py           # Background task definitions
│   └── utils.py           # Worker utilities
└── run_*.py              # Individual scraper execution scripts
```

## Features

### Scraping Types

1. **Specified Pages**: Scrape specific URLs provided in a list
2. **Entire Source**: Comprehensive scraping of entire websites
3. **Sitemap Collection**: Discover and scrape URLs from sitemaps
4. **Estonian Government**: Specialized scraper for Estonian public sector sites
5. **API Files**: Process files from API endpoints
6. **Uploaded Files**: Process manually uploaded files

### Content Processing

- **Multi-format Support**: HTML, documents, images, and other file types
- **Metadata Generation**: Automatic extraction of titles, content type, and timestamps
- **Content Hashing**: SHA1 hashing for duplicate detection
- **Text Extraction**: Clean text extraction from HTML content using BeautifulSoup

## API Endpoints

### POST /specified-pages-scrapper-task
Trigger scraping of specific URLs.

**Request Body:**
```json
{
  "agency_id": "string",
  "source_id": "string", 
  "urls": [
    {
      "url": "https://example.com",
      "id": "string",
      "hash": "string"
    }
  ]
}
```

### POST /entire-source-scrapper-task
Trigger comprehensive website scraping.

**Request Body:**
```json
{
  "agency_id": "string",
  "source_id": "string"
}
```

### POST /sitemap-collect-scrapper-task
Trigger sitemap-based URL discovery and scraping.

**Request Body:**
```json
{
  "agency_id": "string",
  "source_id": "string",
  "url": "https://example.com/sitemap.xml"
}
```

### POST /eesti-scrapper-task
Trigger specialized Estonian government site scraping.

**Request Body:**
```json
{
  "agency_id": "string",
  "source_id": "string"
}
```

### POST /specified-api-files-scrapper-task
Trigger API file processing.

**Request Body:**
```json
{
  "agency_id": "string",
  "source_id": "string",
  "api_files": [
    {
      "id": "string",
      "hash": "string", 
      "externalId": "string"
    }
  ]
}
```

### POST /uploaded-file
Process uploaded files by converting them to scraping tasks.

**Request Body:**
```json
{
  "agency_id": "string",
  "source_id": "string",
  "download_files": [
    {
      "path": "string",
      "download_url": "https://example.com/file.pdf"
    }
  ],
  "urls": [
    {
      "url": null,
      "id": "string",
      "hash": "string",
      "path": "string"
    }
  ]
}
```

## Configuration

Service endpoints are read from the repo-root `constants.ini` (shared with Ruuter, CronManager and the cleaning service), not from environment variables. docker-compose mounts it at `/constants.ini` (because `./scrapper` is bind-mounted over `/app`); Helm mounts the `scrapper-config` ConfigMap at `/app/constants.ini`, rendered from the same file via the `charts/ckb/constants.ini` symlink. When running locally from the repo, the root `constants.ini` is picked up automatically. An environment variable with the same name overrides the file value.

- `CKB_RUUTER_INTERNAL`: Internal Ruuter base URL including the project path (e.g. `http://ruuter-internal:8089/ckb`)
- `CKB_EESTI_BASE_URL`: Base URL of the eesti.ee API used by the Eesti and specified-API-files spiders

## Environment Variables

- `SCRAPY_SETTINGS_MODULE`: Scrapy settings module (default: scrapper.settings)
- `CELERY_BROKER_URL`: Celery broker URL for task queue
- `CELERY_RESULT_BACKEND`: Celery result backend URL
- `S3_ENDPOINT_URL` (scrapper-celery): the object storage uploaded files are fetched from, same value as for file-processing. The scrapper only connects to public addresses; this host and port is the one exception, and only for uploaded files. If the storage is not public and this is not set, scraping uploaded files fails.
- `SCRAPPER_IGNORE_HTTPS_ERRORS` (scrapper-celery): `true` accepts invalid HTTPS certificates, for every site and for the object storage, but not for the eesti.ee API. Default `false`: such a page fails like any other page that cannot be loaded, and content from an earlier run is kept. Only for sites whose certificate cannot be fixed.
- `SCRAPPER_MAX_PAGES`, `SCRAPPER_MAX_CRAWL_HOURS`, `SCRAPPER_MAX_DEPTH`, `SCRAPPER_MAX_FILE_MB` (scrapper-celery): see [Limits](#limits).
- `SSL_CERT_FILE` (scrapper-celery): only needed if the object storage uses HTTPS with a certificate from a private CA. Path to that CA's certificate (PEM) in the container; it is used for uploaded files only. Mount the file with `scrapperCelery.extraVolumes` and `extraVolumeMounts` in Helm, or a volume in docker-compose, where the path is set as `SCRAPPER_CA_FILE` in `.env`.

## Outbound Requests

The scrapper only fetches from public addresses, see `scrapper/outbound.py`. A URL that is refused or cannot be resolved is logged on the source run page and the run continues with the next URL. Its file is marked as failed, or stays finished if it has content from an earlier run. After 20 pages of a site in a row that could not be loaded, whatever the reason, the remaining pages of that site are skipped. A run over an entire source ends after 20 such pages in a row. All browser traffic goes through a local proxy (`netguard/proxy.py`), so the scrapper needs direct internet access: `HTTP_PROXY` and similar variables are not used.

`robots.txt` is obeyed when a site is searched for pages (sitemap collection). It is not checked for pages an administrator listed, for uploaded files, or when stored pages are refreshed.

If part of a page (a script, a request or a frame) comes from a host with an invalid certificate, the source run page says so. Content stored by an earlier run is kept; a page without any is stored as it is. A page that always loads such a part is therefore not updated until the certificate is fixed.

## Limits

| Variable | Default | Applies to |
|---|---|---|
| `SCRAPPER_MAX_PAGES` | 5000 | Pages loaded in one sitemap collection run. `0`: no limit |
| `SCRAPPER_MAX_CRAWL_HOURS` | 12 | Length of one sitemap collection run. `0`: no limit |
| `SCRAPPER_MAX_DEPTH` | 50 | Links followed one after another from the start page, in sitemap collection. `0`: no limit |
| `SCRAPPER_MAX_FILE_MB` | 50 | Size of one page or file, for every site and for uploaded files, but not for the eesti.ee API. At least 1 |

A change takes effect when the scrapper-celery container is restarted. When a run reaches one of the first three limits, the source run page says so, and the pages found until then are kept. Pages nearest to the start page are loaded first. Every run starts from the start page again and also counts pages that are already stored, so a site with more pages than the limit needs a higher limit.

Links that `robots.txt` forbids do not count as pages. At most ten times as many links as `SCRAPPER_MAX_PAGES` are queued in one run, so that they do not fill the memory; with `0` there is no such limit. With an invalid value the worker does not start.

A file that is too large fails, and the run goes on with the next one. A browser connection that receives more than four times the file size, but at least 200 MB, is cut off. A page that loses a script, a request or a frame to that is treated like one with an invalid certificate in it (see [Outbound Requests](#outbound-requests)): the source run page says so and content from an earlier run is kept.

Not covered by these limits: a small compressed page can unpack to a very large one. Only a memory limit on the container helps against that.

## Tests

From the repo root (needs `playwright install chromium`):

```bash
uv run pytest -c scrapper/pytest.ini scrapper/tests
```

To run the service outside Docker, put the repo root on `PYTHONPATH` so that `netguard` is found.

## Dependencies

- **Scrapy 2.13.2**: Web scraping framework
- **FastAPI 0.115.12**: Modern web framework for API endpoints
- **Celery 5.5.3**: Distributed task queue for background processing
- **Playwright**: Browser automation for JavaScript-heavy sites
- **BeautifulSoup4**: HTML parsing and text extraction
- **Pydantic**: Data validation and settings management

## Running the Service

### Development

```bash
# Install dependencies
pip install -r requirements.txt

# Start the FastAPI server
uvicorn api.app:app --host 0.0.0.0 --port 8000 --reload

# Start Celery worker (in separate terminal)
celery -A worker.tasks worker --loglevel=info
```

### Docker

```bash
# Build the image
docker build -t scrapper .

# Run the container
docker run -p 8000:8000 \
  -v "$(pwd)/constants.ini:/app/constants.ini:ro" \
  -e CELERY_BROKER_URL="redis://redis:6379/0" \
  scrapper
```

### Individual Scrapers

The service also provides standalone scripts for running specific scrapers:

```bash
python run_eesti_scrapper.py
python run_entire_source_scrapper.py  
python run_sitemap_collect_scrapper.py
python run_specified_api_files_scrapper.py
python run_specified_links_scrapper.py
python run_uploaded_file.py
```

## Integration

The scrapper integrates with:
- **Ruuter Internal**: For database operations and status updates
- **File Processing**: For file storage and metadata management
- **Cleaning Service**: For post-processing scraped content
- **Scheduler**: For automated periodic scraping

## Error Handling

- Comprehensive error logging to database via `source_run_page` table
- Automatic retry mechanisms for failed requests
- Graceful handling of different HTTP status codes
- Source stopping detection to halt scraping when requested

## Data Flow

1. API receives scraping task request
2. Task is queued via Celery for background processing
3. Appropriate spider is selected based on task type
4. Spider scrapes content using Playwright/Scrapy
5. Content is processed and metadata extracted
6. Data is stored via Ruuter Internal API calls
7. Status updates are logged to database

## Configuration

Key configuration options in `scrapper/settings.py`:
- User agent rotation
- Request delays and concurrency limits
- Download timeouts
- Pipeline configurations
- Database connection settings