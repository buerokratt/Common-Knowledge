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
      - field: deleted
        type: number
        description: "Number of rows deleted"
*/
-- Returns one row with the count, not every deleted id, so the response
-- stays small through Ruuter however large the backlog is.
WITH deleted AS (
    DELETE FROM monitoring.source_run_report
    WHERE (base_id, updated_at) NOT IN (
        SELECT base_id, max(updated_at)
        FROM monitoring.source_run_report
        GROUP BY base_id
    ) AND updated_at < :export_boundary::TIMESTAMP WITH TIME ZONE
    RETURNING 1
)
SELECT count(*) AS deleted FROM deleted;
