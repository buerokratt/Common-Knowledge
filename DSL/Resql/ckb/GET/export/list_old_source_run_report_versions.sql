/*
declaration:
  version: 0.1
  description: "One page of old source_run_report row versions updated before the export boundary, for data-export"
  method: get
  namespace: export
  returns: json
  allowlist:
    query:
      - field: export_boundary
        type: string
        description: "ISO-8601 timestamp; only versions updated before it are listed"
      - field: after_id
        type: string
        description: "Exclusive lower bound for the row id; the nil UUID for the first page"
      - field: page_size
        type: number
        description: "Maximum rows per page"
  response:
    fields:
      - field: id
        type: string
        description: "Row id; every other column of monitoring.source_run_report is returned as is"
*/
SELECT *
FROM monitoring.source_run_report
WHERE (base_id, updated_at) NOT IN (
    SELECT base_id, max(updated_at)
    FROM monitoring.source_run_report
    GROUP BY base_id
) AND updated_at < :export_boundary::TIMESTAMP WITH TIME ZONE
  AND id > :after_id::UUID
ORDER BY id
LIMIT :page_size::INTEGER;
