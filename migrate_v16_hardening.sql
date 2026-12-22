-- migrate_v16_hardening.sql
-- V2.5 Hardening: idempotency key for scheduled outbox + scoped/expiring instructions
-- Strictly idempotent, UTF-8 without BOM

ALTER TABLE copilot_scheduled_sends
    ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(128);

CREATE UNIQUE INDEX IF NOT EXISTS idx_copilot_sched_idempotency
    ON copilot_scheduled_sends (idempotency_key)
    WHERE idempotency_key IS NOT NULL;

ALTER TABLE ai_reply_feedback
    ADD COLUMN IF NOT EXISTS instruction_scope VARCHAR(32) NOT NULL DEFAULT 'global_policy';

ALTER TABLE ai_reply_feedback
    ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP;
