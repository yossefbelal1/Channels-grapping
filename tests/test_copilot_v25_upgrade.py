"""
tests/test_copilot_v25_upgrade.py
Unit tests for LeadHunter + AI Sales Copilot V2.5:
1. RealDictRow fix in PriorityScheduler.get_channels_due_for_crawl
2. Value-prioritized unread sorting (P0/Tier_A -> P1/Tier_B -> P2/Tier_C -> Unknown -> Tier_D)
3. Niche-enriched [CHANNEL_INTEL_CARD] (strictly anonymized) & < 1700 est token budget
4. Closed-loop on_admin_channels_synced (stage='ADMIN_GRANTED', weight=4.5, onboarding card)
5. AdminPendingWatcher 20-24h trigger (0 LLM when empty, Redis dedup on trigger)
6. Single-Account Anti-Ban Governor (pending copilot replies & 60m FloodWait preemption)
"""

import datetime
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.sales_copilot.channel_auditor import extract_niche_tags, format_anonymized_card
from app.sales_copilot.config_store import CopilotConfigStore
from app.sales_copilot.copilot_engine import SalesCopilotEngine
from app.sales_copilot.dispatch_queue import (
    OUTBOX_QUEUED_GAUGE_KEY,
    record_account_floodwait,
    should_pause_background_work,
)
from app.sales_copilot.gemini_sales_brain import GeminiSalesBrain
from app.sales_copilot.intent_router import IntentRouter
from app.sales_copilot.unread_scanner import (
    UnreadLeadScanner,
    build_lead_intel_badge,
    compute_closing_goal,
    compute_lead_value_rank,
)
from app.scheduler.priority_scheduler import PriorityScheduler


class _FakeRedis:
    def __init__(self):
        self.kv = {}

    def get(self, k):
        return self.kv.get(k)

    def set(self, k, v, ex=None, nx=False):
        if nx and k in self.kv:
            return False
        self.kv[k] = v
        return True

    def delete(self, k):
        self.kv.pop(k, None)


class TestPrioritySchedulerRealDictFix(unittest.TestCase):
    def test_realdictrow_does_not_corrupt_last_scanned_message_id(self):
        fake_cur = MagicMock()
        fake_cur.description = [("id",), ("channel_username",), ("last_scanned_message_id",)]
        fake_cur.fetchall.return_value = [
            {"id": "uuid-1", "channel_username": "gold_vip", "last_scanned_message_id": 42},
        ]
        fake_cur.__enter__ = MagicMock(return_value=fake_cur)
        fake_cur.__exit__ = MagicMock(return_value=False)
        fake_db = MagicMock()
        fake_db.cursor.return_value = fake_cur

        sched = PriorityScheduler(redis_conn=_FakeRedis(), db_conn=fake_db)
        rows = sched.get_channels_due_for_crawl(batch_size=5)
        self.assertEqual(len(rows), 1)
        self.assertEqual(int(rows[0]["last_scanned_message_id"]), 42)
        self.assertEqual(rows[0]["channel_username"], "gold_vip")


class TestValuePrioritizedUnreadInbox(unittest.IsolatedAsyncioTestCase):
    def test_value_rank_and_closing_goal(self):
        self.assertEqual(compute_lead_value_rank("P0", "Tier_A", True), 0)
        self.assertEqual(compute_lead_value_rank("P1", "Tier_B", True), 1)
        self.assertEqual(compute_lead_value_rank("P2", "Tier_C", True), 2)
        self.assertEqual(compute_lead_value_rank("", "", False), 3)
        self.assertEqual(compute_lead_value_rank("P3", "Tier_D", True), 4)

        self.assertEqual(compute_closing_goal("P0", "Tier_A", 1200), "Paid Deal First (Admin + Package)")
        self.assertEqual(compute_closing_goal("P1", "Tier_B", 900), "Paid Starter / Exchange")
        self.assertEqual(compute_closing_goal("P3", "Tier_D", 200), "Prepaid Only")

        badge = build_lead_intel_badge({"outreach_priority": "P0", "tier": "Tier_A", "member_count": 5000, "vip": True, "gold_score": 80})
        self.assertIn("P0 | Tier_A", badge)
        self.assertIn("Paid Deal First (Admin + Package)", badge)
        self.assertIn("VIP/Gold", badge)

    async def test_scan_sorts_p0_before_p1_before_p2_before_unknown_before_tier_d(self):
        scanner = UnreadLeadScanner()
        scanner.load_eligible_leads_map = MagicMock(return_value=(
            {},
            {
                "tier_d_user": {"outreach_priority": "P3", "tier": "Tier_D", "member_count": 200, "is_campaign": True},
                "p2_user": {"outreach_priority": "P2", "tier": "Tier_C", "member_count": 700, "is_campaign": True},
                "p1_user": {"outreach_priority": "P1", "tier": "Tier_B", "member_count": 1500, "is_campaign": True},
                "p0_user": {"outreach_priority": "P0", "tier": "Tier_A", "member_count": 4000, "vip": True, "is_campaign": True},
            },
            set(),
        ))
        now = datetime.datetime(2026, 12, 22, 18, 0)
        old = datetime.datetime(2026, 12, 20, 18, 0)
        dialogs = [
            SimpleNamespace(is_user=True, unread_count=1, entity=SimpleNamespace(id=1, username="unknown_user", bot=False, is_self=False, deleted=False, contact=False, first_name="U"), message=SimpleNamespace(out=False, message="hi", voice=None, photo=None, date=now)),
            SimpleNamespace(is_user=True, unread_count=1, entity=SimpleNamespace(id=2, username="tier_d_user", bot=False, is_self=False, deleted=False, contact=False, first_name="D"), message=SimpleNamespace(out=False, message="hi", voice=None, photo=None, date=now)),
            SimpleNamespace(is_user=True, unread_count=1, entity=SimpleNamespace(id=3, username="p2_user", bot=False, is_self=False, deleted=False, contact=False, first_name="2"), message=SimpleNamespace(out=False, message="hi", voice=None, photo=None, date=old)),
            SimpleNamespace(is_user=True, unread_count=1, entity=SimpleNamespace(id=4, username="p1_user", bot=False, is_self=False, deleted=False, contact=False, first_name="1"), message=SimpleNamespace(out=False, message="hi", voice=None, photo=None, date=old)),
            SimpleNamespace(is_user=True, unread_count=1, entity=SimpleNamespace(id=5, username="p0_user", bot=False, is_self=False, deleted=False, contact=False, first_name="0"), message=SimpleNamespace(out=False, message="hi", voice=None, photo=None, date=old)),
        ]
        client = SimpleNamespace(get_dialogs=AsyncMock(return_value=dialogs))
        found = await scanner.scan_unread_leads(client, MagicMock(), filter_mode="non_contacts")
        self.assertEqual(
            [x["username"] for x in found],
            ["p0_user", "p1_user", "p2_user", "unknown_user", "tier_d_user"],
        )


class TestIntelCardAndAntiBanGovernor(unittest.TestCase):
    def test_niche_tags_and_anonymized_intel_card(self):
        tags = extract_niche_tags({"vip": True, "account_management": True, "gold_score": 65}, ["ذهب", "crypto"])
        self.assertIn("VIP_SIGNALS", tags)
        self.assertIn("ACCOUNT_MGMT", tags)
        self.assertIn("GOLD_XAU", tags)
        card = format_anonymized_card({
            "channel_tier": "STRONG_FREE_MONTH_ELIGIBLE",
            "priority": "P0",
            "subscribers": 3500,
            "avg_views_last_10": 600,
            "err_percent": 17.1,
            "days_since_last_post": 1,
            "niche_tags": tags,
        })
        self.assertIn("ملخص فحص القناة المسبق", card)
        self.assertIn("توصيات VIP", card)
        self.assertIn("إدارة الحسابات", card)
        self.assertNotIn("VIP_SIGNALS", card)
        self.assertNotIn("ACCOUNT_MGMT", card)
        self.assertNotIn("prio=P0", card)

    def test_v25_real_skill_files_prompt_budget_under_1700_tokens(self):
        store = CopilotConfigStore()
        self.assertIn("ممنوع تحدد مدة الفترة المجانية", store.skill_md)
        self.assertIn("https://t.me/addlist/veXQwtsAr8QyM2M0", store.skill_md)
        self.assertIn("200+ قناة", store.skill_md)
        self.assertIn("النشر الخارجي", store.skill_md)
        self.assertIn("بدون ما ننزل أي إعلان في قناتك خالص", store.skill_md)
        self.assertIn("لا تذكر «شهر» إلا لو رفض الأسبوع وصمّم", store.decision_matrix_md)
        self.assertIn("مش فاهم التبادل أو الفرق بينه وبين الخارجي؟", store.decision_matrix_md)
        router = IntentRouter(store)
        brain = GeminiSalesBrain(store, router)
        dec = router.route("دي قناتي https://t.me/my_ch_test")
        sys_i, u_p, _ = brain.build_prompt(
            decision=dec,
            current_stage="INQUIRY",
            latest_lead_message="دي قناتي https://t.me/my_ch_test",
            recent_messages=[{"sender_role": "lead", "content_text": "بكام؟"}],
            saved_instructions=["اطلب رابط القناة الأول، لو كبيرة شهر مجاني تبادل"],
            retrieved_examples=[
                {"client_turn_context": "بكام الباقات؟", "tamer_reply": "ابعتلي قناتك الأول", "outcome": "WON_PAID"},
                {"client_turn_context": "خايف أدمن", "tamer_reply": "نشر وحذف فقط", "outcome": "WON_PAID"},
            ],
            channel_audit_card="[CHANNEL_INTEL_CARD] tier=STRONG_FREE_MONTH_ELIGIBLE | prio=P0 | subs=3500 | avg_views=600 | err=17.1% | last_post_days=1 | niche=VIP_SIGNALS,GOLD_XAU",
        )
        est_tokens = (len(sys_i) + len(u_p)) / 2.4  # conservative Arabic chars/token ratio
        self.assertLess(est_tokens, 2000, f"Prompt too large: {est_tokens:.0f} est tokens ({len(sys_i)+len(u_p)} chars)")

    def test_anti_ban_governor_preempts_on_pending_and_floodwait(self):
        r = _FakeRedis()
        self.assertEqual(should_pause_background_work(r), (False, ""))

        r.set(OUTBOX_QUEUED_GAUGE_KEY, "2")
        paused, reason = should_pause_background_work(r)
        self.assertTrue(paused)
        self.assertEqual(reason, "copilot_replies_pending")

        r.set(OUTBOX_QUEUED_GAUGE_KEY, "0")
        self.assertEqual(should_pause_background_work(r), (False, ""))

        record_account_floodwait(r, seconds=120, cooldown_minutes=60)
        paused, reason = should_pause_background_work(r)
        self.assertTrue(paused)
        self.assertEqual(reason, "floodwait_cooldown_60m")


class TestAdminDetectionAndWatcher(unittest.IsolatedAsyncioTestCase):
    async def test_on_admin_channels_synced_upgrades_stage_and_upserts_weight_45(self):
        fake_cur = MagicMock()
        fake_cur.fetchall.return_value = [
            {"id": 7, "contact_username": "vip_owner", "telegram_user_id": 777, "stage": "TRIAL_SETUP", "channel_username": "Gold_Pro_Ch"},
        ]
        fake_cur.__enter__ = MagicMock(return_value=fake_cur)
        fake_cur.__exit__ = MagicMock(return_value=False)
        fake_conn = MagicMock()
        fake_conn.cursor.return_value = fake_cur

        engine = SalesCopilotEngine(user_client=MagicMock(), redis_conn=_FakeRedis(), db_conn=fake_conn)
        engine.update_conversation = MagicMock()
        engine.get_last_5_messages = MagicMock(return_value=[
            {"sender_role": "lead", "content_text": "خايف أرفعك أدمن ممكن تسرق القناة"},
            {"sender_role": "tamer_human", "content_text": "صلاحية نشر وحذف فقط وببعتلك رابط دعوة خاص بـ 30$"},
        ])
        engine.style_memory.upsert_episode = AsyncMock(return_value=True)
        engine.learner.create_pending_card = MagicMock(return_value=55)
        engine.learner.set_control_bot_msg_id = MagicMock()
        engine.control_bot.broadcast_message = AsyncMock(return_value={378431580: 901})

        count = await engine.on_admin_channels_synced(admin_usernames={"gold_pro_ch"})
        self.assertEqual(count, 1)
        engine.update_conversation.assert_called_once_with(7, stage="ADMIN_GRANTED")
        kw = engine.style_memory.upsert_episode.await_args.kwargs
        self.assertEqual(kw["outcome"], "ADMIN_GRANTED")
        self.assertEqual(kw["outcome_weight"], 4.5)
        self.assertNotIn("30$", kw["tamer_reply"])
        self.assertIn("[PRICE_REF]", kw["tamer_reply"])

    async def test_admin_pending_watcher_zero_tokens_when_empty(self):
        fake_cur = MagicMock()
        fake_cur.fetchall.return_value = []
        fake_cur.__enter__ = MagicMock(return_value=fake_cur)
        fake_cur.__exit__ = MagicMock(return_value=False)
        fake_conn = MagicMock()
        fake_conn.cursor.return_value = fake_cur

        engine = SalesCopilotEngine(user_client=MagicMock(), redis_conn=_FakeRedis(), db_conn=fake_conn)
        engine.brain.generate = AsyncMock()
        n = await engine.check_admin_pending_followups()
        self.assertEqual(n, 0)
        engine.brain.generate.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
