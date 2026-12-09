/*
declaration:
  version: 0.1
  description: "Delete old source_run_report row versions updated before the export boundary, for data-export"
  method: post
  accepts: json
  returns: json
  namespace: export
  allowlist:
    body:
      - field: export_boundary
        type: string
        description: "ISO-8601 timestamp the export used"
  response:
    fields:
      - field: id
        type: string
        description: "Row id that was deleted"
*/
DELETE FROM monitoring.source_run_report
WHERE (base_id, updated_at) NOT IN (
    SELECT base_id, max(updated_at)
    FROM monitoring.source_run_report
    GROUP BY base_id
) AND updated_at < :export_boundary::TIMESTAMP WITH TIME ZONE
RETURNING id;
