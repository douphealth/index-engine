-- Cleanups that were proposed before migration 0007 added owner_only all read 0 ("anyone may apply it") until the
-- engine's next full run uploads them again. Meanwhile Today and the Approvals badge leave owner-only cleanups out as
-- if Autonomous mode would apply them, /api/status reports cleanups_owner_only = 0, and the Autonomous work list fills
-- with proposals the engine then refuses. Mark them from their section headings, with the same words as
-- engine/cleanup.py OWNER_ONLY and public/guide.js (SIG-7, BE-3). LIKE is case-insensitive for these ASCII words.
UPDATE cleanup_proposals SET owner_only = 1
WHERE owner_only = 0
  AND json_valid(sections)
  AND EXISTS (
    SELECT 1 FROM (
      SELECT CASE WHEN s.type = 'object' THEN COALESCE(json_extract(s.value, '$.heading'), '')
                  ELSE COALESCE(CAST(s.value AS TEXT), '') END AS heading
      FROM json_each(cleanup_proposals.sections) AS s
    ) AS h
    WHERE h.heading LIKE '%source%' OR h.heading LIKE '%reference%' OR h.heading LIKE '%resource%'
       OR h.heading LIKE '%further reading%' OR h.heading LIKE '%citation%' OR h.heading LIKE '%disclos%'
       OR h.heading LIKE '%disclaim%' OR h.heading LIKE '%safe%' OR h.heading LIKE '%warning%'
       OR h.heading LIKE '%caution%' OR h.heading LIKE '%medical%' OR h.heading LIKE '%legal%'
       OR h.heading LIKE '%affiliate%' OR h.heading LIKE '%checklist%' OR h.heading LIKE '%responsib%'
       OR h.heading LIKE '%grounded%' OR h.heading LIKE '%prove%'
  );
