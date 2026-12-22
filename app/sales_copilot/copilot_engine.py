"""
app/sales_copilot/copilot_engine.py
Main orchestrator connecting Telethon incoming/outgoing listeners, strict scope gate,
first-seen 5-message + pinned bootstrap, voice transcription, photo relay, debouncer,
Zero-Token router, Gemini Helium brain, ActionHydrator, FeedbackLearner, Control Bot,
and Global Single-Lane AccountDispatchQueue.
"""

import asyncio
import io
import logging
import os
from typing import Any, Dict, List, Optional

from psycopg2.extras import RealDictCursor

from app.sales_copilot.action_hydrator import ActionHydrator
from app.sales_copilot.config_store import CopilotConfigStore
from app.sales_copilot.control_bot import CopilotControlBot, build_card_keyboard, build_card_text
from app.sales_copilot.debouncer import BufferedMessage, MessageDebouncer
from app.sales_copilot.dispatch_queue import (
    AccountDispatchQueue,
    is_copilot_dry_run,
    is_copilot_enabled,
)
from app.sales_copilot.feedback_learner import FeedbackLearner
from app.sales_copilot.gemini_sales_brain import GeminiSalesBrain
from app.sales_copilot.intent_router import IntentRouter
from app.sales_copilot.voice_transcriber import VoiceTranscriber

logger = logging.getLogger(__name__)

MAX_AI_TURNS_PER_CHAT = int(os.getenv("COPILOT_MAX_AI_TURNS", "20"))
TERMINAL_STAGES = {"CLOSED_WON", "DECLINED"}


class SalesCopilotEngine:
    def __init__(
        self,
        user_client,
        redis_conn,
        db_helper=None,
        db_conn=None,
        shutdown_event: Optional[asyncio.Event] = None,
        dispatch_queue: Optional[AccountDispatchQueue] = None,
        config_store: Optional[CopilotConfigStore] = None,
    ):
        self.user_client = user_client
        self.redis_conn = redis_conn
        self.db_helper = db_helper
        self._db_conn = db_conn
        self.shutdown_event = shutdown_event or asyncio.Event()

        self.config_store = config_store or CopilotConfigStore()
        self.router = IntentRouter(config_store=self.config_store)
        self.hydrator = ActionHydrator(config_store=self.config_store)
        self.brain = GeminiSalesBrain(config_store=self.config_store, router=self.router)
        self.learner = FeedbackLearner(db_helper=db_helper, db_conn=db_conn)
        self.transcriber = VoiceTranscriber()
        self.dispatch_queue = dispatch_queue or AccountDispatchQueue(redis_conn=redis_conn)
        self.debouncer = MessageDebouncer(on_flush=self._process_debounced_turn)
        self.control_bot = CopilotControlBot(
            on_callback=self._handle_bot_callback,
            on_command=self._handle_bot_command,
            on_edit_text=self._handle_bot_edit_text,
        )

        self._handlers = []

    def _conn(self):
        if self.db_helper is not None:
            self.db_helper.check_connection()
            return self.db_helper.conn
        return self._db_conn

    def register_handlers(self) -> None:
        if not self.user_client:
            return
        from telethon import events

        @self.user_client.on(events.NewMessage(incoming=True))
        async def _on_incoming(event):
            if not is_copilot_enabled(self.redis_conn):
                return
            await self.handle_incoming_event(event)

        @self.user_client.on(events.NewMessage(outgoing=True))
        async def _on_outgoing(event):
            if not is_copilot_enabled(self.redis_conn):
                return
            await self.handle_outgoing_event(event)

        self._handlers = [_on_incoming, _on_outgoing]
        logger.info("SalesCopilotEngine: Incoming & outgoing human-takeover listeners registered.")

    def unregister_handlers(self) -> None:
        for h in self._handlers:
            try:
                self.user_client.remove_event_handler(h)
            except Exception:
                pass
        self._handlers = []

    async def run_control_bot_loop(self) -> None:
        await self.control_bot.run_polling_loop(self.shutdown_event)

    def shutdown(self) -> None:
        self.debouncer.cancel_all()
        self.unregister_handlers()

    # ── Scope Gate & DB Helpers ─────────────────────────────────────────────
    def lookup_or_create_conversation(
        self,
        sender_id: int,
        username: str = "",
    ) -> Optional[Dict[str, Any]]:
        """
        Strict Scope Gate:
        Returns existing `lead_conversations` row OR creates one ONLY if sender exists in
        `campaign_logs` with `status = 'sent' AND auto_reply_sent = TRUE`.
        Personal / non-lead chats ALWAYS return None.
        """
        conn = self._conn()
        if conn is None:
            return None
        clean_user = (username or "").strip().lstrip("@")

        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # 1. Existing tracked conversation (covers manual /enroll too)
            cur.execute(
                """
                SELECT lc.*, l.channel_username
                FROM lead_conversations lc
                LEFT JOIN leads l ON l.id = lc.lead_id
                WHERE (lc.telegram_user_id IS NOT NULL AND lc.telegram_user_id = %s)
                   OR (%s != '' AND LOWER(lc.contact_username) = LOWER(%s))
                LIMIT 1;
                """,
                (sender_id, clean_user, clean_user),
            )
            existing = cur.fetchone()
            if existing:
                return dict(existing)

            # 2. Strict campaign_logs scope gate (post-Message #2 ONLY)
            cur.execute(
                """
                SELECT cl.id AS campaign_log_id, cl.lead_id, l.contact_username, l.channel_username
                FROM campaign_logs cl
                JOIN leads l ON cl.lead_id = l.id
                WHERE cl.status = 'sent'
                  AND cl.auto_reply_sent = TRUE
                  AND (
                      (cl.telegram_user_id IS NOT NULL AND cl.telegram_user_id = %s)
                      OR (%s != '' AND LOWER(l.contact_username) = LOWER(%s))
                  )
                ORDER BY cl.sent_at DESC
                LIMIT 1;
                """,
                (sender_id, clean_user, clean_user),
            )
            matched = cur.fetchone()
            if not matched:
                return None

            cur.execute(
                """
                INSERT INTO lead_conversations (lead_id, campaign_log_id, telegram_user_id, contact_username)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (lead_id) DO UPDATE SET
                    telegram_user_id = COALESCE(lead_conversations.telegram_user_id, EXCLUDED.telegram_user_id),
                    updated_at = NOW()
                RETURNING *;
                """,
                (
                    matched["lead_id"],
                    matched["campaign_log_id"],
                    sender_id,
                    matched.get("contact_username") or clean_user,
                ),
            )
            row = dict(cur.fetchone())
            row["channel_username"] = matched.get("channel_username")
            conn.commit()
            return row

    def record_message(
        self,
        conversation_id: int,
        sender_role: str,
        content_text: str,
        message_type: str = "text",
        telegram_msg_id: Optional[int] = None,
        transcription_source: str = "none",
        is_pinned: bool = False,
    ) -> None:
        conn = self._conn()
        if conn is None:
            return
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO conversation_messages
                    (conversation_id, telegram_msg_id, sender_role, message_type, content_text, transcription_source, is_pinned)
                VALUES (%s, %s, %s, %s, %s, %s, %s);
                """,
                (conversation_id, telegram_msg_id, sender_role, message_type, content_text, transcription_source, is_pinned),
            )
            if sender_role == "lead":
                cur.execute(
                    "UPDATE lead_conversations SET last_lead_msg_at = NOW(), updated_at = NOW() WHERE id = %s;",
                    (conversation_id,),
                )
            elif sender_role == "tamer_human":
                cur.execute(
                    "UPDATE lead_conversations SET last_human_msg_at = NOW(), updated_at = NOW() WHERE id = %s;",
                    (conversation_id,),
                )
            elif sender_role == "ai_copilot":
                cur.execute(
                    "UPDATE lead_conversations SET last_ai_msg_at = NOW(), ai_turn_count = ai_turn_count + 1, updated_at = NOW() WHERE id = %s;",
                    (conversation_id,),
                )
            conn.commit()

    def get_last_5_messages(self, conversation_id: int) -> List[Dict[str, Any]]:
        conn = self._conn()
        if conn is None:
            return []
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT sender_role, message_type, content_text, created_at
                FROM conversation_messages
                WHERE conversation_id = %s
                ORDER BY created_at DESC, id DESC
                LIMIT 5;
                """,
                (conversation_id,),
            )
            rows = [dict(r) for r in cur.fetchall()]
        rows.reverse()
        return rows

    def get_conversation_by_id(self, conversation_id: int) -> Optional[Dict[str, Any]]:
        conn = self._conn()
        if conn is None:
            return None
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT lc.*, l.channel_username
                FROM lead_conversations lc
                LEFT JOIN leads l ON l.id = lc.lead_id
                WHERE lc.id = %s;
                """,
                (conversation_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None

    def update_conversation(self, conversation_id: int, **fields) -> None:
        if not fields:
            return
        conn = self._conn()
        if conn is None:
            return
        cols = ", ".join(f"{k} = %s" for k in fields.keys())
        vals = list(fields.values()) + [conversation_id]
        with conn.cursor() as cur:
            cur.execute(f"UPDATE lead_conversations SET {cols}, updated_at = NOW() WHERE id = %s;", vals)
            conn.commit()

    # ── First-Seen 1-Time Bootstrap (Last 5 + Pinned) ───────────────────────
    async def bootstrap_history_if_needed(self, conv: Dict[str, Any], peer) -> Dict[str, Any]:
        if conv.get("history_bootstrapped") or not self.user_client or peer is None:
            return conv
        conv_id = conv["id"]
        pinned_id = None
        pinned_text = None
        try:
            from telethon.tl.types import InputMessagesFilterPinned

            pinned_msgs = await self.user_client.get_messages(peer, limit=1, filter=InputMessagesFilterPinned)
            if pinned_msgs:
                pm = pinned_msgs[0]
                pinned_id = getattr(pm, "id", None)
                pinned_text = (getattr(pm, "message", "") or "").strip()[:400] or None
        except Exception as exc:
            logger.debug(f"SalesCopilotEngine: Pinned fetch skipped for conv {conv_id}: {exc}")

        try:
            hist = await self.user_client.get_messages(peer, limit=5)
            for m in reversed(hist or []):
                txt = (getattr(m, "message", "") or "").strip()
                if not txt:
                    continue
                role = "tamer_human" if getattr(m, "out", False) else "lead"
                self.record_message(
                    conversation_id=conv_id,
                    sender_role=role,
                    content_text=txt,
                    telegram_msg_id=getattr(m, "id", None),
                    is_pinned=(pinned_id is not None and getattr(m, "id", None) == pinned_id),
                )
        except Exception as exc:
            logger.debug(f"SalesCopilotEngine: History bootstrap skipped for conv {conv_id}: {exc}")

        self.update_conversation(
            conv_id,
            history_bootstrapped=True,
            pinned_message_id=pinned_id,
            pinned_message_text=pinned_text,
        )
        conv["history_bootstrapped"] = True
        conv["pinned_message_id"] = pinned_id
        conv["pinned_message_text"] = pinned_text
        return conv

    # ── Telethon Event Handlers ─────────────────────────────────────────────
    async def handle_incoming_event(self, event) -> None:
        try:
            if not getattr(event, "is_private", False) or getattr(event, "out", False):
                return
            sender_id = getattr(event, "sender_id", None)
            if not sender_id:
                return

            sender = await event.get_sender()
            if not sender or getattr(sender, "bot", False):
                return
            raw_username = (getattr(sender, "username", None) or "").strip().lstrip("@")

            conv = self.lookup_or_create_conversation(sender_id, raw_username)
            if conv is None:
                return  # Strict scope isolation: personal chat ignored 100%

            conv_id = conv["id"]
            peer = await event.get_input_chat()
            conv = await self.bootstrap_history_if_needed(conv, peer)

            # Determine content type
            raw_text = (getattr(event, "raw_text", "") or "").strip()
            msg_type = "text"
            transcription_source = "none"

            if getattr(event, "voice", None):
                msg_type = "voice"
                raw_text, transcription_source = await self.transcriber.transcribe(self.user_client, event)
            elif getattr(event, "photo", None):
                msg_type = "photo"
                await self._relay_photo_to_owner(conv, event, raw_text)
                if not raw_text:
                    raw_text = "[صورة/إيصال مرسل من العميل]"

            self.record_message(
                conversation_id=conv_id,
                sender_role="lead",
                content_text=raw_text,
                message_type=msg_type,
                telegram_msg_id=getattr(event, "id", None),
                transcription_source=transcription_source,
            )

            # Silent terminal/paused gate
            if conv.get("stage") in TERMINAL_STAGES or conv.get("mode") == "paused_human":
                return

            # Hard turn cap against bot-to-bot loops
            if int(conv.get("ai_turn_count") or 0) >= MAX_AI_TURNS_PER_CHAT:
                self.update_conversation(conv_id, mode="paused_human", stage="HUMAN_HANDOFF")
                await self.control_bot.send_message(
                    f"✋ تم إيقاف المساعد مؤقتاً للعميل @{conv.get('contact_username') or sender_id} "
                    f"(تجاوز الحد الأقصى {MAX_AI_TURNS_PER_CHAT} رد)."
                )
                return

            # Supersede any stale pending cards before coalescing new turn
            stale_ids = self.learner.supersede_pending_cards(conv_id)
            for mid in stale_ids:
                await self.control_bot.edit_message_text(mid, "🔄 تم استبدال هذه البطاقة برسالة أحدث من العميل.")

            await self.debouncer.enqueue(
                conv_id,
                BufferedMessage(
                    text=raw_text,
                    message_type=msg_type,
                    telegram_msg_id=getattr(event, "id", None),
                    transcription_source=transcription_source,
                ),
            )
        except Exception as exc:
            logger.error(f"SalesCopilotEngine incoming error: {exc}", exc_info=True)

    async def handle_outgoing_event(self, event) -> None:
        """Detect manual human takeover when Tamer replies directly from his Telegram app."""
        try:
            if not getattr(event, "is_private", False) or not getattr(event, "out", False):
                return
            msg_id = getattr(event, "id", None)
            if self.dispatch_queue.is_self_sent(msg_id):
                return  # Sent by Copilot itself

            chat_id = getattr(event, "chat_id", None)
            if not chat_id:
                return
            conv = self.lookup_or_create_conversation(chat_id, "")
            if conv is None:
                return

            conv_id = conv["id"]
            txt = (getattr(event, "raw_text", "") or "").strip()
            if txt:
                self.record_message(
                    conversation_id=conv_id,
                    sender_role="tamer_human",
                    content_text=txt,
                    telegram_msg_id=msg_id,
                )

            if conv.get("mode") != "paused_human":
                self.update_conversation(conv_id, mode="paused_human")
                self.debouncer.cancel(conv_id)
                stale_ids = self.learner.supersede_pending_cards(conv_id)
                for mid in stale_ids:
                    await self.control_bot.edit_message_text(mid, "✋ تم إيقاف البطاقة — تامر رد يدوياً.")
                label = f"@{conv.get('contact_username')}" if conv.get("contact_username") else str(chat_id)
                await self.control_bot.send_message(
                    f"✋ تم اكتشاف رد يدوي منك للعميل {label} — تم إيقاف المساعد مؤقتاً.",
                    reply_markup={
                        "inline_keyboard": [
                            [{"text": "▶️ إعادة تفعيل المساعد", "callback_data": f"sc:resume:{conv_id}"}]
                        ]
                    },
                    disable_notification=True,
                )
        except Exception as exc:
            logger.error(f"SalesCopilotEngine outgoing takeover error: {exc}", exc_info=True)

    async def _relay_photo_to_owner(self, conv: Dict[str, Any], event, caption: str) -> None:
        """Relay client photo/receipt directly to Control Bot (NEVER sent to Gemini Free Tier)."""
        if not self.user_client or not self.control_bot.is_configured:
            return
        buf = io.BytesIO()
        try:
            await self.user_client.download_media(event.message, file=buf)
            data = buf.getvalue()
            if data:
                label = f"@{conv.get('contact_username')}" if conv.get("contact_username") else str(conv.get("telegram_user_id"))
                cap = f"📷 صورة من العميل {label} (لم تُرسل لـ Gemini)"
                if caption:
                    cap += f"\n📝 {caption[:300]}"
                await self.control_bot.send_photo_bytes(data, caption=cap)
        except Exception as exc:
            logger.warning(f"SalesCopilotEngine photo relay failed: {exc}")
        finally:
            buf.close()

    # ── Debounced Turn Processing ───────────────────────────────────────────
    async def _process_debounced_turn(self, conversation_id: int, batch: List[BufferedMessage]) -> None:
        conv = self.get_conversation_by_id(conversation_id)
        if not conv or conv.get("stage") in TERMINAL_STAGES or conv.get("mode") == "paused_human":
            return

        combined_text = "\n".join(b.text for b in batch if b.text).strip()
        has_photo = any(b.message_type == "photo" for b in batch)
        if not combined_text and not has_photo:
            return

        decision = self.router.route(combined_text, has_photo=has_photo)
        recent_msgs = self.get_last_5_messages(conversation_id)
        recent_corrections = self.learner.get_recent_corrections(decision.intent, limit=3)

        brain_out = await self.brain.generate(
            decision=decision,
            current_stage=conv.get("stage", "POST_OFFER"),
            latest_lead_message=combined_text,
            recent_messages=recent_msgs,
            pinned_message_text=conv.get("pinned_message_text"),
            summary_notes=conv.get("summary_notes"),
            recent_corrections=recent_corrections,
            lead_meta={
                "contact_username": conv.get("contact_username"),
                "channel_username": conv.get("channel_username"),
            },
        )

        opt_dicts = brain_out.to_option_dicts()
        validation = self.hydrator.validate_options(opt_dicts)

        if brain_out.updated_summary:
            self.update_conversation(conversation_id, summary_notes=brain_out.updated_summary, language=decision.language)
        if brain_out.suggested_stage != conv.get("stage") and brain_out.suggested_stage == "PAYMENT_VERIFY":
            self.update_conversation(conversation_id, stage="PAYMENT_VERIFY")
            conv["stage"] = "PAYMENT_VERIFY"

        feedback_id = self.learner.create_pending_card(
            conversation_id=conversation_id,
            trigger_message_text=combined_text,
            detected_intent=brain_out.detected_intent,
            stage=brain_out.suggested_stage,
            route_mode=brain_out.route_mode,
            coach_tip=brain_out.coach_tip,
            options=opt_dicts,
            guardrail_warning=validation.warning_badge,
            model_used=brain_out.model_used,
            thinking_level=brain_out.thinking_level,
            input_tokens=brain_out.input_tokens,
            cached_tokens=brain_out.cached_tokens,
            output_tokens=brain_out.output_tokens,
            estimated_cost_usd=brain_out.estimated_cost_usd,
        )

        lead_label = f"@{conv.get('contact_username')}" if conv.get("contact_username") else str(conv.get("telegram_user_id"))
        card_text = build_card_text(
            lead_label=lead_label,
            stage=brain_out.suggested_stage,
            route_mode=brain_out.route_mode,
            incoming_text=combined_text,
            coach_tip=brain_out.coach_tip,
            options=opt_dicts,
            guardrail_warning=validation.warning_badge,
            has_pin_context=bool(conv.get("pinned_message_text")),
            dry_run=is_copilot_dry_run(self.redis_conn),
        )
        default_pin = any(o.get("should_pin") for o in opt_dicts)
        kb = build_card_keyboard(feedback_id, brain_out.suggested_stage, pin_override=default_pin)
        msg_id = await self.control_bot.send_message(card_text, reply_markup=kb)
        if msg_id:
            self.learner.set_control_bot_msg_id(feedback_id, msg_id)

    # ── Control Bot Callbacks & Commands ────────────────────────────────────
    async def _handle_bot_callback(self, data: str, cq: Dict[str, Any]) -> None:
        parts = data.split(":")
        if len(parts) < 3 or parts[0] != "sc":
            return
        action = parts[1]
        bot_msg_id = (cq.get("message") or {}).get("message_id")

        if action == "resume":
            conv_id = int(parts[2])
            self.update_conversation(conv_id, mode="copilot")
            if bot_msg_id:
                await self.control_bot.edit_message_text(bot_msg_id, "▶️ تم إعادة تفعيل المساعد لهذه المحادثة.")
            return

        feedback_id = int(parts[2])
        card = self.learner.get_card(feedback_id)
        if not card:
            return
        conv = self.get_conversation_by_id(card["conversation_id"])
        if not conv:
            return

        if action == "togglepin":
            default_pin = bool(card.get("option_1_pin") or card.get("option_2_pin") or card.get("option_3_pin"))
            new_pin = self.control_bot.toggle_pin_override(feedback_id, default_val=default_pin)
            if bot_msg_id:
                await self.control_bot.edit_reply_markup(
                    bot_msg_id, build_card_keyboard(feedback_id, card.get("stage", "INQUIRY"), pin_override=new_pin)
                )
            return

        if action == "send" and len(parts) >= 4:
            idx = int(parts[3])
            text = str(card.get(f"option_{idx}", "") or "").strip()
            opt_action = str(card.get(f"option_{idx}_action", "NONE") or "NONE")
            pin_ov = self.control_bot.get_pin_override(feedback_id)
            should_pin = pin_ov if pin_ov is not None else bool(card.get(f"option_{idx}_pin", False))
            secondary = self.hydrator.hydrate_action_bubble(opt_action)

            peer = conv.get("telegram_user_id") or conv.get("contact_username")
            res = await self.dispatch_queue.send_copilot_reply(
                user_client=self.user_client,
                peer=peer,
                chat_id=int(conv.get("telegram_user_id") or 0),
                text=text,
                secondary_bubble=secondary,
                should_pin=should_pin,
            )
            if res.ok:
                self.record_message(conv["id"], "ai_copilot", text, telegram_msg_id=res.primary_msg_id, is_pinned=res.pinned)
                if res.pinned:
                    self.update_conversation(conv["id"], pinned_message_id=res.primary_msg_id, pinned_message_text=text[:400])
                if opt_action == "MARK_DECLINED":
                    self.update_conversation(conv["id"], stage="DECLINED")
                elif opt_action == "ALERT_TAMER_PAYMENT":
                    self.update_conversation(conv["id"], stage="PAYMENT_VERIFY")
                self.learner.resolve_card(
                    feedback_id, decision=f"sent_opt_{idx}", final_sent_text=text, was_edited=False, did_pin=res.pinned
                )
                suffix = " (DRY_RUN)" if res.dry_run else ""
                pin_note = " + 📌 مثبت" if res.pinned else ""
                if bot_msg_id:
                    await self.control_bot.edit_message_text(bot_msg_id, f"✅ تم إرسال خيار {idx}{pin_note}{suffix}:\n{text[:300]}")
            else:
                await self.control_bot.send_message(f"❌ فشل الإرسال: {res.error}")
            return

        if action == "edit":
            self.control_bot.set_pending_edit(feedback_id)
            await self.control_bot.send_message("✏️ اكتب الرد الصحيح الآن (هيتبعت للعميل ويتعلّم منه المساعد فوراً):")
            return

        if action == "reject":
            self.learner.resolve_card(feedback_id, decision="rejected")
            if bot_msg_id:
                await self.control_bot.edit_message_text(bot_msg_id, "❌ تم رفض الاقتراحات.")
            return

        if action == "takeover":
            self.update_conversation(conv["id"], mode="paused_human")
            self.debouncer.cancel(conv["id"])
            self.learner.resolve_card(feedback_id, decision="takeover")
            if bot_msg_id:
                await self.control_bot.edit_message_text(bot_msg_id, "✋ تم تحويل المحادثة للاستلام اليدوي.")
            return

        if action == "payok":
            self.update_conversation(conv["id"], stage="ADMIN_PENDING")
            await self.control_bot.send_message(
                f"💰 تم تأكيد استلام الدفع للعميل @{conv.get('contact_username') or conv.get('telegram_user_id')} -> المرحلة الآن ADMIN_PENDING."
            )
            return

        if action == "closewon":
            self.update_conversation(conv["id"], stage="CLOSED_WON")
            await self.control_bot.send_message(
                f"🏁 مبروك! تم إغلاق @{conv.get('contact_username') or conv.get('telegram_user_id')} كعميل حالي (CLOSED_WON)."
            )

    async def _handle_bot_edit_text(self, feedback_id: int, edited_text: str) -> None:
        card = self.learner.get_card(feedback_id)
        if not card:
            return
        conv = self.get_conversation_by_id(card["conversation_id"])
        if not conv:
            return
        pin_ov = self.control_bot.get_pin_override(feedback_id)
        should_pin = bool(pin_ov) if pin_ov is not None else False

        peer = conv.get("telegram_user_id") or conv.get("contact_username")
        res = await self.dispatch_queue.send_copilot_reply(
            user_client=self.user_client,
            peer=peer,
            chat_id=int(conv.get("telegram_user_id") or 0),
            text=edited_text,
            secondary_bubble=None,  # Suppress auto-templates on manual edit
            should_pin=should_pin,
        )
        if res.ok:
            self.record_message(conv["id"], "tamer_human", edited_text, telegram_msg_id=res.primary_msg_id, is_pinned=res.pinned)
            if res.pinned:
                self.update_conversation(conv["id"], pinned_message_id=res.primary_msg_id, pinned_message_text=edited_text[:400])
            self.learner.resolve_card(
                feedback_id, decision="edited", final_sent_text=edited_text, was_edited=True, did_pin=res.pinned
            )
            suffix = " (DRY_RUN)" if res.dry_run else ""
            await self.control_bot.send_message(f"🎓 تم إرسال تصحيحك وحفظه للتعلّم{suffix}!")
        else:
            await self.control_bot.send_message(f"❌ فشل إرسال التصحيح: {res.error}")

    async def _handle_bot_command(self, cmd: str, arg: str) -> str:
        if cmd == "/status":
            return (
                f"🤖 AI Sales Copilot\n"
                f"• Enabled: {is_copilot_enabled(self.redis_conn)}\n"
                f"• Dry-Run: {is_copilot_dry_run(self.redis_conn)}\n"
                f"• Model: {self.brain.model}\n"
                f"• Playbook: {self.config_store.playbook.get('version', 'n/a')}"
            )
        if cmd == "/stats":
            st = self.learner.get_stats()
            return (
                f"📊 إحصائيات Copilot\n"
                f"• البطاقات: {st.get('total_cards', 0)} (Pending: {st.get('pending', 0)})\n"
                f"• نسبة القبول بدون تعديل: {st.get('acceptance_rate_pct', 0)}%\n"
                f"• Zero-Token: {st.get('zero_token_cards', 0)}\n"
                f"• التوكنز: In {st.get('total_input_tokens', 0)} / Out {st.get('total_output_tokens', 0)}\n"
                f"• التكلفة التقديرية: ${st.get('total_cost_usd', 0.0):.4f}"
            )
        if cmd == "/reload_playbook":
            info = self.config_store.reload()
            return f"🔄 تم تحديث القوالب: {info}"
        if cmd == "/distill":
            return self.learner.generate_distillation_report(limit=30)
        if cmd in ("/pause", "/resume", "/close") and arg:
            uname = arg.strip().lstrip("@")
            conn = self._conn()
            with conn.cursor() as cur:
                if cmd == "/pause":
                    cur.execute("UPDATE lead_conversations SET mode='paused_human', updated_at=NOW() WHERE LOWER(contact_username)=LOWER(%s);", (uname,))
                elif cmd == "/resume":
                    cur.execute("UPDATE lead_conversations SET mode='copilot', updated_at=NOW() WHERE LOWER(contact_username)=LOWER(%s);", (uname,))
                elif cmd == "/close":
                    cur.execute("UPDATE lead_conversations SET stage='CLOSED_WON', updated_at=NOW() WHERE LOWER(contact_username)=LOWER(%s);", (uname,))
                conn.commit()
            return f"✅ تم تنفيذ {cmd} على @{uname}"
        if cmd == "/enroll" and arg:
            uname = arg.strip().lstrip("@")
            conn = self._conn()
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO lead_conversations (contact_username, stage, mode)
                    VALUES (%s, 'POST_OFFER', 'copilot')
                    ON CONFLICT DO NOTHING;
                    """,
                    (uname,),
                )
                conn.commit()
            return f"✅ تم إضافة @{uname} لنطاق المساعد."
        return "الأوامر المتاحة: /status /stats /enroll @user /pause @user /resume @user /close @user /distill /reload_playbook"
