import csv
import gzip
import logging
from datetime import datetime

from app import ckb_ruuter
from app.config import settings
from app.models import ExportTask

logger = logging.getLogger(__name__)

# One Resql list/delete query pair per table under DSL/Resql/ckb/*/export/.
EXPORT_TABLES = (
    "agency",
    "source",
    "source_file",
    "source_run_page",
    "source_run_report",
)


def get_export_tasks() -> list[ExportTask]:
    return [ExportTask(name=table) for table in EXPORT_TABLES]


def perform_export(export_task: ExportTask) -> None:
    export_boundary = datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
    export_boundary_str = export_boundary.strftime("%Y_%m_%d-%I_%M_%S_%p")
    export_path = (
        settings.export_path / f"{export_task.name}-{export_boundary_str}.csv.gz"
    )
    str_path = export_path.as_posix()
    with gzip.open(str_path, "wt", newline="", encoding="utf-8") as export_file:
        writer = None
        after_id = ckb_ruuter.NIL_UUID
        while True:
            rows = ckb_ruuter.get_old_versions(
                export_task.name, export_boundary, after_id, settings.export_page_size
            )
            if not rows:
                break
            if writer is None:
                writer = csv.DictWriter(export_file, fieldnames=list(rows[0].keys()))
                writer.writeheader()
            writer.writerows(rows)
            after_id = rows[-1]["id"]
    ckb_ruuter.delete_old_versions(export_task.name, export_boundary)


def perform_exports() -> None:
    logger.info("Starting export...")
    exports = get_export_tasks()
    for export in exports:
        logger.info(f"Exporting {export.name}")
        perform_export(export)
        logger.info(f"Finished exporting {export.name}")
