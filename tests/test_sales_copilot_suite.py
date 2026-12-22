"""
tests/test_sales_copilot_suite.py
Comprehensive test suite for the modular AI Sales Copilot package.
Compatible with both pytest and unittest discovery inside worker_validator.
"""

import asyncio
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.sales_copilot.action_hydrator import ActionHydrator
from app.sales_copilot.bot_ui import build_main_reply_keyboard, render_suggestion_card
from app.sales_copilot.config_store import CopilotConfigStore
from app.sales_copilot.control_bot import CopilotControlBot, build_card_keyboard, build_card_text
from app.sales_copilot.copilot_engine import SalesCopilotEngine
from app.sales_copilot.debouncer import BufferedMessage, MessageDebouncer
from app.sales_copilot.dispatch_queue import AccountDispatchQueue, is_copilot_dry_run, is_copilot_enabled
from app.sales_copilot.gemini_sales_brain import GeminiSalesBrain, PIIScrubber, clamp_stage
from app.sales_copilot.intent_router import IntentRouter
from app.sales_copilot.styles import detect_language
from app.sales_copilot.voice_transcriber import VoiceTranscriber


class _FakeRedis:
    def __init__(self):
        self.kv = {}
        self.sets = {}

    def get(self, k):
        return self.kv.get(k)

    def set(self, k, v, ex=None, nx=False):
        if nx and k in self.kv:
            return False
        self.kv[k] = v
        return True

    def delete(self, k):
        self.kv.pop(k, None)

    def sadd(self, k, v):
        self.sets.setdefault(k, set()).add(str(v))

    def sismember(self, k, v):
        return str(v) in self.sets.get(k, set())

    def expire(self, k, ttl):
        return True


class TestConfigAndPlaybook(unittest.TestCase):
    def test_loads_all_5_verbatim_templates_and_confirmed_floors(self):
        store = CopilotConfigStore()
        self.assertEqual(store.playbook.get("status"), "CONFIRMED_BY_TAMER")
        for key in (
            "template_1_rate_card_full",
            "template_2_trial_yield_and_rates",
            "template_3_simple_value_pitch",
            "template_5_win_win_followup",
            "template_6_free_channel_audit",
        ):
            self.assertTrue(len(store.get_template(key)) > 30, f"Missing template {key}")

        floor = store.get_price_floor()
        self.assertEqual(floor["exchange_min_usd"], 30)
        self.assertEqual(floor["external_min_usd"], 50)
        self.assertEqual(floor["weekly_fallback_min_egp"], 520)
        self.assertIn("autotele", store.get_forbidden_terms())

        info = store.reload()
        self.assertGreaterEqual(info["templates_count"], 5)
        self.assertGreater(len(store.skill_md), 400)
        self.assertIn("520", store.skill_md)
        self.assertIn("30$", store.skill_md)
        self.assertIn("AutoTele", store.skill_md)
        self.assertGreater(info["skill_chars"], 400)


class TestLanguageAndIntentRouter(unittest.TestCase):
    def setUp(self):
        self.store = CopilotConfigStore()
        self.router = IntentRouter(self.store)

    def test_language_detection(self):
        self.assertEqual(detect_language("Hello how much is external promo?"), "en")
        self.assertEqual(detect_language("هلا يالغالي وش الاسعار عندك؟"), "ar_gulf")
        self.assertEqual(detect_language("ابعتلي التفاصيل لو سمحت"), "ar_eg")

    def test_zero_token_routing_for_direct_asks(self):
        for msg, expected_intent in [
            ("بكام الباقات والأسعار؟", "RATE_CARD_ASK"),
            ("إزاي الطريقة؟", "HOW_IT_WORKS"),
            ("ممكن تجربة مجانية؟", "TRIAL_ASK"),
            ("حولت الفلوس على بايننس", "PAYMENT_CLAIM"),
            ("مش مهتم لا شكراً", "DECLINE_FIRM"),
            ("تمام", "ACK_ONLY"),
        ]:
            d = self.router.route(msg)
            self.assertEqual(d.intent, expected_intent)
            if expected_intent == "DECLINE_FIRM":
                self.assertEqual(d.route_mode, "zero_token_reject")
                self.assertEqual(d.thinking_level, "none")
            else:
                self.assertEqual(d.route_mode, "llm_low")
                self.assertEqual(d.thinking_level, "low")
            # Emergency offline fallback remains intact
            out = self.router.build_zero_token_output(d)
            self.assertEqual(len(out["options"]), 3)
            self.assertEqual(out["input_tokens"], 0)

    def test_english_rate_card_zero_token(self):
        d = self.router.route("What are your pricing rates?")
        self.assertEqual(d.language, "en")
        self.assertEqual(d.intent, "RATE_CARD_ASK")
        out = self.router.build_zero_token_output(d)
        self.assertIn("$30", out["options"][0]["text"])
        self.assertTrue(out["options"][0]["should_pin"])

    def test_objections_route_to_gemini_medium(self):
        for msg, expected in [
            ("السعر غالي شوية عليا مفيش أسبوعي؟", "PRICE_OBJECTION"),
            ("ده رشق ولا أعضاء حقيقيين؟", "TRUST_OBJECTION"),
            ("الإعلانات كتير على القناة والناس بتخرج", "AD_FREQUENCY_OBJECTION"),
        ]:
            d = self.router.route(msg)
            self.assertEqual(d.intent, expected)
            self.assertEqual(d.route_mode, "llm_medium")
            self.assertEqual(d.thinking_level, "medium")


class TestActionHydratorGuardrails(unittest.TestCase):
    def setUp(self):
        self.store = CopilotConfigStore()
        self.hydrator = ActionHydrator(self.store)

    def test_allows_valid_prices_and_member_counts(self):
        txt = (
            "خلال الفترة التجريبية العدد المتوقع 20-50 عضو والإعلان بيتمسح خلال 15 دقيقة.\n"
            "تبادل: 30$ (150-200 عضو) | 50$ (400-500 عضو)\n"
            "أو خطة أسبوعية 520 جنيه في الأسبوع (أو 600 جنيه)."
        )
        res = self.hydrator.validate_text(txt)
        self.assertTrue(res.is_safe_for_autopilot, res.warning_badge)
        self.assertEqual(res.warnings, [])

    def test_flags_sub_floor_usd_and_egp(self):
        r1 = self.hydrator.validate_text("ممكن نعملها بـ 20$ بس ليك")
        self.assertFalse(r1.is_safe_for_autopilot)
        self.assertTrue(any("20" in w for w in r1.warnings))

        r2 = self.hydrator.validate_text("الأسبوع بـ 400 جنيه عشانك")
        self.assertFalse(r2.is_safe_for_autopilot)
        self.assertTrue(any("400" in w for w in r2.warnings))

    def test_flags_raw_wallet_deprecated_offer_and_autotele_leak(self):
        # Valid 34-char Base58 TRC20 format (T + 33 Base58 chars)
        r_trc = self.hydrator.validate_text("ابعت هنا TJYx123456789ABCDEFGHJKLMNPQRSTUVW")
        self.assertFalse(r_trc.is_safe_for_autopilot)

        # Big/active channels can now get 1-month free exchange; 0.00$ & external $30 stay blocked
        r_month_ok = self.hydrator.validate_text("لو قناتك كبيرة وفعالة نشتغل شهر مجاناً تبادل")
        self.assertTrue(r_month_ok.is_safe_for_autopilot)

        r_dep = self.hydrator.validate_text("نشر خارجي بـ 30$ وعرض 0.00$")
        self.assertFalse(r_dep.is_safe_for_autopilot)

        r_secret = self.hydrator.validate_text("إحنا شغالين ببرنامج AutoTele أو أوتوتيلي")
        self.assertFalse(r_secret.is_safe_for_autopilot)
        self.assertTrue(any("للسرية" in w for w in r_secret.warnings), r_secret.warnings)

    def test_env_template_hydration(self):
        with patch.dict(
            os.environ,
            {
                "BINANCE_PAYMENT_TEMPLATE": "Binance Pay ID: 123456\\nNetwork: TRC20",
                "ADMIN_REQUEST_EXTERNAL_TEMPLATE": "اقفل كل الصلاحيات حتى النشر",
            },
        ):
            self.assertIn("TRC20", self.hydrator.hydrate_action_bubble("SEND_BINANCE_PAYMENT"))
            self.assertIn("اقفل", self.hydrator.hydrate_action_bubble("REQUEST_ADMIN_EXTERNAL"))
            self.assertIsNone(self.hydrator.hydrate_action_bubble("NONE"))


class TestPIIScrubberAndBrain(unittest.IsolatedAsyncioTestCase):
    def test_pii_scrub_and_rehydrate(self):
        scrubber = PIIScrubber()
        raw = "كلم @vip_gold_owner أو https://t.me/vip_gold_ch على 01012345678"
        scrubbed, mp = scrubber.scrub(raw, lead_handle="vip_gold_owner", lead_channel="vip_gold_ch")
        self.assertNotIn("@vip_gold_owner", scrubbed)
        self.assertNotIn("t.me/vip_gold_ch", scrubbed)
        self.assertNotIn("01012345678", scrubbed)
        restored = scrubber.rehydrate(scrubbed, mp)
        self.assertEqual(restored, raw)

    def test_prompt_uses_only_last_5_messages_plus_pin_and_summary(self):
        store = CopilotConfigStore()
        brain = GeminiSalesBrain(config_store=store)
        decision = brain.router.route("السعر غالي عليا")
        msgs = [{"sender_role": "lead", "content_text": f"msg_{i}"} for i in range(1, 10)]
        sys_inst, prompt, _ = brain.build_prompt(
            decision=decision,
            current_stage="PRICE_NEGOTIATION",
            latest_lead_message="السعر غالي",
            recent_messages=msgs,
            pinned_message_text="الاتفاق: باقة 30$ تبادل",
            summary_notes="عميل فوركس مهتم بالتبادل.",
            recent_corrections=[{"trigger_message_text": "غالي", "final_sent_text": "ممكن أسبوع 520 جنيه"}],
        )
        self.assertIn("Skill MD", sys_inst)
        self.assertIn("ممنوع نسخ القوالب", sys_inst)
        # Full-context multi-turn: ALL 9 messages preserved verbatim (no 5-msg amnesia!)
        self.assertIn("msg_1", prompt)
        self.assertIn("msg_4", prompt)
        self.assertIn("msg_5", prompt)
        self.assertIn("msg_9", prompt)
        self.assertIn("Pin:", sys_inst)
        self.assertIn("Sum:", sys_inst)
        self.assertIn("520 جنيه", sys_inst)

    def test_clamp_stage_forbids_llm_payment_confirm(self):
        self.assertEqual(clamp_stage("PAYMENT_VERIFY", "CLOSED_WON"), "PAYMENT_VERIFY")
        self.assertEqual(clamp_stage("PAYMENT_VERIFY", "ADMIN_PENDING"), "PAYMENT_VERIFY")
        self.assertEqual(clamp_stage("CLOSED_WON", "INQUIRY"), "CLOSED_WON")
        self.assertEqual(clamp_stage("TRIAL_SETUP", "PRICE_NEGOTIATION"), "PRICE_NEGOTIATION")


class TestDebouncerAndVoice(unittest.IsolatedAsyncioTestCase):
    async def test_debouncer_coalesces_burst(self):
        flushed = []

        async def _on_flush(cid, batch):
            flushed.append((cid, [b.text for b in batch]))

        deb = MessageDebouncer(on_flush=_on_flush, min_delay_sec=0.05, max_delay_sec=0.06)
        await deb.enqueue(42, BufferedMessage(text="سلام"))
        await deb.enqueue(42, BufferedMessage(text="بكام الإعلان؟"))
        await asyncio.sleep(0.15)
        self.assertEqual(len(flushed), 1)
        self.assertEqual(flushed[0], (42, ["سلام", "بكام الإعلان؟"]))

    async def test_voice_transcriber_fallback_when_premium_fails(self):
        vt = VoiceTranscriber(timeout_sec=0.1)
        with patch.dict(os.environ, {"ALLOW_GEMINI_AUDIO_FALLBACK": "true"}):
            with patch.object(vt, "_try_telegram_premium", new=AsyncMock(return_value=None)), patch.object(
                vt, "_try_gemini_audio", new=AsyncMock(return_value="عايز اعرف تفاصيل التجربة")
            ):
                text, src = await vt.transcribe(MagicMock(), MagicMock())
                self.assertEqual(text, "عايز اعرف تفاصيل التجربة")
                self.assertEqual(src, "gemini_audio")


class TestDispatchQueueAndAutoPin(unittest.IsolatedAsyncioTestCase):
    async def test_single_lane_serialization_zero_overlap(self):
        redis_conn = _FakeRedis()
        dq = AccountDispatchQueue(
            redis_conn=redis_conn,
            min_inter_chat_sec=0,
            max_inter_chat_sec=0,
            min_read_delay_sec=0,
            max_read_delay_sec=0,
            min_typing_sec=0,
            max_typing_sec=0,
        )
        active = 0
        max_active = 0

        async def _worker(chat_id):
            nonlocal active, max_active
            async with dq.chat_slot(source="test", chat_id=chat_id):
                active += 1
                max_active = max(max_active, active)
                await asyncio.sleep(0.03)
                active -= 1

        await asyncio.gather(_worker(1), _worker(2), _worker(3))
        self.assertEqual(max_active, 1)

    async def test_dry_run_emergency_stop_and_silent_pin(self):
        redis_conn = _FakeRedis()
        dq = AccountDispatchQueue(
            redis_conn=redis_conn,
            min_inter_chat_sec=0,
            max_inter_chat_sec=0,
            min_read_delay_sec=0,
            max_read_delay_sec=0,
            min_typing_sec=0,
            max_typing_sec=0,
        )
        client = MagicMock()
        client.send_read_acknowledge = AsyncMock()
        client.send_message = AsyncMock(return_value=SimpleNamespace(id=777))
        client.pin_message = AsyncMock()

        # Default COPILOT_DRY_RUN=true blocks real send
        with patch.dict(os.environ, {"COPILOT_DRY_RUN": "true"}):
            res_dry = await dq.send_copilot_reply(client, peer=111, chat_id=111, text="تجربة", should_pin=True)
            self.assertTrue(res_dry.ok and res_dry.dry_run)
            client.send_message.assert_not_awaited()

        # Live send with pin_message(notify=False)
        with patch.dict(os.environ, {"COPILOT_DRY_RUN": "false"}):
            res_live = await dq.send_copilot_reply(
                client, peer=111, chat_id=111, text="باقة 30$", secondary_bubble="Pay Info", should_pin=True
            )
            self.assertTrue(res_live.ok and not res_live.dry_run and res_live.pinned)
            self.assertEqual(client.send_message.await_count, 2)
            client.pin_message.assert_awaited_once_with(111, 777, notify=False, pm_oneside=True)
            self.assertTrue(dq.is_self_sent(777))

        # Hard emergency stop blocks Copilot even when enabled
        redis_conn.set("outreach:emergency_stop", "1")
        with patch.dict(os.environ, {"COPILOT_DRY_RUN": "false"}):
            res_blk = await dq.send_copilot_reply(client, peer=111, chat_id=111, text="blocked")
            self.assertFalse(res_blk.ok)
            self.assertIn("kill_switch", res_blk.error)


class TestControlBotSecurityAndEngine(unittest.IsolatedAsyncioTestCase):
    async def test_control_bot_rejects_unauthorized_user(self):
        called = []

        async def _on_cb(data, cq):
            called.append(data)

        bot = CopilotControlBot(token="123:abc", owner_id=999, on_callback=_on_cb)
        ok_unauth = await bot.handle_update(
            {"callback_query": {"id": "1", "from": {"id": 111}, "data": "sc:send:1:1"}}
        )
        self.assertFalse(ok_unauth)
        self.assertEqual(called, [])

        with patch.object(bot, "answer_callback", new=AsyncMock()):
            ok_auth = await bot.handle_update(
                {"callback_query": {"id": "2", "from": {"id": 999}, "data": "sc:send:1:1"}}
            )
            self.assertTrue(ok_auth)
            self.assertEqual(called, ["sc:send:1:1"])

    async def test_card_rendering_and_keyboard(self):
        txt = build_card_text(
            lead_label="@lead1",
            stage="PAYMENT_VERIFY",
            route_mode="zero_token",
            incoming_text="حولت المبلغ",
            coach_tip="راجع Binance",
            options=[{"text": "تمام", "action_tag": "ALERT_TAMER_PAYMENT", "should_pin": True}],
            has_pin_context=True,
            dry_run=True,
        )
        self.assertIn("Zero-Token", txt)
        self.assertIn("DRY_RUN", txt)
        kb = build_card_keyboard(10, "PAYMENT_VERIFY", pin_override=True)
        self.assertEqual(len(kb["inline_keyboard"]), 4)  # 3 core rows + Pay OK / Close Won row

    async def test_human_takeover_and_self_sent_ignore(self):
        redis_conn = _FakeRedis()
        dq = AccountDispatchQueue(redis_conn=redis_conn)
        dq._record_self_sent(500)

        engine = SalesCopilotEngine(user_client=MagicMock(), redis_conn=redis_conn, dispatch_queue=dq)
        engine.lookup_or_create_conversation = MagicMock(
            return_value={"id": 1, "mode": "copilot", "contact_username": "lead_x"}
        )
        engine.record_message = MagicMock()
        engine.update_conversation = MagicMock()
        engine.learner.supersede_pending_cards = MagicMock(return_value=[])
        engine.control_bot.broadcast_message = AsyncMock(return_value={378431580: 1})

        # Self-sent message ID 500 must NOT trigger takeover
        await engine.handle_outgoing_event(
            SimpleNamespace(is_private=True, out=True, id=500, chat_id=123, raw_text="auto")
        )
        engine.update_conversation.assert_not_called()

        # Manual message ID 501 MUST pause to paused_human
        await engine.handle_outgoing_event(
            SimpleNamespace(is_private=True, out=True, id=501, chat_id=123, raw_text="manual reply")
        )
        engine.update_conversation.assert_called_once_with(1, mode="paused_human")
        engine.control_bot.broadcast_message.assert_awaited_once()

    async def test_scope_gate_ignores_personal_chats(self):
        redis_conn = _FakeRedis()
        engine = SalesCopilotEngine(user_client=MagicMock(), redis_conn=redis_conn)
        engine.lookup_or_create_conversation = MagicMock(return_value=None)
        engine.record_message = MagicMock()

        ev = SimpleNamespace(
            is_private=True,
            out=False,
            sender_id=8888,
            id=1,
            raw_text="إزيك يا صاحبي",
            voice=None,
            photo=None,
            get_sender=AsyncMock(return_value=SimpleNamespace(bot=False, username="personal_friend")),
            get_input_chat=AsyncMock(return_value=8888),
        )
        await engine.handle_incoming_event(ev)
        engine.record_message.assert_not_called()

    async def test_multi_owner_auth_and_httpx_silenced(self):
        import logging

        self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)
        self.assertGreaterEqual(logging.getLogger("httpcore").level, logging.WARNING)

        bot = CopilotControlBot(token="123:abc", owner_ids=[378431580, 5626871252])
        self.assertTrue(bot.is_authorized(378431580))
        self.assertTrue(bot.is_authorized(5626871252))
        self.assertFalse(bot.is_authorized(111111111))

        # Reply keyboard routing invokes on_menu_action with chat_id
        menu_calls = []

        async def _on_menu(cid, key):
            menu_calls.append((cid, key))

        bot.on_menu_action = _on_menu
        ok = await bot.handle_update(
            {"message": {"from": {"id": 5626871252}, "chat": {"id": 5626871252}, "text": "🎓 مركز التعلّم"}}
        )
        self.assertTrue(ok)
        self.assertEqual(menu_calls, [(5626871252, "learn")])
        self.assertEqual(len(build_main_reply_keyboard()["keyboard"]), 2)

    async def test_html_card_escapes_unsafe_chars(self):
        html_txt = render_suggestion_card(
            lead_label="@lead_x",
            stage="PRICE_NEGOTIATION",
            route_mode="llm_medium",
            incoming_text="<script>alert(1)</script> & غالي",
            coach_tip="حافظ على $30",
            options=[
                {"text": "خيار 1", "action_tag": "NONE", "should_pin": False},
                {"text": "خيار 2", "action_tag": "SEND_BINANCE_PAYMENT", "should_pin": True},
                {"text": "خيار 3", "action_tag": "NONE", "should_pin": False},
            ],
            pinned_text="اتفاق سابق",
            dry_run=True,
        )
        self.assertNotIn("<script>", html_txt)
        self.assertIn("&lt;script&gt;", html_txt)
        self.assertIn("تفاوض أسعار", html_txt)
        self.assertIn("اتفاق سابق", html_txt)
        self.assertIn("<blockquote>", html_txt)

    async def test_cross_account_sync_and_double_send_prevention(self):
        redis_conn = _FakeRedis()
        engine = SalesCopilotEngine(user_client=MagicMock(), redis_conn=redis_conn)
        engine.learner.get_card = MagicMock(
            return_value={"id": 55, "conversation_id": 1, "decision": "sent_opt_1", "option_1": "hi"}
        )
        engine.get_conversation_by_id = MagicMock(return_value={"id": 1, "contact_username": "lead_x"})
        engine.dispatch_queue.send_copilot_reply = AsyncMock()
        engine.control_bot.edit_message_text = AsyncMock()

        await engine._handle_bot_callback(
            "sc:send:55:2",
            {"from": {"id": 5626871252}, "message": {"message_id": 99, "chat": {"id": 5626871252}}},
        )
        engine.dispatch_queue.send_copilot_reply.assert_not_awaited()
        engine.control_bot.edit_message_text.assert_awaited_once()

    async def test_teach_wizard_simulator_and_live_confirm(self):
        redis_conn = _FakeRedis()
        engine = SalesCopilotEngine(user_client=MagicMock(), redis_conn=redis_conn)
        engine.learner.add_taught_example = MagicMock(return_value=77)
        engine.learner.get_recent_corrections = MagicMock(return_value=[])
        engine.control_bot.send_message = AsyncMock()
        engine.control_bot.edit_message_text = AsyncMock()
        engine.dispatch_queue.send_copilot_reply = AsyncMock()

        # 2-step Teach Wizard
        await engine._handle_wizard_text(378431580, {"mode": "teach_q"}, "ده رشق ولا حقيقي؟")
        st = engine.control_bot.get_chat_state(378431580)
        self.assertEqual(st["mode"], "teach_a")
        await engine._handle_wizard_text(378431580, st, "كله حقيقي بيدخل بإرادته 🤝")
        engine.learner.add_taught_example.assert_called_once()

        # Simulator never triggers real Telethon send
        await engine._run_simulator(378431580, "بكام الباقات؟")
        engine.dispatch_queue.send_copilot_reply.assert_not_awaited()

        # 2-step LIVE confirmation toggles Redis copilot:dry_run
        redis_conn.set("copilot:dry_run", "true")
        await engine._handle_bot_callback(
            "sc:set:live_confirm",
            {"from": {"id": 378431580}, "message": {"message_id": 12, "chat": {"id": 378431580}}},
        )
        self.assertEqual(redis_conn.get("copilot:dry_run"), "false")


if __name__ == "__main__":
    unittest.main()
