-- migrate_v18_outreach_sync.sql
-- Sync Outreach Engine (Message 2) + AI Sales Copilot chronological awareness
-- Strictly idempotent, UTF-8 without BOM

ALTER TABLE lead_conversations
    ADD COLUMN IF NOT EXISTS last_message_sender VARCHAR(16);

ALTER TABLE lead_conversations
    ADD COLUMN IF NOT EXISTS last_outbound_at TIMESTAMP;

ALTER TABLE lead_conversations
    ADD COLUMN IF NOT EXISTS followup_count INTEGER NOT NULL DEFAULT 0;
