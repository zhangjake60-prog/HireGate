PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    origin_source TEXT NOT NULL,
    job_key TEXT NOT NULL CHECK (length(job_key)>0),
    source_job_id TEXT,
    url TEXT NOT NULL,
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    location TEXT NOT NULL,
    salary TEXT NOT NULL DEFAULT '',
    application_status TEXT NOT NULL DEFAULT '',
    hr_feedback TEXT NOT NULL DEFAULT '',
    jd_text TEXT NOT NULL,
    jd_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN
        ('pending_content','evaluating','pending_approval','approved','rejected')),
    active_evaluation_id TEXT REFERENCES evaluations(evaluation_id),
    decision_round INTEGER NOT NULL DEFAULT 0 CHECK (decision_round>=0),
    UNIQUE (owner_id, origin_source, job_key)
);

CREATE TABLE IF NOT EXISTS inbound_messages (
    env TEXT NOT NULL,
    tenant TEXT NOT NULL,
    channel TEXT NOT NULL,
    message_id TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs,
    received_at REAL NOT NULL,
    PRIMARY KEY (env, tenant, channel, message_id)
);

CREATE TABLE IF NOT EXISTS evaluations (
    evaluation_id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs,
    jd_hash TEXT NOT NULL,
    profile_version TEXT NOT NULL,
    eval_config_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running','completed','superseded')),
    lease_until REAL,
    attempt_no INTEGER NOT NULL CHECK (attempt_no>0),
    result TEXT,
    eval_status TEXT,
    track_a_score INTEGER,
    track_a_decision TEXT,
    track_b_score INTEGER,
    track_b_decision TEXT,
    matched_evidence_ids TEXT NOT NULL DEFAULT '[]',
    tech_error_reason TEXT,
    UNIQUE (owner_id, job_id, jd_hash, profile_version, eval_config_version)
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs,
    evaluation_id TEXT NOT NULL REFERENCES evaluations,
    decision_round INTEGER NOT NULL CHECK (decision_round>0),
    status TEXT NOT NULL CHECK (status IN ('pending','frozen','approved','rejected')),
    expires_at REAL NOT NULL,
    UNIQUE (job_id, decision_round)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending ON approvals(job_id) WHERE status='pending';

CREATE TABLE IF NOT EXISTS decision_audit (
    approval_id TEXT PRIMARY KEY NOT NULL REFERENCES approvals,
    decision_round INTEGER NOT NULL,
    open_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    decided_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS budget (
    owner_id TEXT PRIMARY KEY NOT NULL,
    balance INTEGER NOT NULL CHECK (balance>=0)
);

CREATE TABLE IF NOT EXISTS step_executions (
    evaluation_id TEXT NOT NULL REFERENCES evaluations,
    attempt_no INTEGER NOT NULL,
    step_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('RESERVED','UNKNOWN','SETTLED','LATE')),
    reserved INTEGER NOT NULL DEFAULT 0 CHECK (reserved>=0),
    actual_cost INTEGER CHECK (actual_cost BETWEEN 0 AND reserved),
    workflow_run_id TEXT,
    result TEXT,
    PRIMARY KEY (evaluation_id, attempt_no, step_key)
);

CREATE TABLE IF NOT EXISTS outbox (
    approval_id TEXT NOT NULL REFERENCES approvals,
    kind TEXT NOT NULL CHECK (kind IN ('card','write_table')),
    uuid TEXT UNIQUE,
    client_token TEXT UNIQUE,
    recipient TEXT,
    status TEXT NOT NULL CHECK (status IN ('QUEUED','SENDING','SENT','UNKNOWN','FAILED','CANCELLED')),
    started_at REAL,
    remote_id TEXT,
    PRIMARY KEY (approval_id, kind),
    CHECK ((kind='card' AND uuid IS NOT NULL AND recipient IS NOT NULL) OR
           (kind='write_table' AND client_token IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS outgoing ON outbox(kind, status);

-- Each edit has its own idempotency token. The original creation receipt is immutable.
CREATE TABLE IF NOT EXISTS table_sync_queue (
    client_token TEXT PRIMARY KEY NOT NULL,
    approval_id TEXT NOT NULL REFERENCES approvals,
    record_id TEXT NOT NULL CHECK (length(trim(record_id))>0),
    application_status TEXT NOT NULL,
    hr_feedback TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('QUEUED','SENDING','SENT','FAILED','UNKNOWN')),
    started_at REAL
);
CREATE INDEX IF NOT EXISTS table_sync_status ON table_sync_queue(status, record_id);
