"""
tests/test_copilot_e2e_workflow.py
Exhaustive end-to-end workflow test suite using a RealDictCursor-emulating DB fake
(catches dict-row bugs like KeyError: 0 that plain mocks miss!).
Compatible with both pytest and unittest discovery inside worker_validator.
"""

import asyncio
import datetime
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.sales_copilot.bot_ui import MENU_BUTTON_MAP
from app.sales_copilot.copilot_engine import SalesCopilotEngine
from app.sales_copilot.feedback_learner import FeedbackLearner


class _FakeRedis:
    def __init__(self):
        self.kv = {}
        self.hashes = {}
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

    def hset(self, k, mapping=None):
        self.hashes.setdefault(k, {}).update(mapping or {})

    def hgetall(self, k):
        return dict(self.hashes.get(k, {}))

    def expire(self, k, ttl):
        return True


class _RealDictFakeCursor:
    """Always returns dicts (like validator.py's RealDictCursor default)."""

    def __init__(self, db):
        self.db = db
        self._last_one = None
        self._last_all = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        s = " ".join(sql.split()).lower()
        params = tuple(params or ())
        self._last_one = None
        self._last_all = []

        if "insert into ai_reply_feedback" in s and "taught_manual" in s:
            fid = self.db.next_fb_id
            self.db.next_fb_id += 1
            row = {
                "id": fid,
                "conversation_id": None,
                "trigger_message_text": params[0],
                "detected_intent": params[1],
                "stage": "LEARNED",
                "route_mode": "manual_teach",
                "coach_tip": None,
                "decision": "taught_manual",
                "final_sent_text": params[2],
                "was_edited": True,
                "did_pin": False,
                "control_bot_msg_id": None,
                "resolved_at": "2026-12-22",
            }
            self.db.feedback[fid] = row
            self._last_one = {"id": fid}
        elif "insert into ai_reply_feedback" in s and "'pending'" in s:
            fid = self.db.next_fb_id
            self.db.next_fb_id += 1
            row = {
                "id": fid,
                "conversation_id": params[0],
                "trigger_message_text": params[1],
                "detected_intent": params[2],
                "stage": params[3],
                "route_mode": params[4],
                "coach_tip": params[5],
                "option_1": params[6],
                "option_1_action": params[7],
                "option_1_pin": params[8],
                "option_2": params[9],
                "option_2_action": params[10],
                "option_2_pin": params[11],
                "option_3": params[12],
                "option_3_action": params[13],
                "option_3_pin": params[14],
                "guardrail_warning": params[15],
                "decision": "pending",
                "final_sent_text": None,
                "was_edited": False,
                "did_pin": False,
                "model_used": params[16],
                "thinking_level": params[17],
                "input_tokens": params[18],
                "cached_tokens": params[19],
                "output_tokens": params[20],
                "estimated_cost_usd": params[21],
                "control_bot_msg_id": None,
            }
            self.db.feedback[fid] = row
            self._last_one = {"id": fid}
        elif "update ai_reply_feedback set decision = 'superseded'" in s:
            cid = params[0]
            res = []
            for r in self.db.feedback.values():
                if r["conversation_id"] == cid and r["decision"] == "pending":
                    r["decision"] = "superseded"
                    res.append({"control_bot_msg_id": r["control_bot_msg_id"]})
            self._last_all = res
        elif "update ai_reply_feedback set control_bot_msg_id" in s:
            mid, fid = params
            if fid in self.db.feedback:
                self.db.feedback[fid]["control_bot_msg_id"] = mid
        elif "update ai_reply_feedback set decision = %s" in s and "and decision = 'pending'" in s:
            dec, final_txt, was_ed, did_pin, fid = params
            r = self.db.feedback.get(fid)
            if r and r.get("decision") == "pending":
                r["decision"] = dec
                r["final_sent_text"] = final_txt
                r["was_edited"] = was_ed
                r["did_pin"] = did_pin
                self._last_one = {"id": fid}
            else:
                self._last_one = None
        elif "update ai_reply_feedback set decision = %s" in s:
            dec, final_txt, was_ed, did_pin, rej_reason, fid = params
            if fid in self.db.feedback:
                r = self.db.feedback[fid]
                r["decision"] = dec
                r["final_sent_text"] = final_txt
                r["was_edited"] = was_ed
                r["did_pin"] = did_pin
        elif "select decision from ai_reply_feedback where id = %s" in s:
            fid = params[0]
            if fid in self.db.feedback:
                self._last_one = {"decision": self.db.feedback[fid]["decision"]}
        elif "delete from ai_reply_feedback where id = %s" in s:
            self.db.feedback.pop(params[0], None)
        elif "update ai_reply_feedback set was_edited = false" in s:
            fid = params[0]
            if fid in self.db.feedback:
                self.db.feedback[fid]["was_edited"] = False
                self.db.feedback[fid]["decision"] = "deleted"
        elif "select * from ai_reply_feedback where id = %s" in s:
            r = self.db.feedback.get(params[0])
            self._last_one = dict(r) if r else None
        elif "where was_edited = true" in s:
            rows = [dict(r) for r in self.db.feedback.values() if r.get("was_edited") and r.get("final_sent_text")]
            rows.reverse()
            self._last_all = rows[: params[-1]] if params else rows
        elif "where af.decision = 'pending'" in s:
            rows = [dict(r) for r in self.db.feedback.values() if r["decision"] == "pending"]
            self._last_all = rows
        elif "count(*) as total_cards" in s:
            vals = list(self.db.feedback.values())
            self._last_one = {
                "total_cards": len(vals),
                "unedited_sent": sum(1 for r in vals if r["decision"] in ("sent_opt_1", "sent_opt_2", "sent_opt_3")),
                "edited_sent": sum(1 for r in vals if r["decision"] == "edited"),
                "taught_manual_count": sum(1 for r in vals if r["decision"] == "taught_manual"),
                "rejected": sum(1 for r in vals if r["decision"] == "rejected"),
                "pending": sum(1 for r in vals if r["decision"] == "pending"),
                "zero_token_cards": sum(1 for r in vals if r.get("route_mode") == "zero_token"),
                "total_input_tokens": sum(int(r.get("input_tokens") or 0) for r in vals),
                "total_cached_tokens": sum(int(r.get("cached_tokens") or 0) for r in vals),
                "total_output_tokens": sum(int(r.get("output_tokens") or 0) for r in vals),
                "total_cost_usd": sum(float(r.get("estimated_cost_usd") or 0.0) for r in vals),
            }
        elif "group by stage, mode" in s:
            self._last_all = []
        elif "insert into lead_conversations" in s:
            cid = self.db.next_conv_id
            self.db.next_conv_id += 1
            self.db.convs[cid] = {
                "id": cid,
                "contact_username": params[0],
                "telegram_user_id": 70000 + cid,
                "stage": "POST_OFFER",
                "mode": "copilot",
                "ai_turn_count": 0,
                "pinned_message_text": None,
                "summary_notes": None,
                "channel_username": None,
            }
        elif "from lead_conversations lc" in s and "where lc.id = %s" in s:
            r = self.db.convs.get(params[0])
            self._last_one = dict(r) if r else None
        elif "from lead_conversations lc" in s:
            self._last_all = [dict(r) for r in self.db.convs.values()]
        elif "update lead_conversations set" in s:
            cid = params[-1]
            if cid in self.db.convs:
                if "pinned_message_text = %s" in s:
                    self.db.convs[cid]["pinned_message_text"] = params[0]
                if "mode = %s" in s:
                    self.db.convs[cid]["mode"] = params[0]
                if "stage = %s" in s:
                    self.db.convs[cid]["stage"] = params[0]
        elif "insert into conversation_messages" in s:
            pass
        elif "from conversation_messages" in s:
            self._last_all = []
        # ── copilot_scheduled_sends emulation ──
        elif "select count(*) as cnt, max(scheduled_for) as max_ts from copilot_scheduled_sends" in s:
            queued = [r for r in self.db.outbox.values() if r["status"] in ("queued", "staged_dry_run")]
            self._last_one = {
                "cnt": len(queued),
                "max_ts": max((r["scheduled_for"] for r in queued), default=None),
            }
        elif "insert into copilot_scheduled_sends" in s:
            qid = self.db.next_q_id
            self.db.next_q_id += 1
            st_val = params[10] if len(params) > 10 else "queued"
            self.db.outbox[qid] = {
                "id": qid,
                "conversation_id": params[0],
                "feedback_id": params[1],
                "telegram_user_id": params[2],
                "contact_username": params[3],
                "message_text": params[4],
                "secondary_bubble": params[5],
                "should_pin": params[6],
                "opt_action": params[7],
                "was_edited": params[8],
                "scheduled_for": params[9],
                "status": st_val,
                "error_message": None,
            }
            self._last_one = {"id": qid}
        elif "from copilot_scheduled_sends" in s and "status in ('queued', 'staged_dry_run')" in s and "select count(*)" not in s:
            rows = [dict(r) for r in self.db.outbox.values() if r["status"] in ("queued", "staged_dry_run")]
            rows.sort(key=lambda r: (0 if r["status"] == "queued" else 1, r["scheduled_for"]))
            self._last_all = rows[: params[0]] if params else rows
        elif "from copilot_scheduled_sends where status = 'queued' order by" in s:
            rows = [dict(r) for r in self.db.outbox.values() if r["status"] == "queued"]
            rows.sort(key=lambda r: r["scheduled_for"])
            self._last_all = rows[: params[0]] if params else rows
        elif "select count(*) as cnt from copilot_scheduled_sends where status in ('queued', 'staged_dry_run')" in s:
            self._last_one = {"cnt": sum(1 for r in self.db.outbox.values() if r["status"] in ("queued", "staged_dry_run"))}
        elif "select count(*) as cnt from copilot_scheduled_sends where status = 'queued'" in s:
            self._last_one = {"cnt": sum(1 for r in self.db.outbox.values() if r["status"] == "queued")}
        elif "select count(*) as cnt from copilot_scheduled_sends where status = 'staged_dry_run'" in s:
            self._last_one = {"cnt": sum(1 for r in self.db.outbox.values() if r["status"] == "staged_dry_run")}
        elif "update copilot_scheduled_sends set status = 'cancelled'" in s and "where id = %s" in s:
            reason, qid = params
            r = self.db.outbox.get(qid)
            if r and r["status"] in ("queued", "staged_dry_run"):
                r["status"] = "cancelled"
                r["error_message"] = reason
                self._last_one = {"id": qid}
        elif "update copilot_scheduled_sends set status = 'cancelled'" in s and "where conversation_id = %s" in s:
            reason, cid = params
            res = []
            for r in self.db.outbox.values():
                if r["conversation_id"] == cid and r["status"] in ("queued", "staged_dry_run"):
                    r["status"] = "cancelled"
                    r["error_message"] = reason
                    res.append({"id": r["id"]})
            self._last_all = res
        elif "update copilot_scheduled_sends set status = 'cancelled'" in s and "where status = 'staged_dry_run'" in s:
            reason = params[0]
            res = []
            for r in self.db.outbox.values():
                if r["status"] == "staged_dry_run":
                    r["status"] = "cancelled"
                    r["error_message"] = reason
                    res.append({"id": r["id"]})
            self._last_all = res
        elif "update copilot_scheduled_sends set status = 'cancelled'" in s:
            reason = params[0]
            res = []
            for r in self.db.outbox.values():
                if r["status"] in ("queued", "staged_dry_run"):
                    r["status"] = "cancelled"
                    r["error_message"] = reason
                    res.append({"id": r["id"]})
            self._last_all = res
        elif "update copilot_scheduled_sends set scheduled_for = now()" in s:
            qid = params[0]
            r = self.db.outbox.get(qid)
            if r and r["status"] == "queued":
                r["scheduled_for"] = datetime.datetime.utcnow() - datetime.timedelta(seconds=1)
                self._last_one = {"id": qid}
        elif "update copilot_scheduled_sends set status = 'sending'" in s:
            now = datetime.datetime.utcnow()
            due = [r for r in self.db.outbox.values() if r["status"] == "queued" and r["scheduled_for"] <= now]
            due.sort(key=lambda r: r["scheduled_for"])
            if due:
                due[0]["status"] = "sending"
                self._last_one = dict(due[0])
        elif "update copilot_scheduled_sends set status = 'sent'" in s:
            qid = params[0]
            if qid in self.db.outbox:
                self.db.outbox[qid]["status"] = "sent"
        elif "update copilot_scheduled_sends set status = 'failed'" in s:
            err, qid = params
            if qid in self.db.outbox:
                self.db.outbox[qid]["status"] = "failed"
                self.db.outbox[qid]["error_message"] = err

    def fetchone(self):
        return self._last_one

    def fetchall(self):
        return self._last_all


class _RealDictFakeConn:
    def __init__(self):
        self.feedback = {}
        self.convs = {}
        self.outbox = {}
        self.next_fb_id = 1
        self.next_conv_id = 1
        self.next_q_id = 1

    def cursor(self, cursor_factory=None):
        return _RealDictFakeCursor(self)

    def commit(self):
        pass


class TestCopilotE2EWorkflow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = _RealDictFakeConn()
        self.redis = _FakeRedis()
        self.engine = SalesCopilotEngine(
            user_client=MagicMock(),
            redis_conn=self.redis,
            db_conn=self.conn,
        )
        self.engine.control_bot.owner_ids = [378431580, 5626871252]
        self.engine.control_bot.token = "123:test"
        self.sent_msgs = []
        self.edited_msgs = []

        async def _fake_send(text, reply_markup=None, disable_notification=False, chat_id=None, parse_mode="HTML"):
            mid = len(self.sent_msgs) + 1
            self.sent_msgs.append({"chat_id": chat_id, "text": text, "kb": reply_markup, "mid": mid})
            return mid

        async def _fake_edit(message_id, text, reply_markup=None, chat_id=None, parse_mode="HTML"):
            self.edited_msgs.append({"chat_id": chat_id, "mid": message_id, "text": text, "kb": reply_markup})

        self.engine.control_bot.send_message = _fake_send
        self.engine.control_bot.edit_message_text = _fake_edit
        self.engine.control_bot.answer_callback = AsyncMock()
        self.engine.control_bot.edit_reply_markup = AsyncMock()

    async def test_realdictcursor_full_feedback_lifecycle(self):
        learner = self.engine.learner
        fid = learner.add_taught_example("لا شكرا مش مهتم", "طيبب اتعاملت مع تبادل قبل كده؟", "DECLINE_FIRM")
        self.assertEqual(fid, 1)

        st = learner.get_stats()
        self.assertEqual(st["taught_manual_count"], 1)
        self.assertEqual(st["edited_sent"], 0)
        self.assertEqual(st["total_learned"], 1)
        self.assertEqual(st["acceptance_rate_pct"], 0.0)

        pid = learner.create_pending_card(
            conversation_id=99,
            trigger_message_text="بكام؟",
            detected_intent="RATE_CARD_ASK",
            stage="PRICE_NEGOTIATION",
            route_mode="zero_token",
            coach_tip="tip",
            options=[{"text": "opt1", "action_tag": "NONE", "should_pin": True}],
        )
        learner.set_control_bot_msg_id(pid, 501)
        superseded = learner.supersede_pending_cards(99)
        self.assertEqual(superseded, [501])

        self.assertTrue(learner.delete_correction(fid))
        self.assertEqual(learner.get_recent_edits_full(10), [])

    async def test_exact_screenshot_flow_simulate_teach_resimulate(self):
        bot = self.engine.control_bot
        captured_prompts = []

        async def _fake_gemini(api_key, system_instruction, user_prompt, thinking_level, model_name=None):
            joined = (
                "\n".join(str(t.get("text", "")) for t in user_prompt)
                if isinstance(user_prompt, list)
                else str(user_prompt)
            )
            captured_prompts.append(system_instruction + "\n" + joined)
            return (
                {
                    "detected_intent": "DECLINE_FIRM",
                    "suggested_stage": "DECLINED",
                    "updated_summary": "العميل غير مهتم حالياً",
                    "coach_tip": "افتح باب تجربة سريعة بلطف",
                    "option_1": {"text": "طيب حضرتك اتعاملت مع تبادل قبل كدة؟ عندنا تجربة مجانية أسبوع 🤝", "action_tag": "NONE", "should_pin": False},
                    "option_2": {"text": "ولا يهمك يغالي، تحت أمرك في أي وقت ❤️", "action_tag": "MARK_DECLINED", "should_pin": False},
                    "option_3": {"text": "بالتوفيق لقناتك ولو احتجتني أنا موجود 🤝", "action_tag": "MARK_DECLINED", "should_pin": False},
                },
                900,
                0,
                180,
            )

        with patch.dict(os.environ, {"GEMINI_API_KEY": "AQ.fake"}), patch.object(
            self.engine.brain, "_call_gemini", side_effect=_fake_gemini
        ):
            # 1. Start simulator via /test command
            await bot.handle_update({"message": {"from": {"id": 378431580}, "chat": {"id": 378431580}, "text": "/test"}})
            self.assertEqual(bot.get_chat_state(378431580)["mode"], "simulate")

            # 2. Simulate nuanced objection -> MUST call real AI (explicit rejections are 0-token DNC fast-path!)
            await bot.handle_update({"message": {"from": {"id": 378431580}, "chat": {"id": 378431580}, "text": "محتاج أفكر شوية الأول"}})
            self.assertIn("DECLINE_FIRM", self.sent_msgs[-1]["text"])
            self.assertIn("gemini-helium", self.sent_msgs[-1]["text"])

            # 3. Tap [✏️ علّمه رد أحسن]
            await bot.handle_update({
                "callback_query": {
                    "id": "c1",
                    "from": {"id": 378431580},
                    "data": "sc:sim:teach",
                    "message": {"message_id": 1, "chat": {"id": 378431580}},
                }
            })
            self.assertEqual(bot.get_chat_state(378431580)["mode"], "teach_a")

            # 4. Submit ideal reply -> MUST save cleanly & confirm in Telegram!
            ideal = "طيب حضرتك اتعاملت مع تبادل قبل كدة؟ لو حابب تاخد فكرة عندنا عرض مجاني للتجربة"
            await bot.handle_update({"message": {"from": {"id": 378431580}, "chat": {"id": 378431580}, "text": ideal}})
            self.assertIn("تم الحفظ بنجاح", self.sent_msgs[-1]["text"])
            self.assertEqual(len(self.conn.feedback), 1)

            # 5. Re-simulate same message -> Gemini prompt MUST receive Tamer's taught edit!
            await bot.handle_update({"message": {"from": {"id": 378431580}, "chat": {"id": 378431580}, "text": "/test"}})
            await bot.handle_update({"message": {"from": {"id": 378431580}, "chat": {"id": 378431580}, "text": "محتاج أفكر شوية الأول"}})
            self.assertIn("طيب حضرتك اتعاملت مع تبادل قبل كدة", captured_prompts[-1])
            self.assertIn("طيب حضرتك اتعاملت مع تبادل قبل كدة", self.sent_msgs[-1]["text"])

    async def test_all_commands_menus_and_chat_management(self):
        bot = self.engine.control_bot
        for label in MENU_BUTTON_MAP.keys():
            self.assertTrue(await bot.handle_update({"message": {"from": {"id": 378431580}, "chat": {"id": 378431580}, "text": label}}))

        for cmd in ("/start", "/inbox", "/chats", "/learn", "/test", "/stats", "/settings", "/status", "/reload_playbook", "/distill"):
            self.assertTrue(await bot.handle_update({"message": {"from": {"id": 5626871252}, "chat": {"id": 5626871252}, "text": cmd}}))

        # Enroll -> open -> pin -> pause -> resume -> close
        await bot.handle_update({"callback_query": {"id": "e1", "from": {"id": 378431580}, "data": "sc:enroll:start", "message": {"message_id": 1, "chat": {"id": 378431580}}}})
        await bot.handle_update({"message": {"from": {"id": 378431580}, "chat": {"id": 378431580}, "text": "@sample_trader"}})
        self.assertEqual(len(self.conn.convs), 1)
        cid = 1
        for action in (f"sc:chat:{cid}", f"sc:chat_pause:{cid}", f"sc:chat_resume:{cid}", f"sc:chat_close:{cid}"):
            await bot.handle_update({"callback_query": {"id": "x", "from": {"id": 378431580}, "data": action, "message": {"message_id": 1, "chat": {"id": 378431580}}}})
        self.assertEqual(self.conn.convs[cid]["stage"], "CLOSED_WON")

        # Learning center buttons
        for action in ("sc:learn:edits", "sc:learn:templates", "sc:learn:distill", "sc:learn:reload"):
            await bot.handle_update({"callback_query": {"id": "l", "from": {"id": 378431580}, "data": action, "message": {"message_id": 1, "chat": {"id": 378431580}}}})

        # Settings toggle
        self.redis.set("copilot:enabled", "true")
        self.redis.set("copilot:dry_run", "true")
        await bot.handle_update({"callback_query": {"id": "s1", "from": {"id": 378431580}, "data": "sc:set:live_ask", "message": {"message_id": 1, "chat": {"id": 378431580}}}})
        await bot.handle_update({"callback_query": {"id": "s2", "from": {"id": 378431580}, "data": "sc:set:live_confirm", "message": {"message_id": 1, "chat": {"id": 378431580}}}})
        self.assertEqual(self.redis.get("copilot:dry_run"), "false")
        await bot.handle_update({"callback_query": {"id": "s3", "from": {"id": 378431580}, "data": "sc:set:dry_on", "message": {"message_id": 1, "chat": {"id": 378431580}}}})
        self.assertEqual(self.redis.get("copilot:dry_run"), "true")

    async def test_suggestion_card_actions_and_crash_resilience(self):
        bot = self.engine.control_bot
        self.conn.convs[1] = {
            "id": 1, "contact_username": "lead_vip", "telegram_user_id": 888,
            "stage": "PAYMENT_VERIFY", "mode": "copilot", "ai_turn_count": 0,
            "pinned_message_text": "30$", "summary_notes": "مهتم", "channel_username": "gold_vip",
        }
        fid = self.engine.learner.create_pending_card(
            conversation_id=1,
            trigger_message_text="حولت",
            detected_intent="PAYMENT_CLAIM",
            stage="PAYMENT_VERIFY",
            route_mode="zero_token",
            coach_tip="راجع Binance",
            options=[
                {"text": "هراجع التحويل", "action_tag": "ALERT_TAMER_PAYMENT", "should_pin": False},
                {"text": "دقيقة", "action_tag": "NONE", "should_pin": False},
                {"text": "ابعت TxID", "action_tag": "NONE", "should_pin": False},
            ],
        )
        self.redis.set("copilot:dry_run", "true")
        await bot.handle_update({"callback_query": {"id": "a1", "from": {"id": 378431580}, "data": f"sc:open:{fid}", "message": {"message_id": 1, "chat": {"id": 378431580}}}})
        await bot.handle_update({"callback_query": {"id": "a2", "from": {"id": 378431580}, "data": f"sc:hist:{fid}", "message": {"message_id": 1, "chat": {"id": 378431580}}}})
        await bot.handle_update({"callback_query": {"id": "a3", "from": {"id": 378431580}, "data": f"sc:togglepin:{fid}", "message": {"message_id": 1, "chat": {"id": 378431580}}}})
        await bot.handle_update({"callback_query": {"id": "a4", "from": {"id": 378431580}, "data": f"sc:send:{fid}:1", "message": {"message_id": 1, "chat": {"id": 378431580}}}})
        self.assertEqual(self.conn.feedback[fid]["decision"], "sent_opt_1")

        # Force error inside _extract_authorized_chat_id notice path
        self.assertEqual(
            bot._extract_authorized_chat_id({"message": {"from": {"id": 378431580}, "chat": {"id": 378431580}, "text": "x"}}),
            378431580,
        )
        self.assertIsNone(
            bot._extract_authorized_chat_id({"message": {"from": {"id": 999999}, "chat": {"id": 999999}, "text": "x"}})
        )

    async def test_scheduled_outbox_staggering_grace_and_manual_cancel(self):
        from app.sales_copilot.scheduled_outbox import get_grace_window_sec

        bot = self.engine.control_bot
        self.assertEqual(get_grace_window_sec(self.redis), 60)

        # Change grace window live to 3 min (180s) via Settings button
        await bot.handle_update({"callback_query": {"id": "g1", "from": {"id": 378431580}, "data": "sc:set:grace:180", "message": {"message_id": 1, "chat": {"id": 378431580}}}})
        self.assertEqual(get_grace_window_sec(self.redis), 180)

        # Test LIVE staggered scheduling explicitly (DRY_RUN staging is tested separately)
        self.redis.set("copilot:dry_run", "false")
        # Enqueue 3 separate leads -> must be strictly staggered in ascending order
        q1 = self.engine.outbox.enqueue(1, 10, 101, "lead1", "رد 1")
        q2 = self.engine.outbox.enqueue(2, 11, 102, "lead2", "رد 2")
        q3 = self.engine.outbox.enqueue(3, 12, 103, "lead3", "رد 3")
        self.assertEqual((q1["queue_position"], q2["queue_position"], q3["queue_position"]), (1, 2, 3))
        self.assertLess(q1["scheduled_for"], q2["scheduled_for"])
        self.assertLess(q2["scheduled_for"], q3["scheduled_for"])

        # Bump #1 to now & pop strictly 1 due item
        self.assertTrue(self.engine.outbox.bump_to_now(q1["id"]))
        due = self.engine.outbox.pop_next_due()
        self.assertIsNotNone(due)
        self.assertEqual(due["id"], q1["id"])
        self.assertIsNone(self.engine.outbox.pop_next_due())

        # Manual reply on conversation 2 auto-cancels lead2's queued message
        cancelled = self.engine.outbox.cancel_for_conversation(2)
        self.assertEqual(cancelled, 1)
        self.assertEqual(self.conn.outbox[q2["id"]]["status"], "cancelled")

        # Queue screen + /queue command + clear all
        await bot.handle_update({"message": {"from": {"id": 378431580}, "chat": {"id": 378431580}, "text": "🗓️ الطابور المجدول"}})
        await bot.handle_update({"callback_query": {"id": "qc", "from": {"id": 378431580}, "data": "sc:q:clear", "message": {"message_id": 1, "chat": {"id": 378431580}}}})
        self.assertEqual(self.engine.outbox.count_queued(), 0)

    async def test_autoreply_race_condition_sql_guard_present(self):
        import inspect
        src = inspect.getsource(SalesCopilotEngine.lookup_or_create_conversation)
        self.assertIn("INTERVAL '30 seconds'", src)
        self.assertIn("autoreply_in_flight:", src)

    async def test_gemini_force_ai_and_automatic_failover(self):
        brain = self.engine.brain
        decision = brain.router.route("تمام")  # 100% AI mode: routes to llm_low!
        self.assertEqual(decision.route_mode, "llm_low")

        calls = []

        async def _fake_call(api_key, system_instruction, user_prompt, thinking_level, model_name=None):
            calls.append(model_name)
            if model_name == brain.model:
                raise RuntimeError("503 UNAVAILABLE")
            return (
                {
                    "detected_intent": "TRIAL_ASK",
                    "suggested_stage": "TRIAL_SETUP",
                    "updated_summary": "العميل موافق ومستني نبدأ.",
                    "coach_tip": "اطلب رابط القناة فوراً",
                    "option_1": {"text": "ابعت رابط قناتك 🤝", "action_tag": "NONE", "should_pin": False},
                    "option_2": {"text": "مصلحتنا مشتركة يغالي", "action_tag": "NONE", "should_pin": False},
                    "option_3": {"text": "نبدأ أسبوع مجاني؟", "action_tag": "NONE", "should_pin": False},
                },
                120,
                0,
                80,
            )

        brain.primary_retry_backoff_sec = 0.01
        with patch.dict(os.environ, {"GEMINI_API_KEY": "AQ.fake", "COPILOT_MODEL": "", "COPILOT_FALLBACK_MODEL": ""}), patch.object(
            brain, "_call_gemini", side_effect=_fake_call
        ):
            out = await brain.generate(
                decision=decision,
                current_stage="INQUIRY",
                latest_lead_message="تمام",
                recent_messages=[{"sender_role": "lead", "content_text": "تمام"}],
                force_ai=True,
            )
        self.assertEqual(calls, ["gemini-helium", "gemini-helium", "gemini-3.5-flash-lite"])
        self.assertEqual(out.model_used, "gemini-3.5-flash-lite")
        self.assertEqual(out.route_mode, "llm_ai")
        self.assertEqual(out.updated_summary, "العميل موافق ومستني نبدأ.")

    async def test_unread_scanner_scope_isolation_and_one_by_one_review(self):
        from app.sales_copilot.unread_scanner import UnreadLeadScanner

        scanner = UnreadLeadScanner()
        scanner.load_eligible_leads_map = MagicMock(
            return_value=(
                {101: {"lead_id": "u1", "campaign_log_id": "c1", "contact_username": "lead_one", "channel_username": "ch1"}},
                {"lead_two": {"lead_id": "u2", "campaign_log_id": "c2", "contact_username": "lead_two", "channel_username": "ch2"}},
                set(),
            )
        )
        fake_dialogs = [
            SimpleNamespace(is_user=True, unread_count=5, entity=SimpleNamespace(id=999, username="my_friend", bot=False, first_name="Friend"), message=SimpleNamespace(out=False, message="إزيك", voice=None, photo=None, date=None)),
            SimpleNamespace(is_user=True, unread_count=2, entity=SimpleNamespace(id=101, username="lead_one", bot=False, first_name="One"), message=SimpleNamespace(out=False, message="بكام الخارجي؟", voice=None, photo=None, date=None)),
            SimpleNamespace(is_user=True, unread_count=0, entity=SimpleNamespace(id=202, username="lead_two", bot=False, first_name="Two"), message=SimpleNamespace(out=False, message="مهتم بالتجربة", voice=None, photo=None, date=None)),
        ]
        self.engine.user_client = SimpleNamespace(get_dialogs=AsyncMock(return_value=fake_dialogs))
        found = await scanner.scan_unread_leads(self.engine.user_client, self.conn, filter_mode="campaign_only")
        self.assertEqual([f["username"] for f in found], ["lead_one", "lead_two"])

    async def test_ios_emoji_stripped_buttons_and_unmatched_text_fallback(self):
        from app.sales_copilot.bot_ui import resolve_menu_action

        # iPhone strips \ufe0f from emojis
        self.assertEqual(resolve_menu_action("⚙ الإعدادات"), "settings")
        self.assertEqual(resolve_menu_action("🗓 الطابور المجدول"), "queue")
        self.assertEqual(resolve_menu_action("📊 الإحصائيات"), "stats")
        self.assertEqual(resolve_menu_action("🧪 اختبار الذكاء"), "test")
        self.assertEqual(resolve_menu_action("📬 غير المقروءة"), "unread")
        self.assertEqual(resolve_menu_action("الاعدادات"), "settings")
        self.assertIsNone(resolve_menu_action("مرحبا كيف حالك"))

        # Plain text outside wizard MUST produce a visible reply (never silent!)
        self.sent_msgs.clear()
        await self.engine.control_bot.handle_update(
            {"message": {"from": {"id": 5626871252}, "chat": {"id": 5626871252}, "text": "السعر كام؟"}}
        )
        self.assertEqual(len(self.sent_msgs), 1)
        self.assertIn("وصلت رسالتك", self.sent_msgs[0]["text"])
        self.assertIn("اختبرها في محاكي الذكاء", str(self.sent_msgs[0]["kb"]))

    async def test_non_contacts_unread_excludes_saved_contacts_and_sorts_newest(self):
        import datetime
        from app.sales_copilot.unread_scanner import UnreadLeadScanner

        scanner = UnreadLeadScanner()
        scanner.load_eligible_leads_map = MagicMock(return_value=({}, {}, set()))
        t_old = datetime.datetime(2026, 12, 20, 10, 0)
        t_new = datetime.datetime(2026, 12, 22, 15, 0)

        fake_dialogs = [
            # Saved personal contact -> MUST BE EXCLUDED 100%!
            SimpleNamespace(is_user=True, unread_count=9, entity=SimpleNamespace(id=1, username="brother", bot=False, is_self=False, deleted=False, contact=True, first_name="My", last_name="Brother"), message=SimpleNamespace(out=False, message="تعالى", voice=None, photo=None, date=t_new)),
            # Bot -> EXCLUDED
            SimpleNamespace(is_user=True, unread_count=1, entity=SimpleNamespace(id=2, username="somebot", bot=True, is_self=False, deleted=False, contact=False, first_name="Bot", last_name=""), message=SimpleNamespace(out=False, message="hi", voice=None, photo=None, date=t_new)),
            # Telegram 777000 -> EXCLUDED
            SimpleNamespace(is_user=True, unread_count=1, entity=SimpleNamespace(id=777000, username="tg", bot=False, is_self=False, deleted=False, contact=False, first_name="Telegram", last_name=""), message=SimpleNamespace(out=False, message="code", voice=None, photo=None, date=t_new)),
            # Non-contact older
            SimpleNamespace(is_user=True, unread_count=1, entity=SimpleNamespace(id=10, username="old_lead", bot=False, is_self=False, deleted=False, contact=False, first_name="Mode", last_name=""), message=SimpleNamespace(out=False, message="المجموع 623", voice=None, photo=None, date=t_old)),
            # Non-contact newest
            SimpleNamespace(is_user=True, unread_count=2, entity=SimpleNamespace(id=20, username="farouk_a", bot=False, is_self=False, deleted=False, contact=False, first_name="Farouk", last_name="a"), message=SimpleNamespace(out=False, message="معايا قناتين", voice=None, photo=None, date=t_new)),
        ]

        async def _iter(limit=None, archived=False):
            for d in fake_dialogs:
                yield d

        client = MagicMock()
        client.iter_dialogs = _iter
        found = await scanner.scan_unread_leads(client, self.conn, filter_mode="non_contacts")
        self.assertEqual([x["username"] for x in found], ["farouk_a", "old_lead"])
        self.assertTrue(all(x["source_tag"] == "non_contact" for x in found))

    async def test_instructions_for_gemini_menu_persists_and_regenerates_3_options(self):
        self.conn.convs[1] = {
            "id": 1, "contact_username": "SUPPOR_T7", "telegram_user_id": 8736044173,
            "stage": "INQUIRY", "mode": "copilot", "ai_turn_count": 0,
            "pinned_message_text": None, "summary_notes": None, "channel_username": "emprator_el_gold",
        }
        fid = self.engine.learner.create_pending_card(
            conversation_id=1,
            trigger_message_text="انا اشتغلت معاك قبل كده ومتخلش حد",
            detected_intent="TRUST_OBJECTION",
            stage="INQUIRY",
            route_mode="zero_token",
            coach_tip="old",
            options=[{"text": "قالب قديم", "action_tag": "NONE", "should_pin": False}],
        )
        # 1. Tapping [✏️ تصحيح وتعليم] MUST show Option #1 Instructions for Gemini!
        self.sent_msgs.clear()
        await self.engine.control_bot.handle_update(
            {"callback_query": {"id": "e1", "from": {"id": 378431580}, "data": f"sc:edit:{fid}", "message": {"message_id": 1, "chat": {"id": 378431580}}}}
        )
        self.assertIn("Instructions for Gemini", self.sent_msgs[-1]["text"])
        self.assertIn(f"sc:edit_inst:{fid}", str(self.sent_msgs[-1]["kb"]))
        self.assertIn(f"sc:edit_raw:{fid}", str(self.sent_msgs[-1]["kb"]))

        # 2. Pick Option #1 (Instructions for Gemini)
        await self.engine.control_bot.handle_update(
            {"callback_query": {"id": "e2", "from": {"id": 378431580}, "data": f"sc:edit_inst:{fid}", "message": {"message_id": 2, "chat": {"id": 378431580}}}}
        )
        self.assertEqual(self.engine.control_bot.get_chat_state(378431580)["mode"], "edit_instruction")

        # 3. Mock Gemini & submit instruction -> saves permanently AND regenerates 3 new AI replies!
        captured = {}

        async def _fake_gen(**kwargs):
            captured["turn_instruction"] = kwargs.get("turn_instruction")
            captured["force_ai"] = kwargs.get("force_ai")
            from app.sales_copilot.gemini_sales_brain import BrainOption, BrainOutput
            return BrainOutput(
                detected_intent="TRUST_OBJECTION",
                suggested_stage="TRIAL_SETUP",
                updated_summary="عميل قديم عايز تجربة جديدة",
                coach_tip="اعتذر بهدوء وأكد العودة بقوة",
                options=[
                    BrainOption("حالياً حدّثنا نظام الشغل والنشر بالكامل وبقينا أسرع وأنظم — تحب نجرب أسبوع خفيف؟"),
                    BrainOption("ابعتلي قناتك الأول لو مناسبة نشوف أنسب خطة"),
                    BrainOption("جرب أسبوع خفيف وإن شاء الله تلاحظ الفرق بنفسك"),
                ],
                route_mode="llm_ai",
                model_used="gemini-helium",
                thinking_level="low",
                input_tokens=150,
                output_tokens=120,
            )

        from app.sales_copilot.gemini_sales_brain import CoachDistillResult
        self.engine.brain.distill_coaching_feedback = AsyncMock(
            return_value=CoachDistillResult(
                owner_ack="فهمتك — هوضّح للعميل إننا راجعين بنظام منظم بدون الإشارة لاسم أي أداة.",
                scope="both",
                distilled_rule="عند اعتراض عميل قديم على ضعف نتائج سابقة: طمّنه إن النظام اتحدث حالياً واقترح تجربة أسبوع خفيف.",
                deactivate_rule_ids=[],
                rewrite_directive="طمّن العميل إن النظام اتحدث حالياً وبرامج النشر منظمة، واقترح أسبوع خفيف.",
                model_used="gemini-3.8-flash",
                used_fallback=False,
            )
        )
        self.engine.learner.add_gemini_instruction = MagicMock(return_value=42)
        self.engine.learner.get_active_instructions = MagicMock(return_value=["ابعتلي قناتك الأول"])
        self.engine.learner.get_active_instructions_detailed = MagicMock(return_value=[])
        self.engine.brain.generate = AsyncMock(side_effect=_fake_gen)
        self.sent_msgs.clear()

        await self.engine.control_bot.handle_update(
            {"message": {"from": {"id": 378431580}, "chat": {"id": 378431580}, "text": "قوله كنت موقف شغل لظروف وراجع بقوة ببرامج منظمة"}}
        )
        self.engine.learner.add_gemini_instruction.assert_called_once()
        self.assertTrue(captured["force_ai"])
        self.assertIn("النظام اتحدث", captured["turn_instruction"])
        self.assertNotIn("موقف شغل", captured["turn_instruction"])
        self.assertEqual(self.conn.feedback[fid]["decision"], "superseded")
        # Brand new card with clean non-leaked AI options rendered!
        self.assertIn("حدّثنا نظام الشغل", self.sent_msgs[-1]["text"])
        self.assertNotIn("كنت موقف شغل لظروف", self.sent_msgs[-1]["text"])
        self.assertEqual(self.engine.brain.max_output_tokens, 2048)

    async def test_cheap_flash_default_timeout_failover_and_settings_model_switch(self):
        from app.sales_copilot.gemini_sales_brain import GeminiSalesBrain, estimate_cost, get_primary_model_chain

        with patch.dict(os.environ, {"COPILOT_MODEL": "", "COPILOT_PRIMARY_MODELS": "", "COPILOT_FALLBACK_MODEL": ""}):
            fresh_brain = GeminiSalesBrain(config_store=self.engine.config_store, router=self.engine.router)
        self.assertEqual(fresh_brain.get_active_model(), "gemini-helium")
        self.assertEqual(get_primary_model_chain(), ["gemini-helium", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])

        flash_lite_cost = estimate_cost("gemini-3.5-flash-lite", 1125, 0, 310)
        lite31_cost = estimate_cost("gemini-3.1-flash-lite", 1_000_000, 0, 1_000_000)
        helium_cost = estimate_cost("gemini-helium", 1478, 0, 396)
        self.assertAlmostEqual(lite31_cost, 1.75, places=2)
        self.assertLess(flash_lite_cost, 0.0015)
        self.assertGreater(helium_cost / flash_lite_cost, 4.0)

        # Timeout failover: gemini-helium hangs -> retries once then fails over to gemini-3.5-flash-lite
        fresh_brain.per_model_timeout_sec = 0.05
        fresh_brain.primary_retry_backoff_sec = 0.01

        async def _slow_then_ok(api_key, system_instruction, user_prompt, thinking_level, model_name=None):
            if model_name == "gemini-helium":
                await asyncio.sleep(0.2)
            return (
                {
                    "detected_intent": "PRICE_OBJECTION",
                    "suggested_stage": "PRICE_NEGOTIATION",
                    "updated_summary": "العميل عايز أسبوعي",
                    "coach_tip": "اقترح 520 جنيه",
                    "option_1": {"text": "الأسبوع بـ 520 جنيه", "action_tag": "NONE", "should_pin": False},
                    "option_2": {"text": "ابعتلي قناتك الأول", "action_tag": "NONE", "should_pin": False},
                    "option_3": {"text": "نجرب أسبوع؟", "action_tag": "NONE", "should_pin": False},
                },
                1000,
                0,
                250,
            )

        dec = fresh_brain.router.route("السعر غالي")
        with patch.dict(os.environ, {"GEMINI_API_KEY": "AQ.fake"}), patch.object(
            fresh_brain, "_call_gemini", side_effect=_slow_then_ok
        ):
            out = await fresh_brain.generate(
                decision=dec,
                current_stage="PRICE_NEGOTIATION",
                latest_lead_message="السعر غالي",
                recent_messages=[{"sender_role": "lead", "content_text": "السعر غالي"}],
                force_ai=True,
            )
        self.assertEqual(out.model_used, "gemini-3.5-flash-lite")

        # Live settings model switcher updates Redis and active model
        bot = self.engine.control_bot
        await bot.handle_update(
            {"callback_query": {"id": "m1", "from": {"id": 378431580}, "data": "sc:set:model:gemini-3.6-flash", "message": {"message_id": 1, "chat": {"id": 378431580}}}}
        )
        self.assertEqual(self.redis.get("copilot:model"), "gemini-3.6-flash")
        self.assertEqual(self.engine.brain.get_active_model(), "gemini-3.6-flash")

        await bot.handle_update(
            {"callback_query": {"id": "m2", "from": {"id": 378431580}, "data": "sc:set:model:gemini-3.5-flash-lite", "message": {"message_id": 1, "chat": {"id": 378431580}}}}
        )
        self.assertEqual(self.redis.get("copilot:model"), "gemini-3.5-flash-lite")
        self.assertEqual(self.engine.brain.get_active_model(), "gemini-3.5-flash-lite")


if __name__ == "__main__":
    unittest.main()
