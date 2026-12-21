# AI Sales Copilot & Self-Learning Negotiation Agent — Design Specification

**Date:** 2026-12-21  
**Project:** LeadHunter CRM (`Channels-grapping`)  
**Target Account:** Tamer's Telegram Premium account (`user_session`, running inside `worker_validator`)  
**Status:** Draft — Pending User Approval

---

## 1. Intent & Why

LeadHunter CRM currently runs a two-step outbound funnel on `user_session`:
1. **Message #1 (Cold Outreach):** Short greeting (`السلام عليكم` with natural variations) to verified Arabic Forex channel owners (`campaign_logs`).
2. **Message #2 (`AutoReplyEngine` in `app/outreach/auto_reply.py`):** One-shot static reply offering Ad Management / Cross-Promotion Exchange + Free Trial + 4 growth proof screenshots (`proof_1..4`).

After Message #2, `AutoReplyEngine` stops (`auto_reply_sent = TRUE`), leaving every follow-up negotiation, objection, trial setup, pricing discussion, payment request, and admin onboarding to Tamer manually.

**Goal:** Build a lightweight, account-safe, **Self-Learning AI Sales Copilot** that:
- Takes over post-Message #2 conversations with outreach leads (`campaign_logs` ONLY).
- Learns Tamer's exact Egyptian/Arabic sales voice, premium positioning, and Win-Win persuasion philosophy from historical `campaign_logs` conversations + Tamer's canned messages + live feedback corrections.
- Starts in **Interactive Copilot Mode** via a **Private Telegram Control Bot** (with audible notifications and inline buttons), presenting **3 distinct concise reply options + a brief sales-coaching tip** for each lead turn, and learning continuously from every choice or correction.
- Enforces strict **Telegram anti-ban safety** (single-chat serialized outbox queue, realistic human pacing, voice-note transcription via Telegram Premium) and **zero-hallucination financial/pricing guardrails** (hardcoded Binance payment details & strict price floor).
- Unlocks gradual, stage-scoped **Autopilot Mode** only after Tamer's acceptance rate proves style fidelity.

---

## 2. Goals, Non-Goals & Anti-Goals

### Goals
- **Ultra-low token cost:** Use `gemini-helium` (`thinking_level="low"` default, `"medium"` only for price/trust objections, `"minimal"` or `gemini-3.5-flash-lite` for routing/classification) with strict `max_output_tokens`, single-call structured JSON output for all 3 options + tip, and Implicit Context Caching.
- **Voice note comprehension:** Transcribe incoming voice notes using Telegram Premium's native `functions.messages.TranscribeAudioRequest` first (zero tokens, zero VPS RAM), falling back to Gemini native multimodal audio input on the `.ogg` file if Telegram transcription fails or times out.
- **Self-learning loop:** Every Send / Edit-Correct / Reject action in the Control Bot writes a structured preference record to PostgreSQL (`ai_reply_feedback`). Recent edited corrections are dynamically injected into future prompts as highest-priority few-shot guidance, and periodic style distillation updates `persona_style_guide.md`.
- **Single-lane account safety:** All outbound actions on `user_session` (cold DMs, Message #2, Copilot replies) share a **Global Serialized Dispatch Mutex** so the account never types or sends in two chats concurrently.
- **Zero VPS RAM bloat:** No local vector database, no local Whisper, no local embedding model. Target runtime memory overhead: **< 25 MB RAM** inside `worker_validator`.

### Non-Goals
- Do NOT automate cold outreach initiation (existing `campaign_dispatcher_loop` owns Message #1; existing `AutoReplyEngine` owns Message #2).
- Do NOT verify on-chain Binance deposits automatically — alert Tamer immediately on receipt screenshot / payment claim so he verifies funds manually in Binance.
- Do NOT fine-tune a custom model in Phase 1 (revisit only if curated persona + dynamic correction injection fails to reach >90% unedited approval rate).

### Anti-Goals (Failure Conditions Even If Technically Working)
- **Touching personal chats:** Reading or replying to ANY Telegram user not linked to `campaign_logs` (`status = 'sent'`).
- **Hallucinating Binance addresses or prices:** Letting the LLM generate wallet addresses, payment IDs, or discounts below Tamer's configured floor.
- **Triggering Telegram Spam/Flood limits:** Parallel multi-chat replies, instant sub-second bot-like responses, replying to every single burst message separately, or continuing to reply after Tamer intervenes manually.
- **Long robotic essays:** Sending paragraphs instead of Tamer's short, natural 1–3 line Egyptian/Arabic messages.

---

## 3. Hard Constraints

- **VPS Hardware:** Shared 2 vCPU / 3.73 GiB RAM VPS (~1.6 GB available alongside AutoTele Prod, AutoTele Staging, and LeadHunter). All AI inference runs remotely via Gemini API (`google-genai` SDK / HTTP).
- **Single Telethon Session Lock:** `user_session.session` is locked by `worker_validator`. Both live Copilot listening/sending AND the read-only historical chat miner MUST execute using the running `user_session` client (or an explicit controlled maintenance mode) — never opening a competing SQLite handle in parallel.
- **API Billing Reality:** Google AI Studio Free Tier supports both `gemini-helium` and `gemini-3.5-flash-lite` at `$0` upfront (no `$30` Cloud Prepay deposit required to start). Sensitive secrets (Binance wallet addresses, private keys, Tamer's personal info) are **never** sent in LLM prompts, keeping Free Tier safe during Copilot tuning. Paid Tier / Pro `$10/mo` credits can be activated seamlessly later by swapping `GEMINI_API_KEY`.
- **Strict Access Control on Control Bot:** The private Telegram Control Bot (created via `@BotFather`) MUST ignore 100% of updates/callbacks whose `from_user.id != TAMER_OWNER_TELEGRAM_ID`.

---

## 4. Approaches Considered & Selected

| Approach | Summary | Tradeoffs | Decision |
|---|---|---|---|
| **A. Pure Vector RAG** | Chunk all 566 chats into Chroma/pgvector; retrieve top-k chunks per reply. | Mixes outdated prices/noise into replies, weak at persona/dialect tone consistency, adds RAM/infra bloat to a 3.73 GB VPS. | Rejected |
| **B. Hybrid Curated Persona + Structured Playbook + Self-Learning Feedback Loop + State Machine** | Distill `persona_style_guide.md`, editable `sales_playbook.json` (offers/floor/red lines), and intent-tagged `golden_examples.json` + top recent Tamer corrections from `ai_reply_feedback`. Single structured JSON call to `gemini-helium`. | Maximum tone fidelity, ~0 extra VPS RAM, instant price/offer updates without retraining, 100% deterministic financial guardrails, learns directly from Tamer's edits. | **Selected** |
| **C. Supervised Fine-Tuning (SFT)** | Fine-tune a custom model on chat pairs. | Rigid when prices/packages change, higher setup/billing overhead, harder to audit and fix bad habits. | Deferred (only if Approach B < 90% acceptance) |

---

## 5. System Architecture (Clean Modular Design)

Following Clean Architecture & DDD boundaries (focused modules under `app/sales_copilot/` rather than bloating `validator.py` or `auto_reply.py`):

```text
Incoming DM on user_session (Telethon)
  │
  ├── [Scope Gate] Is sender in campaign_logs (status='sent' AND auto_reply_sent=TRUE)?
  │      └── No  ──► Ignore 100% (personal chats untouched; manual /enroll @user supported)
  │      └── Yes ──► Continue (applies to ALL 566+ historical & future leads)
  │
  ├── [Terminal-State & Pause Gate] Is conversation CLOSED_WON / DECLINED / paused_human?
  │      └── Yes ──► Record message silently, do NOT generate sales cards (unless manually /resume'd)
  │
  ├── [First-Seen Bootstrap (1-time per lead)]
  │      └── Fetch last 5 messages + chat pinned message via Telethon (rate-limited)
  │          and initialize compact rolling summary_notes (1-2 lines)
  │
  ├── [Human Takeover Watcher] Outgoing msg from Tamer NOT in copilot:self_sent_ids?
  │      └── Yes ──► Set mode='paused_human' + notify Control Bot with [▶️ إعادة تفعيل]
  │
  ├── [Voice / Media Intake]
  │      ├── Voice Note ──► Telethon TranscribeAudioRequest (Premium, free)
  │      │                    └── Fallback: Gemini multimodal audio on .ogg
  │      └── Photo / Forwarded Media ──► NEVER sent to Gemini Free Tier; relayed directly
  │                                       to Control Bot with caption + early receipt alert
  │
  ├── [Message Debouncer (15–25s silence window)]
  │      └── Batches consecutive burst messages into one turn; supersedes stale pending cards
  │
  ├── [Sales Copilot Brain (Gemini Helium — PII-Scrubbed Prompts)]
  │      Inputs (Ultra-Compact Token Budget):
  │        - System Persona + Playbook + Pinned Chat Message (if any)
  │        - Lead Channel Info (size, tier, VIP/Mgmt flags — handles scrubbed on Free Tier)
  │        - Rolling 1-2 line summary_notes + ONLY Last 5 Messages
  │        - Intent-matched Golden Examples (3–5) + Top Recent Tamer Corrections (3–5)
  │      Output (Strict JSON Schema, single API call):
  │        - detected_intent & suggested_stage (cannot self-confirm payment!)
  │        - updated_summary (1-2 line rolling memory update)
  │        - coach_tip (1-2 line Arabic sales psychology advice)
  │        - option_1 {text, action_tag} (Direct & Short)
  │        - option_2 {text, action_tag} (Trust / Win-Win Persuasive)
  │        - option_3 {text, action_tag} (Negotiation / Closing Action)
  │        Per-option action_tag: NONE | SEND_BINANCE_PAYMENT | REQUEST_ADMIN | ALERT_TAMER_PAYMENT | MARK_DECLINED
  │
  ├── [Action Hydrator & Price-Floor Guardrail]
  │      - Checks every option against structured sales_playbook.json price floor & forbidden raw wallets
  │      - Copilot Mode: attaches ⚠️ warning badge on card if any option looks suspect (never blind-sent)
  │      - On Send of an option with SEND_BINANCE_PAYMENT / REQUEST_ADMIN: appends/sends locked
  │        template from .env as a separate 2nd bubble (suppressed on Edit unless Tamer taps attach)
  │
  ├── [Interactive Copilot Mode (Phase 1 — 100% Human-Approved)]
  │      Send interactive card to Private Control Bot (audible alert)
  │      Buttons: [✅ إرسال 1] [✅ إرسال 2] [✅ إرسال 3]
  │               [✏️ تصحيح وتعليم] [❌ رفض] [✋ استلام يدوي]
  │      Stage-specific human-only gates (when applicable):
  │               [💰 تأكيد استلام الدفع] [🏁 إغلاق كعميل حالي]
  │      (Note: mode='autopilot' exists in DB schema as disabled Phase 2 placeholder only)
  │
  └── [Global Single-Lane Account Outbox (`AccountActionLock`)]
         Serializes ALL user_session actions (Cold DM, Msg #2, Copilot Reply):
         - Decoupled from cold-outreach OUTREACH_ENABLED & 11:00–20:00 hours
         - Shares hard emergency kill switches (outreach:emergency_stop + OUTREACH_KILL_SWITCH + FloodWait CB)
         - Independent COPILOT_ENABLED & COPILOT_DRY_RUN flags (dry-run renders cards & logs send)
         1. Acquire global Redis/asyncio single-chat lock
         2. send_read_acknowledge (mark chat read)
         3. Human read delay (2–5s)
         4. Typing indicator proportional to length (3–8s)
         5. Send message (record msg_id in copilot:self_sent_ids)
         6. Release lock after inter-chat cooldown (20–45s randomized)
```

### Stage Transition & Human-Gated Rules
- **`REQUEST_ADMIN` eligibility:** Allowed in **both** `TRIAL_SETUP` (pre-payment Free Trial onboarding) and `ADMIN_PENDING` (post-payment onboarding), configured via `sales_playbook.json` after mining the 566 chats.
- **Strict human-only transitions:**
  - `PAYMENT_VERIFY` → `ADMIN_PENDING` or `CLOSED_WON`: **Strictly human-confirmed** via Control Bot button (`[💰 تأكيد استلام الدفع]` / `[🏁 إغلاق كعميل حالي]`). The LLM can trigger `ALERT_TAMER_PAYMENT` (moving stage to `PAYMENT_VERIFY`) and notify the Control Bot, but can **never** self-verify payment or leave `PAYMENT_VERIFY` autonomously.
  - `CLOSED_WON` and `DECLINED`: Terminal silent states. Copilot logs future messages silently without firing sales cards unless Tamer manually sends `/resume @user`.

### Module Structure (`app/sales_copilot/`)
1. `config_store.py`: Loads and validates `sales_playbook.json`, `persona_style_guide.md`, `golden_examples.json`, and locked payment/admin env templates (`BINANCE_USDT_ADDRESS`, `BINANCE_NETWORK`, `BINANCE_PAY_ID`, `ADMIN_USERNAME`, `ADMIN_PERMISSIONS_TEXT`). Supports live reload (`/reload_playbook`) without restarting `worker_validator`.
2. `voice_transcriber.py`: Handles Telegram Premium `TranscribeAudioRequest` (with `UpdateTranscribedAudio` async wait + 10s timeout) and Gemini multimodal `.ogg` fallback.
3. `debouncer.py`: Per-lead sliding silence window (`15–25s` configurable) coalescing rapid multi-message bursts into a single turn; supersedes any older pending card if a new lead message arrives.
4. `gemini_sales_brain.py`: Calls Gemini API (`google-genai`) with `gemini-helium` (`low` default; escalates to `medium` on `price_objection`/`skepticism`/`closing` intents; optional `gemini-3.5-flash-lite` pre-classifier). Enforces strict JSON schema with per-option `action_tag`, `max_output_tokens`, rolling 1–2 line summary + last 5 messages + pinned message context, Free-Tier PII scrubbing/re-hydration (`[LEAD_CHANNEL]`, `[LEAD_NAME]`), and token/cost telemetry.
5. `action_hydrator.py`: Deterministic guardrail layer. Validates per-option text against structured pricing rules in `sales_playbook.json` (multi-tier/currency/free-trial aware) and rejects raw unapproved crypto addresses; attaches a visible warning badge in Copilot Mode (hard-block in future Phase 2 Autopilot). Hydrates `SEND_BINANCE_PAYMENT` / `REQUEST_ADMIN` via locked `.env` templates as a clean 2nd message bubble when approved, and suppresses templates during `[✏️ تصحيح وتعليم]` unless Tamer taps `[📎 إرفاق الدفع/الأدمن]`.
6. `control_bot.py`: Lightweight Telegram Bot API long-polling handler (`httpx`) strictly locked to `TAMER_OWNER_TELEGRAM_ID`. Renders the 3-option cards, relays incoming photos/receipts directly to Tamer (without sending them to Gemini Free Tier), handles inline callbacks (Send 1/2/3, Edit/Correct, Reject, Take Over, Payment Confirmed, Close Won), and exposes commands (`/status`, `/stats`, `/enroll <user>`, `/pause <user>`, `/resume <user>`, `/close <user>`, `/distill`, `/reload_playbook`).
7. `dispatch_queue.py`: Global single-lane serialized dispatcher (`AccountDispatchQueue`) shared across `campaign_dispatcher_loop`, `AutoReplyEngine`, and `SalesCopilotEngine` so `user_session` strictly operates **one chat at a time** with realistic inter-chat gaps, independent `COPILOT_ENABLED`/`COPILOT_DRY_RUN` gates, and shared hard emergency kill switch (`outreach:emergency_stop` / `OUTREACH_KILL_SWITCH` / `FloodWaitError` circuit breaker).
8. `feedback_learner.py`: Persists every Copilot decision into `ai_reply_feedback`, selects top-K most relevant recent Tamer corrections for prompt injection, tracks unedited Acceptance Rate %, and runs an on-demand style distillation job (`/distill`) to propose updates to `persona_style_guide.md`.
9. `chat_miner.py`: Read-only analyzer triggered inside `worker_validator` that scans the historical conversations **strictly for `campaign_logs` leads (`user_replied = TRUE`)** via the live `user_session` client (rate-limited at 1 chat / 2s to prevent `GetHistory` flood waits), inspects pinned messages & repeated responses, anonymizes PII, and distills an initial draft of `persona_style_guide.md`, `sales_playbook.json` (observed trial/admin/price flow), and `golden_examples.json` for Tamer to review.

---

## 6. Database Schema (`migrate_v13_ai_sales_copilot.sql`)

Three clean, indexed PostgreSQL tables (additive only, zero breaking changes to existing tables):

1. **`lead_conversations`** (1 row per active outreach lead chat):
   - `id`, `lead_id` (FK -> `leads.id`, UNIQUE), `campaign_log_id` (FK -> `campaign_logs.id`), `telegram_user_id` (BIGINT, indexed), `contact_username`
   - `stage`: `POST_OFFER | INQUIRY | TRIAL_SETUP | PRICE_NEGOTIATION | PAYMENT_PENDING | PAYMENT_VERIFY | ADMIN_PENDING | CLOSED_WON | DECLINED | HUMAN_HANDOFF`
   - `mode`: `copilot` (default) | `autopilot` (disabled Phase 2 placeholder) | `paused_human`
   - `ai_turn_count` (INT, hard cap default `20`), `history_bootstrapped` (BOOLEAN), `last_lead_msg_at`, `last_ai_msg_at`, `last_human_msg_at`
   - `pinned_message_text` (TEXT — cached pinned chat message if any, injected into compact context)
   - `summary_notes` (TEXT — 1–2 line rolling summary updated incrementally so only the last 5 raw messages are sent per turn)
   - `created_at`, `updated_at`

2. **`conversation_messages`** (chat log for outreach leads only — enables fast prompt context without hammering Telegram `GetHistory` API):
   - `id`, `conversation_id` (FK), `telegram_msg_id`, `sender_role` (`lead | tamer_human | ai_copilot`), `message_type` (`text | voice | photo | other`), `content_text`, `transcription_source` (`telegram_premium | gemini_audio | none`), `created_at`

3. **`ai_reply_feedback`** (the self-learning & telemetry ledger):
   - `id`, `conversation_id` (FK), `trigger_message_text`, `detected_intent`, `stage`
   - `coach_tip`, `option_1`, `option_1_action`, `option_2`, `option_2_action`, `option_3`, `option_3_action`, `guardrail_warning`
   - `decision`: `pending | sent_opt_1 | sent_opt_2 | sent_opt_3 | edited | rejected | takeover | superseded | expired`
   - `final_sent_text` (exact text sent after Tamer's choice or edit)
   - `was_edited` (BOOLEAN), `rejection_reason` (TEXT, optional)
   - `model_used`, `thinking_level`, `input_tokens`, `cached_tokens`, `output_tokens`, `estimated_cost_usd`
   - `control_bot_msg_id` (BIGINT, for updating the inline card to show ✅ Sent / ❌ Rejected / 🔄 Updated)
   - `created_at`, `resolved_at`

---

## 7. Security, Privacy & Anti-Ban Invariants

1. **Strict Lead Scope:** Query `campaign_logs WHERE status = 'sent' AND auto_reply_sent = TRUE` before ever creating a `lead_conversations` row. Non-leads are ignored at event entry.
2. **Outgoing Human Takeover Detection:** Register `@client.on(events.NewMessage(outgoing=True))` on `user_session`. Maintain a short-lived Redis set (`copilot:self_sent_ids`) of message IDs sent by the bot itself. Any outgoing private message to a tracked lead whose ID is NOT in `copilot:self_sent_ids` immediately sets `mode = 'paused_human'` and sends a silent confirmation to the Control Bot with a `[▶️ إعادة تفعيل المساعد]` button.
3. **Zero Prompt-Injected Payouts:** Payment details (`BINANCE_USDT_ADDRESS`, `BINANCE_NETWORK`, `BINANCE_PAY_ID`) and Admin target (`ADMIN_USERNAME`) are never placed inside the LLM prompt; they are injected exclusively by `action_hydrator.py` after Tamer approves (or after deterministic intent validation in future autopilot).
4. **Telegram Account Protection:**
   - Single-lane global outbox lock shared with `campaign_dispatcher_loop` and `AutoReplyEngine`.
   - Minimum `20–45s` random cooldown between consecutive replies across different chats.
   - Proportional `typing` action (`3–8s`) + `send_read_acknowledge` before every reply.
   - Any `FloodWaitError` > 30s or `PeerFloodError` immediately trips the existing global `emergency_stop(redis_conn)` kill switch and alerts the Control Bot.
   - Hard turn ceiling (`MAX_AI_TURNS_PER_CHAT = 20`) prevents bot-to-bot infinite loops.

---

## 8. Deferred User Inputs (Plug-In Ready — Non-Blocking for Build)

Tamer confirmed he will provide these after initial architecture setup; the system reads them cleanly from editable files + `.env` (no code changes needed when he fills them in):
- **Canned/Pinned Messages & Pricing/Floor Matrix** → `config/sales_playbook.json` (created with clearly marked placeholders + reload command `/reload_playbook`).
- **Binance Address / Network / Pay ID & Admin Username / Permissions** → `.env` variables (`BINANCE_PAYMENT_TEMPLATE`, `ADMIN_REQUEST_TEMPLATE`), injected deterministically by `action_hydrator.py`.
- **`GEMINI_API_KEY`** (Free Tier initially, Paid Tier / Pro credits later) + **`COPILOT_BOT_TOKEN`** (from `@BotFather`) + **`TAMER_OWNER_TELEGRAM_ID`** → `.env`.

---

## 9. Architect Decisions Made & What's Left to the Builder

### Calls Made by Architect (for User Verification)
- **Phase 1 = 100% Interactive Copilot Only:** Zero autonomous unapproved sending in Phase 1. `mode = 'autopilot'` remains a disabled DB placeholder until Acceptance Rate hits 90%+ in Phase 2.
- **Decoupled Copilot Flags + Shared Hard Kill Switch:** Copilot uses independent `COPILOT_ENABLED` and `COPILOT_DRY_RUN` flags and runs 24/7 for human-approved replies (so pausing cold DMs or working hours never freezes live negotiations), while strictly honoring `outreach:emergency_stop`, `OUTREACH_KILL_SWITCH`, and `FloodWaitError`/`PeerFloodError` circuit breakers. In dry-run, Control Bot cards still render and record feedback without sending on `user_session`.
- **Human-Only Payment Verification & Silent Terminal States:** Only Tamer can advance out of `PAYMENT_VERIFY` via Control Bot buttons (`[💰 تأكيد استلام الدفع]` / `[🏁 إغلاق كعميل حالي]`). `CLOSED_WON` and `DECLINED` permanently mute future sales cards unless manually resumed with `/resume`.
- **Per-Option Action Tags & Guardrail Badges:** Each of the 3 options carries its own `action_tag` (`NONE | SEND_BINANCE_PAYMENT | REQUEST_ADMIN | ALERT_TAMER_PAYMENT | MARK_DECLINED`). Locked Binance/Admin templates send as a separate 2nd bubble when that option is approved (suppressed on manual Edit unless attached). Suspect sub-floor numbers or raw wallet strings get a `⚠️` warning badge on the Control Bot card.
- **Photos & Free-Tier PII Protection:** Client photos/screenshots (e.g., payment receipts or channel stats) are relayed directly to Tamer in the Control Bot and **never** uploaded to Gemini Free Tier. Lead handles/names/channel names are scrubbed to placeholders (`[LEAD_CHANNEL]`, `[LEAD_NAME]`) before hitting Gemini Free Tier and hydrated locally.
- **Control Bot Transport:** `httpx` long-polling against the Telegram Bot API in an `asyncio` task inside `worker_validator` — zero extra Telethon session lock, ~2 MB RAM, native Inline Buttons + sound notifications.
- **Stale Pending Drafts & Persisted Config:** If a lead sends another message while a card is `pending`, supersede the old card cleanly and issue a fresh one. Persist `persona_style_guide.md`, `sales_playbook.json`, and `golden_examples.json` in a mounted Docker volume (`/app/config/copilot/`).
- **Dashboard Visibility:** Add a lightweight read-only `/api/copilot/stats` endpoint (acceptance rate, token spend, active conversations) to `dashboard.py`.

### Left to Builder / Implementation Plan
- Exact Pydantic/JSON schema definitions for `gemini_sales_brain.py`.
- Exact SQL indexes and idempotent migration wiring (`migrate_v13_ai_sales_copilot.sql`) into `validator.py` startup.
- Comprehensive `pytest` / `unittest` suite covering: scope isolation, 5-message + rolling summary + pinned context assembly, debouncing, human takeover detection, single-lane outbox serialization, voice transcription + fallback, deterministic Binance/Admin injection, price-floor/PII guardrails, and self-learning feedback ranking.
- Staged rollout: Step 1 = Run Read-Only Chat Miner on the 566 `campaign_logs` chats → review extracted `persona_style_guide.md` + observed workflow (`sales_playbook.json`) → Step 2 = Deploy Copilot in live Bot-Approval Mode → Step 3 = Plug in final pricing/Binance templates.
