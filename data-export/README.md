# Data Export Service

A FastAPI service that exports data from the Common Knowledge Base database to compressed CSV files. The service supports both bulk exports and individual task exports with automatic data archival and cleanup.

## Overview

The data export service is responsible for:
- Exporting database records to compressed CSV files
- Managing data retention and cleanup
- Providing both manual and automated export capabilities
- Archiving exported data with timestamp-based naming
- Supporting multiple export tasks for different data types

## Architecture

```
data-export/
├── app/                  # FastAPI application
│   ├── main.py          # API endpoints and FastAPI app
│   ├── dsl.py           # Export logic and task management
│   ├── ckb_ruuter.py    # Ruuter-internal calls (no direct DB access)
│   ├── models.py        # Pydantic models
│   ├── config.py        # Configuration settings
│   └── __init__.py
├── debug.py             # Debug utilities
├── requirements.txt     # Python dependencies
└── Dockerfile          # Container configuration
```

## Features

### Export Capabilities

1. **Bulk Export**: Export all configured data types in a single operation
2. **Selective Export**: Export specific data types individually
3. **Compressed Output**: All exports are gzip-compressed for efficient storage
4. **Timestamped Files**: Automatic file naming with export timestamps
5. **Data Cleanup**: Automatic deletion of exported records from database

### Export Tasks

Export tasks (one per table):
- **Agency**: Export agency data and metadata
- **Source**: Export source configuration and status
- **Source File**: Export file metadata and processing status
- **Source Run Page**: Export scraping execution logs
- **Source Run Report**: Export detailed processing reports

## API Endpoints

### POST /exports
Trigger export of all configured data types.

**Response:**
```json
{
  "status": "Ok"
}
```

### GET /exports
List all available export tasks.

**Response:**
```json
[
  {
    "name": "agency"
  }
]
```

### GET /exports/{task_name}
Get details for a specific export task.

**Response:**
```json
{
  "name": "agency"
}
```

### POST /exports/{task_name}
Trigger export for a specific data type.

**Response:**
```json
{
  "status": "Ok"
}
```

## Data Models

### ExportTask
```python
{
  "name": "str"            # Task name (table name)
}
```

### OkResponse
```python
{
  "status": "str"          # Status message (default: "Ok")
}
```

## Environment Variables

- `CKB_RUUTER_INTERNAL`: Ruuter-internal URL, read from `constants.ini`
- `EXPORT_PATH`: Path for generated export files (default: /exported-data)

## Dependencies

- **FastAPI 0.115.12**: Web framework for API endpoints
- **requests 2.32.4**: HTTP calls to Ruuter-internal
- **Pydantic Settings 2.9.1**: Configuration management

## Export Process

1. **Data Export**: Reads old row versions page by page via Ruuter-internal `GET /export/old-versions` (Resql `export/list_old_<table>_versions`) and writes them as CSV
2. **Compression**: Applies gzip compression to reduce file size
3. **File Naming**: Generates timestamped filenames (e.g., `agency-2025_01_01-12_00_00_AM.csv.gz`)
4. **Data Cleanup**: Removes exported records via Ruuter-internal `POST /export/delete-old-versions` (Resql `export/delete_old_<table>_versions`)

## File Structure

Each export task has two Resql queries, called through Ruuter-internal:
- `DSL/Resql/ckb/GET/export/list_old_<table>_versions.sql`: old row versions to export
- `DSL/Resql/ckb/POST/export/delete_old_<table>_versions.sql`: removes exported records

The Ruuter-internal flows are `DSL/Ruuter.internal/ckb/GET/export/old-versions.yml` and `DSL/Ruuter.internal/ckb/POST/export/delete-old-versions.yml`.

## Running the Service

### Development

```bash
# Install dependencies
pip install -r requirements.txt

# Start the FastAPI server
uvicorn app.main:app --host 0.0.0.0 --port 8002 --reload
```

### Docker

```bash
# Build the image
docker build -t data-export .

# Run the container
docker run -p 8002:8002 \
  -v ./constants.ini:/app/constants.ini:ro \
  -v /exported-data:/exported-data \
  data-export
```

## Integration

The data export service integrates with:
- **Ruuter-internal**: All database reads and deletes, via Resql (no direct database connection)
- **Scheduler**: Automated periodic exports via cron jobs
- **File System**: Local storage for export file generation
- **Monitoring**: Logging for export tracking and debugging

## Export Scheduling

Exports can be scheduled using:
- **Manual Triggers**: Direct API calls for immediate exports
- **Cron Jobs**: Automated periodic exports (configured externally)
- **Pipeline Integration**: Triggered as part of data processing workflows

## Monitoring

- **Logging**: Comprehensive logging of export operations
- **Error Handling**: Graceful handling of database and file system errors
- **Status Tracking**: API endpoints for monitoring export task status
- **File Management**: Automatic cleanup and organization of export files