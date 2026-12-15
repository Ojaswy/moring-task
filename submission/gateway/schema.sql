-- Applied at every startup. Every statement is safe to run twice.

CREATE TABLE IF NOT EXISTS tools (
    name         text PRIMARY KEY,
    url          text NOT NULL,
    input_schema jsonb NOT NULL,
    timeout_ms   int CHECK (timeout_ms > 0),         -- NULL: use TOOL_TIMEOUT_MS
    filters      jsonb,                              -- NULL: the default filters (filters.DEFAULTS)
    risk         text NOT NULL DEFAULT 'read'        -- destructive: each call waits for a person's approval
                 CHECK (risk IN ('read', 'write', 'destructive')),
    credential_enc bytea                             -- a Fernet token (credentials.py); NULL: no Authorization header
);

CREATE TABLE IF NOT EXISTS permissions (
    agent_id text NOT NULL,
    tool     text NOT NULL REFERENCES tools (name) ON DELETE CASCADE,
    PRIMARY KEY (agent_id, tool)
);

-- One row per admitted call. It is also the rate-limit log and the retry queue.
CREATE TABLE IF NOT EXISTS calls (
    id              uuid PRIMARY KEY,
    agent_id        text NOT NULL,
    tool            text NOT NULL REFERENCES tools (name),
    idem_key        text NOT NULL,
    request_hash    text NOT NULL,                    -- sha256 of tool + input: same key, other input -> 422
    input           jsonb NOT NULL,
    state           text NOT NULL CHECK (state IN ('pending_approval', 'pending', 'running', 'succeeded', 'failed',
                                                   'rejected')),
    attempts        int NOT NULL DEFAULT 0,           -- HTTP requests actually sent to the tool
    lease_until     timestamptz,                      -- while running; once past, the gateway died
    next_attempt_at timestamptz,                      -- while pending between retries
    approval_expires_at timestamptz,                  -- while pending_approval; once past, the call is rejected
    response_status int,                              -- the final reply, stored as sent,
    response        text,                             -- so every replay matches byte for byte
    filter_actions  jsonb NOT NULL DEFAULT '[]',      -- what the filters flagged or changed, for audit and warnings
    created_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at     timestamptz,
    UNIQUE (agent_id, idem_key)
);
CREATE INDEX IF NOT EXISTS calls_rate_window ON calls (agent_id, tool, created_at);
CREATE INDEX IF NOT EXISTS calls_unfinished ON calls (state) WHERE state IN ('pending', 'running', 'pending_approval');

-- Append-only and HMAC-chained. Only text and bigint, so stored values re-hash byte for byte.
CREATE TABLE IF NOT EXISTS audit (
    seq      bigint PRIMARY KEY,                      -- no gaps: a gap means a deleted record
    ts_us    bigint NOT NULL,
    event    text NOT NULL,
    agent_id text NOT NULL,
    tool     text NOT NULL,
    call_id  text,
    body     text NOT NULL,                           -- canonical JSON
    prev_mac text NOT NULL UNIQUE,                    -- two records can never claim the same predecessor
    mac      text NOT NULL
);
-- For GET /audit filters; seq in the key lets an agent's or tool's next page start right at the cursor.
CREATE INDEX IF NOT EXISTS audit_by_agent ON audit (agent_id, seq);
CREATE INDEX IF NOT EXISTS audit_by_tool ON audit (tool, seq);
CREATE INDEX IF NOT EXISTS audit_by_time ON audit (ts_us);

-- The chain's signed tip. Catches deletion of the newest records.
CREATE TABLE IF NOT EXISTS audit_head (
    id  int PRIMARY KEY CHECK (id = 1),
    seq bigint NOT NULL,
    mac text NOT NULL,
    sig text NOT NULL
);

-- The last record a full verify passed. Fast verify starts here. Its own table, so writing it never
-- waits on the audit_head lock that every append takes.
CREATE TABLE IF NOT EXISTS audit_checkpoint (
    id  int PRIMARY KEY CHECK (id = 1),
    seq bigint NOT NULL,
    mac text NOT NULL,
    sig text NOT NULL
);
