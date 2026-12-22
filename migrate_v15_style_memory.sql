-- migrate_v15_style_memory.sql
-- AI Sales Copilot V2: Situational Style-RAG memory table (PostgreSQL 15 Alpine compatible).
-- Stores L2-normalized 768-dim gemini-embedding-001 vectors in REAL[] (pure-Python cosine cache in RAM).

CREATE TABLE IF NOT EXISTS copilot_style_memory (
    id BIGSERIAL PRIMARY KEY,
    episode_hash TEXT UNIQUE NOT NULL,
    source TEXT NOT NULL DEFAULT 'mined_chat',          -- mined_chat | owner_edit | taught_manual
    intent_tag TEXT NOT NULL DEFAULT 'GENERAL_NEGOTIATION',
    language TEXT NOT NULL DEFAULT 'ar_eg',
    channel_quality_hint TEXT,
    client_turn_context TEXT NOT NULL,
    tamer_reply TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'WON_TRIAL',          -- WON_PAID | WON_TRIAL | OWNER_GOLD
    why_it_worked TEXT,
    outcome_weight DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    is_multi_bubble BOOLEAN NOT NULL DEFAULT FALSE,
    embedding REAL[] NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_style_memory_lang_weight
    ON copilot_style_memory (language, outcome_weight DESC);

CREATE INDEX IF NOT EXISTS idx_style_memory_intent
    ON copilot_style_memory (intent_tag);
