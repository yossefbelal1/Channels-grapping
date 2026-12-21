import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock

from telethon import errors

from app.sales_copilot.chat_analyzer import analyze_chats, scrub_pii
from app.sales_copilot.chat_miner import SalesChatMiner


class _FakeEntity:
    def __init__(self, eid, username=None, bot=False, is_self=False):
        self.id = eid
        self.username = username
        self.bot = bot
        self.is_self = is_self


class _FakeDialog:
    def __init__(self, entity, date_dt, is_user=True):
        self.entity = entity
        self.input_entity = entity
        self.date = date_dt
        self.is_user = is_user


class _FakeMessage:
    def __init__(self, mid, text, out=False, dt=None, media=None, fwd_from=None):
        self.id = mid
        self.text = text
        self.message = text
        self.out = out
        self.date = dt or datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        self.media = media
        self.fwd_from = fwd_from
        self.reply_to = None


class _FakeClient:
    def __init__(self, dialogs, messages_by_id, flood_once_for_id=None):
        self._dialogs = dialogs
        self._messages_by_id = messages_by_id
        self._flood_once_for_id = flood_once_for_id
        self.fetched_ids = []

    async def iter_dialogs(self):
        for d in self._dialogs:
            yield d

    async def get_messages(self, entity, limit=60, filter=None):
        if filter is not None:
            return []
        self.fetched_ids.append(entity.id)
        if self._flood_once_for_id == entity.id:
            self._flood_once_for_id = None
            raise errors.FloodWaitError(request=None, capture=1)
        return list(self._messages_by_id.get(entity.id, []))


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        self.last_query = query

    def fetchall(self):
        return self._rows


class _FakeDBHelper:
    def __init__(self, rows):
        self.conn = MagicMock()
        self.conn.cursor.side_effect = lambda **kw: _FakeCursor(rows)

    def check_connection(self):
        return True


class TestSalesChatMiner(unittest.TestCase):
    def test_scope_isolation_never_reads_personal_chats(self):
        rows = [
            {
                "campaign_log_id": "log-1",
                "lead_id": "lead-1",
                "telegram_user_id": 1001,
                "contact_username": "channel_one",
                "channel_username": "gold_one",
                "channel_title": "Gold One",
                "member_count": 5000,
                "tier": "Tier_A",
                "outreach_priority": "P0",
                "vip": True,
                "account_management": False,
                "subscription": True,
                "sent_at": datetime(2026, 11, 1, tzinfo=timezone.utc),
                "user_replied_at": datetime(2026, 11, 2, tzinfo=timezone.utc),
            },
            {
                "campaign_log_id": "log-2",
                "lead_id": "lead-2",
                "telegram_user_id": None,
                "contact_username": "@VIP_Owner_Two",
                "channel_username": "gold_two",
                "channel_title": "Gold Two",
                "member_count": 8000,
                "tier": "Tier_B",
                "outreach_priority": "P1",
                "vip": True,
                "account_management": False,
                "subscription": False,
                "sent_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
                "user_replied_at": datetime(2026, 12, 2, tzinfo=timezone.utc),
            },
        ]
        dialogs = [
            _FakeDialog(_FakeEntity(1001, username="other_handle"), datetime(2026, 11, 5, tzinfo=timezone.utc)),
            _FakeDialog(_FakeEntity(2002, username="vip_owner_two"), datetime(2026, 12, 5, tzinfo=timezone.utc)),
            _FakeDialog(_FakeEntity(9999, username="personal_friend"), datetime(2026, 12, 15, tzinfo=timezone.utc)),
        ]
        msgs = {
            1001: [_FakeMessage(1, "السلام عليكم", out=True)],
            2002: [_FakeMessage(2, "مهتم بالتفاصيل", out=False)],
            9999: [_FakeMessage(3, "كلام شخصي ممنوع يتقرأ", out=False)],
        }
        client = _FakeClient(dialogs, msgs)
        db = _FakeDBHelper(rows)
        redis_mock = MagicMock()

        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "mined.jsonl")
            miner = SalesChatMiner(client, db, redis_mock, output_path=out_path, min_delay=0, max_delay=0)
            stats = asyncio.run(miner.run_mine())

            self.assertEqual(stats["state"], "completed")
            self.assertEqual(stats["matched_dialogs"], 2)
            self.assertEqual(stats["skipped_non_leads"], 1)
            self.assertEqual(stats["processed"], 2)
            # Personal friend (9999) MUST NEVER be fetched!
            self.assertNotIn(9999, client.fetched_ids)
            # Newest dialog (2002) processed before older (1001)
            self.assertEqual(client.fetched_ids, [2002, 1001])

            with open(out_path, "r", encoding="utf-8") as fh:
                lines = [json.loads(l) for l in fh if l.strip()]
            self.assertEqual(len(lines), 2)
            self.assertNotIn(9999, [l["telegram_user_id"] for l in lines])

    def test_resume_skips_already_mined_ids(self):
        rows = [
            {"campaign_log_id": "l1", "lead_id": "ld1", "telegram_user_id": 1001, "contact_username": "u1"},
            {"campaign_log_id": "l2", "lead_id": "ld2", "telegram_user_id": 2002, "contact_username": "u2"},
        ]
        dialogs = [
            _FakeDialog(_FakeEntity(1001, username="u1"), datetime(2026, 12, 1, tzinfo=timezone.utc)),
            _FakeDialog(_FakeEntity(2002, username="u2"), datetime(2026, 12, 2, tzinfo=timezone.utc)),
        ]
        msgs = {
            1001: [_FakeMessage(1, "قديم", out=True)],
            2002: [_FakeMessage(2, "جديد", out=False)],
        }
        client = _FakeClient(dialogs, msgs)
        db = _FakeDBHelper(rows)

        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "mined.jsonl")
            with open(out_path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"telegram_user_id": 1001, "messages": []}) + "\n")

            miner = SalesChatMiner(client, db, MagicMock(), output_path=out_path, min_delay=0, max_delay=0)
            stats = asyncio.run(miner.run_mine())

            self.assertEqual(stats["already_mined_skipped"], 1)
            self.assertEqual(stats["processed"], 1)
            self.assertEqual(client.fetched_ids, [2002])

    def test_floodwait_sleeps_and_retries(self):
        rows = [
            {"campaign_log_id": "l1", "lead_id": "ld1", "telegram_user_id": 1001, "contact_username": "u1"},
        ]
        dialogs = [
            _FakeDialog(_FakeEntity(1001, username="u1"), datetime(2026, 12, 1, tzinfo=timezone.utc)),
        ]
        msgs = {1001: [_FakeMessage(1, "تمام", out=False)]}
        client = _FakeClient(dialogs, msgs, flood_once_for_id=1001)
        db = _FakeDBHelper(rows)

        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "mined.jsonl")
            miner = SalesChatMiner(client, db, MagicMock(), output_path=out_path, min_delay=0, max_delay=0)
            # Patch sleep to keep test instant
            async def _fake_sleep(_s):
                return None

            import app.sales_copilot.chat_miner as cm_mod
            orig_sleep = cm_mod.asyncio.sleep
            cm_mod.asyncio.sleep = _fake_sleep
            try:
                stats = asyncio.run(miner.run_mine())
            finally:
                cm_mod.asyncio.sleep = orig_sleep

            self.assertEqual(stats["state"], "completed")
            self.assertEqual(stats["processed"], 1)
            self.assertEqual(client.fetched_ids.count(1001), 2)

    def test_analyzer_prioritizes_latest_offers_and_clusters_canned_messages(self):
        canned_text = "بنشتغل تبادل اعلاني منظم ومضمون وبنجيب اعضاء حقيقيين من نفس مجالك"
        sample_chats = [
            {
                "telegram_user_id": 1,
                "dialog_date": "2026-07-15T10:00:00+00:00",
                "lead_meta": {"member_count": 3000, "tier": "Tier_B"},
                "pinned_messages": [],
                "messages": [
                    {"msg_id": 1, "date": "2026-07-15T10:00:00+00:00", "role": "lead", "text": "السعر كام؟", "media_type": "none"},
                    {"msg_id": 2, "date": "2026-07-15T10:01:00+00:00", "role": "tamer", "text": "سعرنا القديم 50$ بالشهر", "media_type": "none"},
                    {"msg_id": 3, "date": "2026-07-15T10:01:20+00:00", "role": "tamer", "text": canned_text, "media_type": "none"},
                ],
            },
            {
                "telegram_user_id": 2,
                "dialog_date": "2026-12-10T10:00:00+00:00",
                "lead_meta": {"member_count": 8000, "tier": "Tier_A", "vip": True},
                "pinned_messages": [],
                "messages": [
                    {"msg_id": 1, "date": "2026-12-10T10:00:00+00:00", "role": "lead", "text": "غالي شوية وخايف ارفعك ادمن @secret_lead", "media_type": "none"},
                    {"msg_id": 2, "date": "2026-12-10T10:00:40+00:00", "role": "tamer", "text": "عرضنا الجديد 100$ ولو قناتك فعالة بنبدأ اسبوع مجانا وتجرب بنفسك", "media_type": "none"},
                    {"msg_id": 3, "date": "2026-12-10T10:01:00+00:00", "role": "tamer", "text": canned_text, "media_type": "none"},
                    {"msg_id": 4, "date": "2026-12-10T10:02:00+00:00", "role": "tamer", "text": "حول على T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb", "media_type": "none"},
                ],
            },
            {
                "telegram_user_id": 3,
                "dialog_date": "2026-12-12T10:00:00+00:00",
                "lead_meta": {"member_count": 5000, "tier": "Tier_A"},
                "pinned_messages": [],
                "messages": [
                    {"msg_id": 1, "date": "2026-12-12T10:00:00+00:00", "role": "lead", "text": "مش مهتم شكرا", "media_type": "none"},
                    {"msg_id": 2, "date": "2026-12-12T10:00:30+00:00", "role": "tamer", "text": canned_text, "media_type": "none"},
                ],
            },
        ]

        with tempfile.TemporaryDirectory() as tmp:
            in_p = os.path.join(tmp, "in.jsonl")
            out_p = os.path.join(tmp, "report.json")
            with open(in_p, "w", encoding="utf-8") as fh:
                for c in sample_chats:
                    fh.write(json.dumps(c, ensure_ascii=False) + "\n")

            rep = analyze_chats(in_p, out_p)

            # Newest month appears first in offers
            offer_months = list(rep["offers_by_month_newest_first"].keys())
            self.assertEqual(offer_months[0], "2026-12")
            self.assertIn("2026-07", offer_months)

            # Canned message clustered across all 3 chats & marked recent
            self.assertTrue(len(rep["repeated_canned_messages"]) >= 1)
            top_canned = rep["repeated_canned_messages"][0]
            self.assertEqual(top_canned["chat_count"], 3)
            self.assertTrue(top_canned["is_recent"])

            # PII scrubbed (wallet & username removed)
            raw_rep_str = json.dumps(rep, ensure_ascii=False)
            self.assertNotIn("T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb", raw_rep_str)
            self.assertNotIn("@secret_lead", raw_rep_str)
            self.assertIn("[WALLET_REDACTED]", scrub_pii("حول على T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"))

            # Intent extraction captured key objection categories
            self.assertIn("NOT_INTERESTED", rep["intent_pairs_newest_first"])
            self.assertIn("PRICE_OBJECTION", rep["intent_pairs_newest_first"])


if __name__ == "__main__":
    unittest.main()
