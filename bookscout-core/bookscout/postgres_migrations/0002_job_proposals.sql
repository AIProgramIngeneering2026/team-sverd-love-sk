CREATE TABLE job_proposals (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL UNIQUE REFERENCES jobs(id) ON DELETE CASCADE,
    proposal_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    choice TEXT CHECK (choice IN ('accept', 'reject')),
    comment TEXT,
    decided_at TEXT,
    CHECK (
        (choice IS NULL AND comment IS NULL AND decided_at IS NULL)
        OR (choice IS NOT NULL AND comment IS NOT NULL AND length(trim(comment)) > 0
            AND decided_at IS NOT NULL)
    )
);
