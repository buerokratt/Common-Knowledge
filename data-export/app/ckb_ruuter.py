"""data-export reaches CKB's database only through Ruuter-internal (#494).

  GET  /export/old-versions         -> Resql export/list_old_<table>_versions
  POST /export/delete-old-versions  -> Resql export/delete_old_<table>_versions

A flow answers 200 {"response": [rows]} on success; anything else raises.
"""

from datetime import datetime
from typing import Any

import requests

from app.config import settings

# Exclusive lower bound for the first page: every UUID is above it.
NIL_UUID = "00000000-0000-0000-0000-000000000000"


class CkbRuuterError(RuntimeError):
    pass


def _headers() -> dict[str, str]:
    """This service's key for Ruuter-internal, or nothing if none is set."""
    key = settings.data_export_service_key.get_secret_value()
    return {"x-ruuter-service-key": key} if key else {}


def _rows(response: requests.Response, describe: str) -> list[dict[str, Any]]:
    if response.status_code != 200:
        raise CkbRuuterError(f"{describe}: HTTP {response.status_code}")
    body = response.json()
    rows = body.get("response") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        raise CkbRuuterError(f"{describe}: response is not a list of rows")
    return rows


def get_old_versions(
    table: str, export_boundary: datetime, after_id: str, page_size: int
) -> list[dict[str, Any]]:
    response = requests.get(
        f"{settings.ckb_ruuter_internal}/export/old-versions",
        params={
            "table": table,
            "exportBoundary": export_boundary.isoformat(),
            "afterId": after_id,
            "pageSize": page_size,
        },
        headers=_headers(),
        timeout=settings.ckb_request_timeout,
    )
    return _rows(response, f"list old {table} versions")


def delete_old_versions(table: str, export_boundary: datetime) -> None:
    response = requests.post(
        f"{settings.ckb_ruuter_internal}/export/delete-old-versions",
        json={"table": table, "exportBoundary": export_boundary.isoformat()},
        headers=_headers(),
        timeout=settings.ckb_request_timeout,
    )
    _rows(response, f"delete old {table} versions")
