"""
app/sales_copilot/chat_miner.py — Strictly Scoped Read-Only Historical Chat Miner.

Reads historical private conversations ONLY for outreach leads present in
PostgreSQL `campaign_logs` (`user_replied = TRUE OR auto_reply_sent = TRUE`),
using the already-authenticated Telethon `user_client` inside `worker_validator`.

Safety invariants:
- Single `iter_dialogs()` scan in memory (zero ResolveUsernameRequest spam).
- Personal/family/friend/bot/channel dialogs are skipped without calling `get_messages`.
- Resume-safe JSONL output (`config/copilot/mined_chats_raw.jsonl`, gitignored).
- Anti-ban pacing + FloodWaitError handling with clean pause if wait > 600s.
"""

import asyncio
import json
import logging
import os
import random
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from psycopg2.extras import RealDictCursor
from telethon import errors
from telethon.tl.types import (
    InputMessagesFilterPinned,
    MessageMediaDocument,
    MessageMediaPhoto,
    MessageMediaWebPage,
)

logger = logging.getLogger(__name__)


def _normalize_username(raw: Optional[str]) -> str:
    if not raw:
        return ""
    return str(raw).strip().lstrip("@").lower()


def _detect_media_type(msg: Any) -> str:
    media = getattr(msg, "media", None)
    if not media:
        return "none"
    if isinstance(media, MessageMediaPhoto):
        return "photo"
    if isinstance(media, MessageMediaWebPage):
        return "webpage"
    if isinstance(media, MessageMediaDocument):
        doc = getattr(media, "document", None)
        mime = (getattr(doc, "mime_type", "") or "").lower()
        attrs = getattr(doc, "attributes", []) or []
        for a in attrs:
            if getattr(a, "voice", False):
                return "voice"
            if getattr(a, "round_message", False):
                return "video_note"
            if type(a).__name__ == "DocumentAttributeSticker":
                return "sticker"
        if mime.startswith("audio/"):
            return "audio"
        if mime.startswith("video/"):
            return "video"
        if mime.startswith("image/"):
            return "image_doc"
        return "document"
    return type(media).__name__


def _serialize_message(msg: Any) -> Dict[str, Any]:
    dt = getattr(msg, "date", None)
    iso_dt = dt.isoformat() if dt else None
    is_out = bool(getattr(msg, "out", False))
    reply_to = getattr(msg, "reply_to", None)
    reply_to_id = getattr(reply_to, "reply_to_msg_id", None) if reply_to else None
    return {
        "msg_id": int(getattr(msg, "id", 0) or 0),
        "date": iso_dt,
        "role": "tamer" if is_out else "lead",
        "text": getattr(msg, "text", None) or getattr(msg, "message", None) or "",
        "media_type": _detect_media_type(msg),
        "is_forwarded": getattr(msg, "fwd_from", None) is not None,
        "reply_to_msg_id": int(reply_to_id) if reply_to_id else None,
    }


def _json_default(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return obj.isoformat()
    return str(obj)


class SalesChatMiner:
    """Strictly scoped read-only miner for historical campaign_logs conversations."""

    STATUS_REDIS_KEY = "copilot:mine_chats:status"

    def __init__(
        self,
        user_client: Any,
        db_helper: Any,
        redis_conn: Any,
        output_path: str = "/app/config/copilot/mined_chats_raw.jsonl",
        msg_limit: int = 60,
        min_delay: float = 0.6,
        max_delay: float = 1.2,
    ):
        self.user_client = user_client
        self.db_helper = db_helper
        self.redis_conn = redis_conn
        self.output_path = output_path
        self.msg_limit = msg_limit
        self.min_delay = min_delay
        self.max_delay = max_delay

    def load_target_leads(self) -> Tuple[Dict[int, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
        """Loads replied/auto-replied campaign_logs leads indexed by telegram_user_id and username."""
        self.db_helper.check_connection()
        by_tg_id: Dict[int, Dict[str, Any]] = {}
        by_username: Dict[str, Dict[str, Any]] = {}

        query = """
            SELECT cl.id AS campaign_log_id,
                   cl.lead_id,
                   cl.telegram_user_id,
                   cl.sent_at,
                   cl.user_replied_at,
                   cl.auto_reply_sent_at,
                   cl.status,
                   l.channel_username,
                   l.title AS channel_title,
                   l.contact_username,
                   l.member_count,
                   l.tier,
                   l.outreach_priority,
                   l.vip,
                   l.account_management,
                   l.subscription
            FROM campaign_logs cl
            JOIN leads l ON cl.lead_id = l.id
            WHERE cl.user_replied = TRUE OR cl.auto_reply_sent = TRUE
            ORDER BY COALESCE(cl.user_replied_at, cl.sent_at) DESC NULLS LAST;
        """
        with self.db_helper.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query)
            rows = cur.fetchall()

        for raw_row in rows:
            row = dict(raw_row)
            tg_id = row.get("telegram_user_id")
            if tg_id is not None:
                try:
                    tid = int(tg_id)
                    if tid not in by_tg_id:
                        by_tg_id[tid] = row
                except (ValueError, TypeError):
                    pass

            u_norm = _normalize_username(row.get("contact_username"))
            if u_norm and u_norm not in by_username:
                by_username[u_norm] = row

        return by_tg_id, by_username

    def load_already_mined_ids(self) -> Set[int]:
        """Reads existing JSONL output to support safe resume without duplicating chats."""
        mined: Set[int] = set()
        if not os.path.exists(self.output_path):
            return mined
        try:
            with open(self.output_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        uid = rec.get("telegram_user_id")
                        if uid is not None:
                            mined.add(int(uid))
                    except Exception:
                        continue
        except Exception as err:
            logger.warning(f"SalesChatMiner: could not read existing output for resume: {err}")
        return mined

    def _set_status(self, payload: Dict[str, Any]) -> None:
        if not self.redis_conn:
            return
        try:
            payload = {**payload, "updated_at": datetime.now(timezone.utc).isoformat()}
            self.redis_conn.set(
                self.STATUS_REDIS_KEY,
                json.dumps(payload, ensure_ascii=False, default=_json_default),
                ex=86400 * 7,
            )
        except Exception as err:
            logger.debug(f"SalesChatMiner: status update failed: {err}")

    async def _fetch_messages_with_retry(self, input_entity: Any, limit: int) -> List[Any]:
        try:
            return await self.user_client.get_messages(input_entity, limit=limit)
        except errors.FloodWaitError as fw:
            if fw.seconds > 600:
                raise
            logger.warning(f"SalesChatMiner: FloodWait {fw.seconds}s on get_messages; sleeping {fw.seconds + 5}s...")
            await asyncio.sleep(fw.seconds + 5)
            return await self.user_client.get_messages(input_entity, limit=limit)

    async def _fetch_pinned_texts(self, input_entity: Any) -> List[Dict[str, Any]]:
        pinned_out: List[Dict[str, Any]] = []
        try:
            pinned_msgs = await self.user_client.get_messages(
                input_entity,
                limit=3,
                filter=InputMessagesFilterPinned(),
            )
            for pm in pinned_msgs or []:
                pinned_out.append(_serialize_message(pm))
        except errors.FloodWaitError as fw:
            if fw.seconds > 600:
                raise
            logger.debug(f"SalesChatMiner: FloodWait on pinned fetch ({fw.seconds}s), skipping pinned.")
        except Exception:
            pass
        return pinned_out

    async def run_mine(self) -> Dict[str, Any]:
        """Executes strictly scoped read-only mining and returns summary stats."""
        started_at = datetime.now(timezone.utc).isoformat()
        os.makedirs(os.path.dirname(self.output_path) or ".", exist_ok=True)

        by_tg_id, by_username = self.load_target_leads()
        already_mined = self.load_already_mined_ids()

        summary: Dict[str, Any] = {
            "state": "running",
            "started_at": started_at,
            "target_db_tg_ids": len(by_tg_id),
            "target_db_usernames": len(by_username),
            "already_mined_skipped": 0,
            "total_dialogs_seen": 0,
            "skipped_non_leads": 0,
            "matched_dialogs": 0,
            "processed": 0,
            "failed": 0,
            "total_messages_saved": 0,
            "output_path": self.output_path,
        }
        self._set_status(summary)

        matched: List[Tuple[Any, int, str, Dict[str, Any]]] = []
        seen_dialog_ids: Set[int] = set()

        async for dialog in self.user_client.iter_dialogs():
            summary["total_dialogs_seen"] += 1
            if not getattr(dialog, "is_user", False):
                summary["skipped_non_leads"] += 1
                continue

            entity = getattr(dialog, "entity", None)
            if entity is None or getattr(entity, "bot", False) or getattr(entity, "is_self", False):
                summary["skipped_non_leads"] += 1
                continue

            uid = getattr(entity, "id", None)
            if uid is None:
                summary["skipped_non_leads"] += 1
                continue
            uid = int(uid)
            if uid in seen_dialog_ids:
                continue

            u_norm = _normalize_username(getattr(entity, "username", None))
            lead_meta = by_tg_id.get(uid) or (by_username.get(u_norm) if u_norm else None)
            if not lead_meta:
                summary["skipped_non_leads"] += 1
                continue

            seen_dialog_ids.add(uid)
            matched.append((dialog, uid, u_norm, lead_meta))

        # Sort newest dialogs first so the latest offers & patterns are mined first
        def _sort_key(item: Tuple[Any, int, str, Dict[str, Any]]) -> float:
            dt = getattr(item[0], "date", None)
            if dt is None:
                return 0.0
            try:
                return dt.timestamp()
            except Exception:
                return 0.0

        matched.sort(key=_sort_key, reverse=True)
        summary["matched_dialogs"] = len(matched)
        logger.info(
            f"SalesChatMiner: Matched {len(matched)} lead dialogs "
            f"(skipped {summary['skipped_non_leads']} non-lead dialogs)."
        )
        self._set_status(summary)

        with open(self.output_path, "a", encoding="utf-8") as fh:
            for idx, (dialog, uid, u_norm, lead_meta) in enumerate(matched, start=1):
                if uid in already_mined:
                    summary["already_mined_skipped"] += 1
                    continue

                try:
                    raw_msgs = await self._fetch_messages_with_retry(dialog.input_entity, self.msg_limit)
                    pinned = await self._fetch_pinned_texts(dialog.input_entity)
                    serialized = [_serialize_message(m) for m in reversed(list(raw_msgs or []))]

                    record = {
                        "telegram_user_id": uid,
                        "username": u_norm or _normalize_username(lead_meta.get("contact_username")),
                        "dialog_date": getattr(dialog, "date", None).isoformat() if getattr(dialog, "date", None) else None,
                        "lead_meta": {
                            "campaign_log_id": str(lead_meta.get("campaign_log_id") or ""),
                            "lead_id": str(lead_meta.get("lead_id") or ""),
                            "channel_username": lead_meta.get("channel_username"),
                            "channel_title": lead_meta.get("channel_title"),
                            "member_count": lead_meta.get("member_count"),
                            "tier": lead_meta.get("tier"),
                            "outreach_priority": lead_meta.get("outreach_priority"),
                            "vip": bool(lead_meta.get("vip")),
                            "account_management": bool(lead_meta.get("account_management")),
                            "subscription": bool(lead_meta.get("subscription")),
                            "sent_at": _json_default(lead_meta.get("sent_at")) if lead_meta.get("sent_at") else None,
                            "user_replied_at": _json_default(lead_meta.get("user_replied_at")) if lead_meta.get("user_replied_at") else None,
                        },
                        "pinned_messages": pinned,
                        "message_count": len(serialized),
                        "messages": serialized,
                    }
                    fh.write(json.dumps(record, ensure_ascii=False, default=_json_default) + "\n")
                    fh.flush()

                    already_mined.add(uid)
                    summary["processed"] += 1
                    summary["total_messages_saved"] += len(serialized)

                except errors.FloodWaitError as fw:
                    summary["state"] = "paused_floodwait"
                    summary["floodwait_seconds"] = int(fw.seconds)
                    summary["finished_at"] = datetime.now(timezone.utc).isoformat()
                    logger.warning(
                        f"SalesChatMiner: FloodWait {fw.seconds}s (>600s). Checkpointed at "
                        f"{summary['processed']}/{summary['matched_dialogs']} chats."
                    )
                    self._set_status(summary)
                    return summary
                except Exception as err:
                    summary["failed"] += 1
                    logger.warning(f"SalesChatMiner: failed dialog uid={uid} ({u_norm}): {err}")

                if idx % 10 == 0 or idx == len(matched):
                    self._set_status(summary)

                if self.max_delay > 0:
                    await asyncio.sleep(random.uniform(self.min_delay, self.max_delay))

        summary["state"] = "completed"
        summary["finished_at"] = datetime.now(timezone.utc).isoformat()
        self._set_status(summary)
        logger.info(
            f"SalesChatMiner: Completed! Processed={summary['processed']}, "
            f"SkippedAlreadyMined={summary['already_mined_skipped']}, "
            f"SkippedNonLeads={summary['skipped_non_leads']}, "
            f"Messages={summary['total_messages_saved']}."
        )
        return summary
