"""
tests/test_copilot_v2_upgrade.py
Comprehensive unit tests for AI Sales Copilot V2:
- Legacy price normalizer ([PRICE_REF]) & multi-bubble turn grouping
- StyleMemoryStore L2 cosine ranking, language filter, weight=5.0 owner override
- ChannelAutoAuditor extraction, tier classification, Redis cache, zero-PII audit card
- GeminiSalesBrain V2 prompt budget (<1800 est tokens), Style-RAG Top-4, Audit Card
- Closed-loop auto-learning hook on owner edit
"""

import asyncio
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.sales_copilot.channel_auditor import (
    ChannelAutoAuditor,
    classify_channel_tier,
    extract_channel_targets,
    format_anonymized_card,
)
from app.sales_copilot.config_store import CopilotConfigStore
from app.sales_copilot.copilot_engine import SalesCopilotEngine, merge_messages_into_turns
from app.sales_copilot.gemini_sales_brain import GeminiSalesBrain
from app.sales_copilot.intent_router import IntentRouter
from app.sales_copilot.style_memory import StyleMemoryStore, cosine_similarity, l2_normalize
from scripts.mine_tamer_chats import group_chat_into_turns, normalize_legacy_prices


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


class TestCopilotV2MiningAndTurns(unittest.TestCase):
    def test_normalize_legacy_prices_prevents_old_offer_poisoning(self):
        raw = "كنت بعمل نشر خارجي بـ 20$ أو 80$ أو $100 دولار وعرض 0.00$ وباقة 520 جنيه"
        norm = normalize_legacy_prices(raw)
        self.assertNotIn("20$", norm)
        self.assertNotIn("80$", norm)
        self.assertNotIn("$100", norm)
        self.assertNotIn("0.00$", norm)
        self.assertNotIn("520 جنيه", norm)
        self.assertIn("[PRICE_REF]", norm)

    def test_group_chat_into_turns_preserves_multi_bubble(self):
        msgs = [
            {"role": "lead", "text": "سلام"},
            {"role": "lead", "text": "بكام الإعلان؟"},
            {"role": "tamer", "text": "أهلاً يغالي"},
            {"role": "tamer", "text": "ابعتلي قناتك الأول"},
            {"role": "lead", "text": "https://t.me/gold_test"},
        ]
        turns = group_chat_into_turns(msgs)
        self.assertEqual(len(turns), 3)
        self.assertEqual(turns[0]["bubble_count"], 2)
        self.assertTrue(turns[0]["is_multi_bubble"])
        self.assertEqual(turns[1]["role"], "tamer")
        self.assertTrue(turns[1]["is_multi_bubble"])

    def test_merge_messages_into_turns_retains_5_full_turns_despite_bursts(self):
        raw = []
        for i in range(6):
            role = "lead" if i % 2 == 0 else "tamer_human"
            raw.append({"sender_role": role, "content_text": f"t{i}_a"})
            raw.append({"sender_role": role, "content_text": f"t{i}_b"})
        merged = merge_messages_into_turns(raw, max_turns=5)
        self.assertEqual(len(merged), 5)
        self.assertIn("t1_a\nt1_b", merged[0]["content_text"])
        self.assertIn("t5_a\nt5_b", merged[-1]["content_text"])
        self.assertEqual(merged[-1]["bubble_count"], 2)


class TestStyleMemoryRAG(unittest.IsolatedAsyncioTestCase):
    def test_cosine_ranking_language_filter_and_owner_weight_override(self):
        mem = StyleMemoryStore()
        q = l2_normalize([1.0, 0.0, 0.0, 0.0])
        mem._cache_loaded_at = 10**12
        mem._cache_rows = [
            {
                "client_turn_context": "السعر غالي (mined)",
                "tamer_reply": "رد قديم منجم",
                "intent_tag": "PRICE_OBJECTION",
                "language": "ar_eg",
                "outcome": "WON_TRIAL",
                "outcome_weight": 2.0,
                "is_multi_bubble": False,
                "source": "mined_chat",
                "embedding": l2_normalize([0.99, 0.1, 0.0, 0.0]),
            },
            {
                "client_turn_context": "السعر غالي (owner)",
                "tamer_reply": "رد تامر المعتمد الجديد",
                "intent_tag": "PRICE_OBJECTION",
                "language": "ar_eg",
                "outcome": "OWNER_GOLD",
                "outcome_weight": 5.0,
                "is_multi_bubble": True,
                "source": "owner_edit",
                "embedding": l2_normalize([0.96, 0.2, 0.0, 0.0]),
            },
            {
                "client_turn_context": "Too expensive",
                "tamer_reply": "Flexible weekly plan available",
                "intent_tag": "PRICE_OBJECTION",
                "language": "en",
                "outcome": "WON_PAID",
                "outcome_weight": 3.0,
                "is_multi_bubble": False,
                "source": "mined_chat",
                "embedding": l2_normalize([1.0, 0.0, 0.0, 0.0]),
            },
        ]
        # Owner GOLD (weight=5.0) MUST outrank mined episode even with slightly lower raw cosine!
        ranked_ar = mem.rank_candidates(q, language="ar_eg", intent_tag="PRICE_OBJECTION", top_k=2)
        self.assertEqual(ranked_ar[0]["source"], "owner_edit")
        self.assertEqual(ranked_ar[0]["outcome_weight"], 5.0)
        self.assertEqual(ranked_ar[1]["source"], "mined_chat")
        self.assertTrue(all(x["language"] == "ar_eg" for x in ranked_ar))

        # English query MUST put English match first
        ranked_en = mem.rank_candidates(q, language="en", intent_tag="PRICE_OBJECTION", top_k=1)
        self.assertEqual(ranked_en[0]["language"], "en")
        self.assertAlmostEqual(cosine_similarity(q, q), 1.0, places=5)


class TestChannelAutoAuditor(unittest.IsolatedAsyncioTestCase):
    def test_extract_targets_ignores_self_and_bots(self):
        txt = "دي قناتي https://t.me/gold_signals_vip وبكلمك من @my_owner_ch مش @tamerads1 ولا @helper_bot"
        targets = extract_channel_targets(txt)
        self.assertEqual(targets, ["gold_signals_vip", "my_owner_ch"])

    def test_tier_classification_and_zero_pii_card(self):
        self.assertEqual(classify_channel_tier(3500, 600, 17.1, 1), "STRONG_FREE_MONTH_ELIGIBLE")
        self.assertEqual(classify_channel_tier(1200, 150, 12.5, 2), "MEDIUM_WEEK_TRIAL_ONLY")
        self.assertEqual(classify_channel_tier(200, 20, 10.0, 30), "WEAK_PREPAID_ONLY")
        card = format_anonymized_card({
            "channel_tier": "STRONG_FREE_MONTH_ELIGIBLE",
            "subscribers": 3500,
            "avg_views_last_10": 600,
            "err_percent": 17.1,
            "days_since_last_post": 1,
            "username": "SECRET_HANDLE_NEVER_SHOW",
        })
        self.assertIn("ملخص فحص القناة المسبق", card)
        self.assertIn("قناة قوية جداً ونشطة", card)
        self.assertNotIn("STRONG_FREE_MONTH_ELIGIBLE", card)
        self.assertNotIn("SECRET_HANDLE_NEVER_SHOW", card)
        self.assertNotIn("t.me", card)

    async def test_audit_uses_redis_cache_without_rehitting_telethon(self):
        auditor = ChannelAutoAuditor()
        r = _FakeRedis()
        cached_payload = {
            "subscribers": 4000,
            "avg_views_last_10": 700.0,
            "err_percent": 17.5,
            "days_since_last_post": 0,
            "channel_tier": "STRONG_FREE_MONTH_ELIGIBLE",
            "audit_card": "[CHANNEL_AUDIT_CARD] tier=STRONG_FREE_MONTH_ELIGIBLE | subs=4000 | avg_views=700.0 | err=17.5% | last_post_days=0",
        }
        auditor._set_cached(r, "vip_gold_ch", cached_payload)
        client = MagicMock()
        client.get_entity = AsyncMock()
        res = await auditor.audit_from_message(client, "https://t.me/vip_gold_ch", redis_conn=r)
        self.assertEqual(res["channel_tier"], "STRONG_FREE_MONTH_ELIGIBLE")
        client.get_entity.assert_not_awaited()


class TestV2BrainAndClosedLoop(unittest.IsolatedAsyncioTestCase):
    async def test_v2_prompt_injects_rag_and_audit_card_and_drops_duplicate_snippet(self):
        store = CopilotConfigStore()
        store.skill_md = "# Skill V2\n- 30$ exchange | 50$ external | 520 EGP/wk"
        store.decision_matrix_md = "# Matrix\nSTRONG -> free month exchange"
        store.style_fingerprint_md = "# FP\nEgyptian short 1-3 lines"
        router = IntentRouter(store)
        brain = GeminiSalesBrain(store, router)
        dec = router.route("دي قناتي https://t.me/secret_ch")

        sys_i, u_p, _ = brain.build_prompt(
            decision=dec,
            current_stage="INQUIRY",
            latest_lead_message="دي قناتي https://t.me/secret_ch",
            recent_messages=[{"sender_role": "lead", "content_text": "دي قناتي https://t.me/secret_ch"}],
            retrieved_examples=[
                {
                    "client_turn_context": "دي قناتي",
                    "tamer_reply": "قناتك حلوة نشتغل شهر مجاني تبادل",
                    "outcome": "WON_PAID",
                    "is_multi_bubble": True,
                }
            ],
            channel_audit_card="[CHANNEL_INTEL_CARD] tier=STRONG_FREE_MONTH_ELIGIBLE | prio=P0 | subs=4200 | avg_views=750.0 | err=17.8% | last_post_days=1 | niche=VIP_SIGNALS,GOLD_XAU",
        )
        self.assertIn("Skill V2", sys_i)
        self.assertIn("Decision Matrix", sys_i)
        self.assertIn("Style Fingerprint", sys_i)
        self.assertIn("توصيات VIP", sys_i)
        self.assertNotIn("VIP_SIGNALS", sys_i)
        self.assertIn("Ref RAG (style only", sys_i)
        self.assertNotIn("secret_ch", sys_i)
        self.assertNotIn("secret_ch", u_p)
        # Compact prompt size stays well below 1700 estimated tokens
        self.assertLess((len(sys_i) + len(u_p)) / 3.0, 1700)

    async def test_closed_loop_edit_upserts_weight_5_into_style_memory(self):
        engine = SalesCopilotEngine(user_client=MagicMock(), redis_conn=_FakeRedis(), db_conn=None)
        engine.learner.get_card = MagicMock(return_value={
            "id": 10, "conversation_id": 1, "trigger_message_text": "السعر غالي",
            "detected_intent": "PRICE_OBJECTION", "control_bot_msg_id": 99,
        })
        engine.get_conversation_by_id = MagicMock(return_value={
            "id": 1, "contact_username": "owner_x", "telegram_user_id": 555,
        })
        engine.outbox.enqueue = MagicMock(return_value={"id": 7, "queue_position": 1, "eta_seconds": 60})
        engine.learner.resolve_card = MagicMock()
        engine.style_memory.upsert_episode = AsyncMock(return_value=True)
        engine.control_bot.sync_card_messages = AsyncMock()

        await engine._handle_bot_edit_text(10, "ممكن نبدأ بأسبوع 520 جنيه يغالي", chat_id=378431580)
        engine.style_memory.upsert_episode.assert_awaited_once()
        kw = engine.style_memory.upsert_episode.await_args.kwargs
        self.assertEqual(kw["outcome"], "OWNER_GOLD")
        self.assertEqual(kw["outcome_weight"], 5.0)
        self.assertEqual(kw["source"], "owner_edit")


if __name__ == "__main__":
    unittest.main()
