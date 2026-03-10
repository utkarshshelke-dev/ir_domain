-- Run both in PostgreSQL (grid_os_poc → public schema)

-- TABLE 1: Live session buffer (deleted after session ends)
CREATE TABLE IF NOT EXISTS ir_active_sessions (
    user_id         UUID        PRIMARY KEY,
    session_id      TEXT        NOT NULL,
    status          TEXT        NOT NULL DEFAULT 'open',
    started_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    turn_number     INT         NOT NULL DEFAULT 0,
    chat_history    JSONB       NOT NULL DEFAULT '[]',
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ir_sessions_started_at ON ir_active_sessions (started_at);
CREATE INDEX IF NOT EXISTS idx_ir_sessions_status     ON ir_active_sessions (status);


-- TABLE 2: Permanent chat history archive (never deleted)
CREATE TABLE IF NOT EXISTS ir_session_history (
    session_id      TEXT        NOT NULL,
    user_id         UUID        NOT NULL,
    started_at      TIMESTAMPTZ,
    ended_at        TIMESTAMPTZ,
    end_reason      TEXT,
    turns           JSONB       NOT NULL DEFAULT '[]',
    final_status    TEXT,
    inserted_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ir_history_user_id    ON ir_session_history (user_id);
CREATE INDEX IF NOT EXISTS idx_ir_history_started_at ON ir_session_history (started_at);

ALTER TABLE ir_session_history 
ADD CONSTRAINT uq_ir_history_session_id UNIQUE (session_id);