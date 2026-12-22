-- migrate_v19_race_safe_sync.sql
-- V18.1 Surgical Production Fix:
--   1. Race-safe monotonic Telegram message IDs & last_inbound_at on lead_conversations
--   2. Purge phantom DRY_RUN ai_copilot rows written with telegram_msg_id IS NULL
--   3. Backfill monotonic message IDs & true sender from real Telegram rows
-- Strictly idempotent, UTF-8 without BOM

ALTER TABLE lead_conversations
    ADD COLUMN IF NOT EXISTS last_inbound_message_id BIGINT;

ALTER TABLE lead_conversations
    ADD COLUMN IF NOT EXISTS last_outbound_message_id BIGINT;

ALTER TABLE lead_conversations
    ADD COLUMN IF NOT EXISTS last_inbound_at TIMESTAMPTZ;

DELETE FROM conversation_messages
WHERE sender_role = 'ai_copilot'
  AND telegram_msg_id IS NULL;

UPDATE lead_conversations lc
SET
    last_inbound_message_id = sub.max_in_id,
    last_outbound_message_id = sub.max_out_id,
    last_inbound_at = COALESCE(sub.max_in_at, lc.last_inbound_at),
    last_outbound_at = COALESCE(sub.max_out_at, lc.last_outbound_at),
    last_message_sender = CASE
        WHEN COALESCE(sub.max_in_id, 0) > COALESCE(sub.max_out_id, 0) THEN 'inbound'
        WHEN COALESCE(sub.max_out_id, 0) > COALESCE(sub.max_in_id, 0) THEN 'outbound'
        ELSE lc.last_message_sender
    END
FROM (
    SELECT
        conversation_id,
        MAX(telegram_msg_id) FILTER (WHERE sender_role = 'lead') AS max_in_id,
        MAX(telegram_msg_id) FILTER (WHERE sender_role != 'lead') AS max_out_id,
        MAX(created_at) FILTER (WHERE sender_role = 'lead') AS max_in_at,
        MAX(created_at) FILTER (WHERE sender_role != 'lead') AS max_out_at
    FROM conversation_messages
    WHERE telegram_msg_id IS NOT NULL
    GROUP BY conversation_id
) sub
WHERE lc.id = sub.conversation_id;
