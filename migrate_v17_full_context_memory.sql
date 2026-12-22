-- migrate_v17_full_context_memory.sql
-- Zero-Amnesia Native Multi-Turn Chat Memory:
--   1. history_synced_at flag on lead_conversations (prevents redundant Telegram backfills)
--   2. deal_facts JSONB on lead_conversations (structured facts folded from overflow turns)
--   3. Deduplicate & add unique index on conversation_messages(conversation_id, telegram_msg_id)
-- Strictly idempotent, UTF-8 without BOM

ALTER TABLE lead_conversations
    ADD COLUMN IF NOT EXISTS history_synced_at TIMESTAMP;

ALTER TABLE lead_conversations
    ADD COLUMN IF NOT EXISTS deal_facts JSONB NOT NULL DEFAULT '{}'::jsonb;

DELETE FROM conversation_messages cm1
USING conversation_messages cm2
WHERE cm1.telegram_msg_id IS NOT NULL
  AND cm1.conversation_id = cm2.conversation_id
  AND cm1.telegram_msg_id = cm2.telegram_msg_id
  AND cm1.id > cm2.id;

CREATE UNIQUE INDEX IF NOT EXISTS uq_conv_msgs_conv_tg_id
    ON conversation_messages (conversation_id, telegram_msg_id)
    WHERE telegram_msg_id IS NOT NULL;
