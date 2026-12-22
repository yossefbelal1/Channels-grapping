ALTER TABLE lead_conversations
    ADD COLUMN IF NOT EXISTS inherited_lead_id UUID REFERENCES leads(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS referred_from_conv_id INTEGER REFERENCES lead_conversations(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_lead_conversations_inherited_lead
    ON lead_conversations (inherited_lead_id) WHERE inherited_lead_id IS NOT NULL;

ALTER TABLE ai_reply_feedback
    ADD COLUMN IF NOT EXISTS referral_payload JSONB;
