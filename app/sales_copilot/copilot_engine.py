"""
app/sales_copilot/copilot_engine.py
Main orchestrator connecting Telethon incoming/outgoing listeners, strict scope gate,
first-seen 5-message + pinned bootstrap, voice transcription, photo relay, debouncer,
Zero-Token router, Gemini Helium brain, ActionHydrator, FeedbackLearner,
Multi-Owner App Control Bot (synchronized across Tamer's accounts),
and Global Single-Lane AccountDispatchQueue.
"""

import asyncio
import datetime
import io
import json
import logging
import os
import random
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from psycopg2.extras import RealDictCursor

from app.sales_copilot.action_hydrator import (
    ActionHydrator,
    compute_post_agreement_handoff,
    detect_coaching_leak,
)
from app.sales_copilot.bot_ui import (
    build_home_keyboard,
    build_main_reply_keyboard,
    build_referral_handoff_keyboard,
    build_suggestion_keyboard,
    esc,
    format_eta,
    render_chat_detail_screen,
    render_chats_screen,
    render_edits_list_screen,
    render_home_screen,
    render_inbox_screen,
    render_learning_center_screen,
    render_manual_study_card,
    format_remaining_ar,
    render_queue_screen,
    render_recent_manual_picker,
    render_referral_handoff_card,
    render_settings_screen,
    render_simulator_result,
    render_stats_screen,
    render_suggestion_card,
    render_templates_screen,
    render_unread_overview_screen,
)
from app.sales_copilot.channel_auditor import ChannelAutoAuditor, format_audit_badge_ar
from app.sales_copilot.config_store import CopilotConfigStore
from app.sales_copilot.control_bot import CopilotControlBot
from app.sales_copilot.debouncer import BufferedMessage, MessageDebouncer
from app.sales_copilot.dispatch_queue import (
    AccountDispatchQueue,
    disable_autopilot,
    enable_autopilot,
    evaluate_autopilot_eligibility,
    get_autopilot_status,
    increment_autopilot_daily_sent,
    is_copilot_dry_run,
    is_copilot_enabled,
    is_floodwait_active,
    is_method_floodwait_active,
    record_method_floodwait,
)
from app.sales_copilot.feedback_learner import FeedbackLearner
from app.sales_copilot.gemini_sales_brain import GeminiSalesBrain
from app.sales_copilot.intent_router import IntentRouter, compute_allow_trial_offer, detect_owner_referral
from app.sales_copilot.scheduled_outbox import (
    ScheduledOutboxManager,
    get_grace_window_sec,
    get_send_gap_range_sec,
)
from app.sales_copilot.style_memory import StyleMemoryStore
from app.sales_copilot.styles import detect_language
from app.sales_copilot.unread_scanner import (
    TelegramTemporaryError,
    UnreadLeadScanner,
    classify_dialog_turn_mode,
    is_transient_telegram_error,
)
from app.sales_copilot.voice_transcriber import VoiceTranscriber

logger = logging.getLogger(__name__)


def format_reload_info_ar(info: Any) -> str:
    """Format CopilotConfigStore.reload() summary dict as clean, readable Arabic lines."""
    if not isinstance(info, dict):
        return esc(info)
    lines = [
        f"• نسخة Playbook: <b>{esc(info.get('playbook_version', 'n/a'))}</b>",
        f"• القوالب الثابتة: <b>{int(info.get('templates_count', 0))}</b> | الأمثلة الذهبية: <b>{int(info.get('golden_count', 0))}</b>",
        f"• ملف المهارة (Skill): <b>{int(info.get('skill_chars', 0))}</b> حرف",
        f"• مصفوفة القرار: <b>{int(info.get('matrix_chars', 0))}</b> حرف",
        f"• بصمة الأسلوب: <b>{int(info.get('fingerprint_chars', 0))}</b> حرف",
        f"• الأخطاء الممنوعة: <b>{int(info.get('anti_patterns_chars', 0))}</b> حرف",
    ]
    return "\n".join(lines)


def _render_tg_temp_error_screen() -> Tuple[str, Dict[str, Any]]:
    text = (
        "<b>⏳ تيليجرام يواجه بطئاً مؤقتاً الآن</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "تعذر جلب المحادثات حالياً بسبب ضغط مؤقت من سيرفرات تيليجرام.\n"
        "جرّب إعادة الفحص بعد ثوانٍ قليلة."
    )
    kb = {
        "inline_keyboard": [
            [{"text": "🔄 إعادة الفحص الآن", "callback_data": "sc:unread:rescan"}],
            [{"text": "🔙 الرئيسية", "callback_data": "sc:nav:home"}],
        ]
    }
    return text, kb

MAX_AI_TURNS_PER_CHAT = int(os.getenv("COPILOT_MAX_AI_TURNS", "20"))
TERMINAL_STAGES = {"CLOSED_WON", "DECLINED", "DO_NOT_CONTACT"}
CARD_MSGS_PREFIX = "copilot:card_msgs:"
UNREAD_QUEUE_KEY = "copilot:unread_queue"
RECENT_MANUAL_CHATS_KEY = "copilot:recent_manual_chats"
RECENT_MANUAL_META_KEY = "copilot:recent_manual_meta"
RECENT_MANUAL_MAX_KEEP = 30
RECENT_MANUAL_TTL_SEC = 14 * 86400  # 14 days

_AUTOMATED_OUTREACH_MARKERS_RE = re.compile(
    r"(?:محتاج\s*مدير\s*[إا]علانات|"
    r"---\s*فترة\s*تجريبية\s*مجانا\s*---|"
    r"فترة\s*تجريبية\s*مجانا\s*للت[أا]كد\s*من\s*شغلي|"
    r"شغلي\s*تبادل\s*[إا]علاني\s*استهداف|"
    r"و\s*دي\s*بعض\s*صور\s*نمو\s*قنواتنا|"
    r"بعض\s*صور\s*نمو\s*قنواتنا|"
    r"معاك\s*تامر\s*مسوق\s*قنوات\s*فوركس)",
    re.IGNORECASE,
)

_AUTOMATED_GREETING_ONLY_RE = re.compile(
    r"^(?:اهلا\s*بك\s*[،,]\s*)?السلام\s*عليكم(?:\s*ورحمه\s*الله(?:\s*وبركاته)?)?\s*[،,!.]*$",
    re.IGNORECASE,
)

_MEDIA_PLACEHOLDER_RE = re.compile(r"^\[(?:tamer|client)\s+sent\s+(?:an?\s+)?(?:image/screenshot|voice\s+note|sticker|media\s+file)\]$", re.IGNORECASE)


def _norm_auto_text(text: str) -> str:
    s = re.sub(r"[أإآ]", "ا", (text or "").lower())
    s = re.sub(r"[\u064B-\u0652\u0640]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def is_automated_outreach_or_bot_message(
    text: str,
    sender_role: Optional[str] = None,
    telegram_msg_id: Optional[int] = None,
    known_auto_msg_ids: Optional[Set[int]] = None,
    known_auto_texts: Optional[Set[str]] = None,
    dispatch_queue=None,
) -> bool:
    """Return True if a message was sent by automated Outreach/Auto-Reply/Copilot rather than manually by Tamer."""
    role = str(sender_role or "").lower().strip()
    if role in ("ai_copilot", "outreach", "auto_reply", "automated_outreach", "bot", "system"):
        return True
    if telegram_msg_id is not None:
        try:
            mid_int = int(telegram_msg_id)
            if known_auto_msg_ids and mid_int in known_auto_msg_ids:
                return True
            if dispatch_queue is not None and dispatch_queue.is_self_sent(mid_int):
                return True
        except (TypeError, ValueError):
            pass
    raw = str(text or "").strip()
    if not raw:
        return False
    if _MEDIA_PLACEHOLDER_RE.match(raw):
        return True
    if _AUTOMATED_OUTREACH_MARKERS_RE.search(raw):
        return True
    norm = _norm_auto_text(raw).replace("ة", "ه")
    if _AUTOMATED_GREETING_ONLY_RE.match(norm):
        return True
    if known_auto_texts:
        if len(norm) >= 6:
            for auto_t in known_auto_texts:
                if not auto_t:
                    continue
                if norm == auto_t or (len(auto_t) >= 18 and auto_t[:36] in norm):
                    return True
    return False


def format_relative_time_ar(unix_ts: float, now_ts: Optional[float] = None) -> str:
    """Format a compact Arabic relative age like 'الآن', 'منذ 10 د', 'منذ 3 س', 'منذ 2 ي'."""
    ref = time.time() if now_ts is None else float(now_ts)
    diff = max(0.0, ref - float(unix_ts or 0.0))
    if diff < 60:
        return "الآن"
    if diff < 3600:
        return f"منذ {int(diff // 60)} د"
    if diff < 86400:
        return f"منذ {int(diff // 3600)} س"
    return f"منذ {int(diff // 86400)} ي"


def _msg_unix_ts(raw_dt: Any) -> float:
    if raw_dt is None:
        return time.time()
    if isinstance(raw_dt, (int, float)):
        return float(raw_dt)
    if isinstance(raw_dt, datetime.datetime):
        dt = raw_dt if raw_dt.tzinfo is not None else raw_dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    if isinstance(raw_dt, str) and raw_dt.strip():
        try:
            dt = datetime.datetime.fromisoformat(raw_dt.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
        except Exception:
            pass
    return time.time()


def merge_messages_into_turns(messages: List[Dict[str, Any]], max_turns: int = 5) -> List[Dict[str, Any]]:
    """Collapse consecutive messages by normalized role (lead vs tamer) into unified turns."""
    turns: List[Dict[str, Any]] = []
    for m in messages or []:
        raw_role = str(m.get("sender_role") or m.get("role") or "lead").lower()
        norm = "lead" if raw_role == "lead" else "tamer"
        txt = str(m.get("content_text") or m.get("text") or "").strip()
        if not txt:
            continue
        if turns and turns[-1]["_norm"] == norm:
            turns[-1]["content_text"] += "\n" + txt
            turns[-1]["bubble_count"] += 1
        else:
            turns.append({
                "_norm": norm,
                "sender_role": m.get("sender_role") or ("lead" if norm == "lead" else "tamer_human"),
                "message_type": m.get("message_type") or "text",
                "content_text": txt,
                "created_at": m.get("created_at"),
                "bubble_count": 1,
            })
    trimmed = turns[-max_turns:] if max_turns > 0 else turns
    return [{k: v for k, v in t.items() if k != "_norm"} for t in trimmed]


def _to_naive_utc(raw_dt: Any) -> Any:
    if raw_dt is None:
        return None
    if hasattr(raw_dt, "tzinfo") and raw_dt.tzinfo is not None:
        import datetime as _dt
        return raw_dt.astimezone(_dt.timezone.utc).replace(tzinfo=None)
    return raw_dt


def compute_turn_mode_from_history(
    messages: List[Dict[str, Any]],
    followup_count: int = 0,
    now_utc: Any = None,
) -> tuple:
    """Return (turn_mode, hours_since_last_outbound, last_msg_dict) from true chronological tail."""
    if not messages:
        return "reply_to_client", 0.0, None
    last_msg = messages[-1]
    raw_role = str(last_msg.get("sender_role") or last_msg.get("role") or "lead").lower()
    is_out = raw_role not in ("lead", "user", "client", "inbound")
    t_mode, hrs = classify_dialog_turn_mode(
        is_out,
        last_msg.get("created_at") or last_msg.get("date"),
        followup_count=followup_count,
        now_utc=now_utc,
    )
    return t_mode, hrs, last_msg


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
        self.style_memory = StyleMemoryStore(db_helper=db_helper, db_conn=db_conn)
        self.channel_auditor = ChannelAutoAuditor()
        self.brain = GeminiSalesBrain(
            config_store=self.config_store,
            router=self.router,
            redis_conn=self.redis_conn,
            style_memory=self.style_memory,
        )
        self.learner = FeedbackLearner(db_helper=db_helper, db_conn=db_conn)
        self.outbox = ScheduledOutboxManager(db_helper=db_helper, db_conn=db_conn, redis_conn=redis_conn)
        self.unread_scanner = UnreadLeadScanner()
        self.transcriber = VoiceTranscriber()
        self.dispatch_queue = dispatch_queue or AccountDispatchQueue(redis_conn=redis_conn)
        self.debouncer = MessageDebouncer(
            on_flush=self._process_debounced_turn,
            delay_provider=lambda: float(get_grace_window_sec(self.redis_conn)) + random.uniform(0.0, 15.0),
        )
        self.control_bot = CopilotControlBot(
            on_callback=self._handle_bot_callback,
            on_command=self._handle_bot_command,
            on_edit_text=self._handle_bot_edit_text,
            on_menu_action=self._handle_menu_action,
            on_text_input=self._handle_wizard_text,
            on_unmatched_text=self._handle_unmatched_text,
        )

        self._handlers = []
        self._outbox_task: Optional[asyncio.Task] = None
        self._scan_trigger_task: Optional[asyncio.Task] = None
        self._admin_watcher_task: Optional[asyncio.Task] = None
        self._card_msgs_mem: Dict[int, Dict[int, int]] = {}
        self._last_sim_prompt: Dict[int, Dict[str, str]] = {}
        self._unread_queues_mem: Dict[str, List[Dict[str, Any]]] = {}
        self._unread_mode_by_chat: Dict[int, str] = {}
        self._unread_fb_idx: Dict[int, int] = {}
        self._pending_captured_edit: Dict[int, Dict[str, Any]] = {}
        self._rule_undo_map: Dict[str, Dict[str, Any]] = {}
        self._study_cache: Dict[str, Dict[str, Any]] = {}
        self._manual_nudge_tasks: Dict[int, asyncio.Task] = {}
        self._manual_nudge_cooldown: Dict[int, float] = {}
        self._recent_manual_mem: Dict[int, Dict[str, Any]] = {}
        self._me_id: Optional[int] = None

    def _conn(self):
        if self.db_helper is not None:
            self.db_helper.check_connection()
            return self.db_helper.conn
        return self._db_conn

    # ── Cross-Account Card Message Map ──────────────────────────────────────
    def _save_card_msgs(self, feedback_id: int, msgs: Dict[int, int]) -> None:
        if not msgs:
            return
        self._card_msgs_mem[int(feedback_id)] = {int(k): int(v) for k, v in msgs.items()}
        if self.redis_conn is not None:
            try:
                key = f"{CARD_MSGS_PREFIX}{feedback_id}"
                mapping = {str(k): str(v) for k, v in msgs.items()}
                if hasattr(self.redis_conn, "hset"):
                    self.redis_conn.hset(key, mapping=mapping)
                    self.redis_conn.expire(key, 86400 * 7)
            except Exception:
                pass

    # ── AI Sales Agent Apprenticeship (/learn @username + Hybrid Picker) ────

    def _load_auto_message_signatures(self, conv_id: Optional[int] = None) -> Tuple[Set[int], Set[str]]:
        """Safely fetch DB message IDs sent by Copilot & campaign template texts for automated-message filtering."""
        auto_ids: Set[int] = set()
        auto_texts: Set[str] = set()
        conn = self._conn()
        if conn is None:
            return auto_ids, auto_texts
        try:
            with conn.cursor() as cur:
                if conv_id is not None:
                    cur.execute(
                        """
                        SELECT telegram_msg_id FROM conversation_messages
                        WHERE conversation_id = %s
                          AND sender_role IN ('ai_copilot', 'outreach', 'auto_reply', 'automated_outreach')
                          AND telegram_msg_id IS NOT NULL;
                        """,
                        (int(conv_id),),
                    )
                    for row in cur.fetchall() or []:
                        val = row.get("telegram_msg_id") if isinstance(row, dict) else row[0]
                        if val is not None:
                            auto_ids.add(int(val))
                cur.execute(
                    "SELECT message_text, auto_reply_message_text FROM campaigns LIMIT 50;"
                )
                for row in cur.fetchall() or []:
                    if isinstance(row, dict):
                        vals = (row.get("message_text"), row.get("auto_reply_message_text"))
                    else:
                        vals = (row[0], row[1] if len(row) > 1 else None)
                    for v in vals:
                        nt = _norm_auto_text(str(v or ""))
                        if len(nt) >= 10:
                            auto_texts.add(nt)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
        return auto_ids, auto_texts

    def record_recent_manual_chat(
        self,
        user_id: int,
        username: str = "",
        display_name: str = "",
        ts: Optional[float] = None,
    ) -> None:
        """Record a genuine manual outgoing private chat in Redis Sorted Set (top 30, TTL 14d)."""
        try:
            uid = int(user_id or 0)
        except (TypeError, ValueError):
            return
        if uid <= 0 or uid == 777000 or (self._me_id and uid == int(self._me_id)):
            return
        score_ts = float(ts if ts is not None else time.time())
        clean_uname = str(username or "").strip().lstrip("@")
        clean_disp = str(display_name or "").strip()
        label = f"@{clean_uname}" if clean_uname else (clean_disp or str(uid))
        meta = {
            "user_id": uid,
            "username": clean_uname,
            "display_name": clean_disp or label,
            "label": label,
            "last_ts": score_ts,
        }
        prev = self._recent_manual_mem.get(uid)
        if not prev or score_ts >= float(prev.get("last_ts", 0.0)):
            self._recent_manual_mem[uid] = meta
        if self.redis_conn is not None:
            try:
                if hasattr(self.redis_conn, "zadd"):
                    self.redis_conn.zadd(RECENT_MANUAL_CHATS_KEY, {str(uid): score_ts})
                if hasattr(self.redis_conn, "zremrangebyrank"):
                    self.redis_conn.zremrangebyrank(RECENT_MANUAL_CHATS_KEY, 0, -(RECENT_MANUAL_MAX_KEEP + 1))
                if hasattr(self.redis_conn, "expire"):
                    self.redis_conn.expire(RECENT_MANUAL_CHATS_KEY, RECENT_MANUAL_TTL_SEC)
                if hasattr(self.redis_conn, "hset"):
                    self.redis_conn.hset(RECENT_MANUAL_META_KEY, str(uid), json.dumps(meta, ensure_ascii=False))
                if hasattr(self.redis_conn, "expire"):
                    self.redis_conn.expire(RECENT_MANUAL_META_KEY, RECENT_MANUAL_TTL_SEC)
            except Exception as exc:
                logger.debug(f"record_recent_manual_chat Redis note: {exc}")

    async def get_recent_manual_chats(self, limit: int = 5, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """
        Hybrid Last-5 Manual Chats resolver:
          1) Read live Redis Sorted Set `copilot:recent_manual_chats` (0ms).
          2) If Redis has < limit entries (cold start) or force_refresh=True, backfill from
             `user_client.iter_dialogs(limit=50, archived=False)` filtering private non-bot non-self
             users with genuine manual outgoing messages (guarded by TelegramTemporaryError).
        """
        now_ts = time.time()
        by_uid: Dict[int, Dict[str, Any]] = {}

        # 1. Live Redis Sorted Set
        if self.redis_conn is not None and hasattr(self.redis_conn, "zrevrange"):
            try:
                raw_rows = self.redis_conn.zrevrange(RECENT_MANUAL_CHATS_KEY, 0, max(limit, 10) - 1, withscores=True) or []
                for member, score in raw_rows:
                    ms = member.decode("utf-8") if isinstance(member, bytes) else str(member)
                    if not ms.isdigit():
                        continue
                    uid = int(ms)
                    if uid <= 0 or uid == 777000 or (self._me_id and uid == int(self._me_id)):
                        continue
                    meta_obj: Dict[str, Any] = {}
                    if hasattr(self.redis_conn, "hget"):
                        raw_m = self.redis_conn.hget(RECENT_MANUAL_META_KEY, ms)
                        if raw_m:
                            meta_obj = json.loads(raw_m.decode("utf-8") if isinstance(raw_m, bytes) else raw_m)
                    uname = str(meta_obj.get("username") or "").strip().lstrip("@")
                    disp = str(meta_obj.get("display_name") or "").strip()
                    by_uid[uid] = {
                        "user_id": uid,
                        "username": uname,
                        "display_name": disp or (f"@{uname}" if uname else str(uid)),
                        "label": str(meta_obj.get("label") or (f"@{uname}" if uname else (disp or str(uid)))),
                        "last_ts": float(score),
                    }
            except Exception as exc:
                logger.debug(f"get_recent_manual_chats Redis read note: {exc}")

        if not by_uid and self._recent_manual_mem:
            for uid, meta_obj in self._recent_manual_mem.items():
                by_uid[int(uid)] = dict(meta_obj)

        # 1b. Zero-RPC Postgres fallback (fills gaps instantly when top 50 Telegram dialogs are mostly channels)
        if len(by_uid) < int(limit):
            conn = self._conn()
            if conn is not None:
                _, known_auto_texts_db = self._load_auto_message_signatures()
                try:
                    with conn.cursor(cursor_factory=RealDictCursor) as cur:
                        cur.execute(
                            """
                            SELECT lc.telegram_user_id, lc.contact_username,
                                   cm.telegram_msg_id, cm.content_text, cm.created_at
                            FROM conversation_messages cm
                            JOIN lead_conversations lc ON lc.id = cm.conversation_id
                            WHERE cm.sender_role = 'tamer_human'
                              AND lc.telegram_user_id IS NOT NULL
                              AND lc.telegram_user_id > 0
                            ORDER BY cm.created_at DESC
                            LIMIT 120;
                            """
                        )
                        for row in cur.fetchall() or []:
                            uid = int(row.get("telegram_user_id") or 0)
                            if uid <= 0 or uid == 777000 or (self._me_id and uid == int(self._me_id)):
                                continue
                            txt = str(row.get("content_text") or "").strip()
                            if not txt or is_automated_outreach_or_bot_message(
                                txt,
                                telegram_msg_id=row.get("telegram_msg_id"),
                                known_auto_texts=known_auto_texts_db,
                                dispatch_queue=self.dispatch_queue,
                            ):
                                continue
                            # Skip bare 1-char punctuation artifacts like "؟"
                            if len(re.sub(r"[^\w\u0621-\u064A]+", "", txt)) < 2:
                                continue
                            ts_val = _msg_unix_ts(row.get("created_at"))
                            uname = str(row.get("contact_username") or "").strip().lstrip("@")
                            existing = by_uid.get(uid)
                            if not existing or ts_val > float(existing.get("last_ts", 0.0)):
                                by_uid[uid] = {
                                    "user_id": uid,
                                    "username": uname,
                                    "display_name": f"@{uname}" if uname else str(uid),
                                    "label": f"@{uname}" if uname else str(uid),
                                    "last_ts": float(ts_val),
                                }
                                self.record_recent_manual_chat(uid, username=uname, display_name=(f"@{uname}" if uname else str(uid)), ts=ts_val)
                except Exception as exc:
                    logger.debug(f"get_recent_manual_chats DB backfill note: {exc}")
                    try:
                        conn.rollback()
                    except Exception:
                        pass

        # 2. Cold-start / explicit refresh backfill from Telethon iter_dialogs(limit=50, archived=False)
        gd_fw, gd_rem = is_method_floodwait_active(self.redis_conn, "get_dialogs")
        if gd_fw:
            logger.info(f"get_recent_manual_chats: get_dialogs cooldown active ({gd_rem}s); returning cached/DB items.")
        need_backfill = (not gd_fw) and (len(by_uid) < int(limit) or bool(force_refresh)) and self.user_client is not None
        if need_backfill:
            dialogs: List[Any] = []
            last_err: Optional[Exception] = None
            for attempt in range(2):
                dialogs = []
                try:
                    if hasattr(self.user_client, "iter_dialogs"):
                        try:
                            async for dlg in self.user_client.iter_dialogs(limit=50, archived=False):
                                dialogs.append(dlg)
                        except TypeError:
                            dialogs = []
                            async for dlg in self.user_client.iter_dialogs(limit=50):
                                dialogs.append(dlg)
                    elif hasattr(self.user_client, "get_dialogs"):
                        dialogs = await self.user_client.get_dialogs(limit=50)
                    last_err = None
                    break
                except Exception as exc:
                    if exc.__class__.__name__ == "FloodWaitError" or hasattr(exc, "seconds"):
                        record_method_floodwait(self.redis_conn, "get_dialogs", int(getattr(exc, "seconds", 60) or 60))
                        last_err = exc
                        break
                    if not is_transient_telegram_error(exc):
                        raise
                    last_err = exc
                    logger.warning(
                        f"get_recent_manual_chats: transient Telegram error on GetDialogs "
                        f"(attempt {attempt + 1}/2): {type(exc).__name__}: {exc}"
                    )
                    if attempt == 0:
                        await asyncio.sleep(2.0)
            if last_err is not None:
                if by_uid:
                    logger.warning("get_recent_manual_chats: serving cached Redis items after transient Telegram error.")
                else:
                    raise TelegramTemporaryError(
                        "تيليجرام يواجه بطئاً مؤقتاً الآن (GetDialogsRequest)."
                    ) from last_err
            else:
                _, known_auto_texts = self._load_auto_message_signatures()
                history_lookups = 0
                for dlg in dialogs:
                    if not getattr(dlg, "is_user", False):
                        continue
                    ent = getattr(dlg, "entity", None)
                    if not ent:
                        continue
                    if (
                        getattr(ent, "bot", False)
                        or getattr(ent, "is_self", False)
                        or getattr(ent, "deleted", False)
                        or getattr(ent, "broadcast", False)
                        or getattr(ent, "megagroup", False)
                    ):
                        continue
                    uid = int(getattr(ent, "id", 0) or 0)
                    if uid <= 0 or uid == 777000 or (self._me_id and uid == int(self._me_id)):
                        continue
                    uname = str(getattr(ent, "username", "") or "").strip().lstrip("@")
                    first = str(getattr(ent, "first_name", "") or "").strip()
                    last = str(getattr(ent, "last_name", "") or "").strip()
                    disp = " ".join(p for p in (first, last) if p).strip() or (f"@{uname}" if uname else str(uid))

                    found_ts: Optional[float] = None
                    top_msg = getattr(dlg, "message", None)
                    if top_msg is not None and bool(getattr(top_msg, "out", False)):
                        t_txt = str(getattr(top_msg, "raw_text", None) or getattr(top_msg, "message", None) or "").strip()
                        t_id = getattr(top_msg, "id", None)
                        if not is_automated_outreach_or_bot_message(
                            t_txt,
                            telegram_msg_id=t_id,
                            known_auto_texts=known_auto_texts,
                            dispatch_queue=self.dispatch_queue,
                        ):
                            found_ts = _msg_unix_ts(getattr(top_msg, "date", None))

                    # If top message is incoming (or automated), inspect up to last 6 msgs for a genuine manual reply
                    if found_ts is None and history_lookups < 15 and hasattr(self.user_client, "get_messages"):
                        history_lookups += 1
                        try:
                            recent_msgs = await self.user_client.get_messages(ent, limit=6)
                            for m in list(recent_msgs or []):
                                if not bool(getattr(m, "out", False)):
                                    continue
                                m_txt = str(getattr(m, "raw_text", None) or getattr(m, "message", None) or "").strip()
                                if not m_txt:
                                    continue
                                if is_automated_outreach_or_bot_message(
                                    m_txt,
                                    telegram_msg_id=getattr(m, "id", None),
                                    known_auto_texts=known_auto_texts,
                                    dispatch_queue=self.dispatch_queue,
                                ):
                                    continue
                                found_ts = _msg_unix_ts(getattr(m, "date", None))
                                break
                        except Exception as exc:
                            if is_transient_telegram_error(exc):
                                break
                            logger.debug(f"get_recent_manual_chats: dialog history check skipped for {uid}: {exc}")

                    if found_ts is not None:
                        existing = by_uid.get(uid)
                        if not existing or found_ts > float(existing.get("last_ts", 0.0)):
                            by_uid[uid] = {
                                "user_id": uid,
                                "username": uname,
                                "display_name": disp,
                                "label": f"@{uname}" if uname else disp,
                                "last_ts": float(found_ts),
                            }
                            self.record_recent_manual_chat(uid, username=uname, display_name=disp, ts=found_ts)

        ranked = sorted(by_uid.values(), key=lambda x: float(x.get("last_ts", 0.0)), reverse=True)[: int(limit)]
        for it in ranked:
            it["rel_time_ar"] = format_relative_time_ar(float(it.get("last_ts", 0.0)), now_ts=now_ts)
        return ranked

    async def _show_recent_manual_picker(
        self,
        chat_id: int,
        edit_msg_id: Optional[int] = None,
        force_refresh: bool = False,
    ) -> None:
        try:
            items = await self.get_recent_manual_chats(limit=5, force_refresh=force_refresh)
            txt, kb = render_recent_manual_picker(items, temp_error=False)
        except TelegramTemporaryError as tg_err:
            logger.warning(f"Copilot recent manual picker temp error: {tg_err}")
            txt, kb = render_recent_manual_picker([], temp_error=True)
        if edit_msg_id:
            await self.control_bot.edit_message_text(edit_msg_id, txt, reply_markup=kb, chat_id=chat_id)
        else:
            await self.control_bot.send_message(txt, reply_markup=kb, chat_id=chat_id)

    @staticmethod
    def merge_raw_messages_into_turns(raw_msgs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Merge consecutive multi-bubble messages by role while keeping automated outreach isolated."""
        turns: List[Dict[str, Any]] = []
        for rm in raw_msgs or []:
            txt = str(rm.get("content_text") or rm.get("text") or "").strip()
            if not txt:
                continue
            low = txt.lower()
            if low in ("[empty]", "[sticker]", "[client sent a sticker]", "[tamer sent a sticker]"):
                continue
            role_raw = str(rm.get("sender_role") or rm.get("role") or "lead").lower()
            is_auto = bool(rm.get("is_automated")) or role_raw in (
                "automated_outreach", "outreach", "auto_reply", "ai_copilot", "bot", "system"
            )
            if is_auto:
                norm = "auto"
                canonical_role = "automated_outreach"
            elif role_raw in ("lead", "user", "client", "inbound"):
                norm = "lead"
                canonical_role = "lead"
            else:
                norm = "tamer"
                canonical_role = "tamer_human"
            if turns and turns[-1]["_norm"] == norm:
                turns[-1]["content_text"] += "\n" + txt
                turns[-1]["bubble_count"] += 1
            else:
                turns.append({
                    "_norm": norm,
                    "sender_role": canonical_role,
                    "is_automated": is_auto,
                    "content_text": txt,
                    "bubble_count": 1,
                    "created_at": str(rm.get("created_at") or ""),
                })
        return [{k: v for k, v in t.items() if k != "_norm"} for t in turns[-25:]]

    def _stash_study_payload(self, study_key: str, payload: Dict[str, Any]) -> None:
        self._study_cache[study_key] = payload
        if self.redis_conn is not None:
            try:
                self.redis_conn.set(f"copilot:study:{study_key}", json.dumps(payload, ensure_ascii=False), ex=7200)
            except Exception:
                pass

    def _load_study_payload(self, study_key: str) -> Optional[Dict[str, Any]]:
        if study_key in self._study_cache:
            return self._study_cache[study_key]
        if self.redis_conn is not None:
            try:
                raw = self.redis_conn.get(f"copilot:study:{study_key}")
                if raw:
                    data = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                    self._study_cache[study_key] = data
                    return data
            except Exception:
                pass
        return None

    def _drop_study_payload(self, study_key: str) -> None:
        self._study_cache.pop(study_key, None)
        if self.redis_conn is not None:
            try:
                self.redis_conn.delete(f"copilot:study:{study_key}")
            except Exception:
                pass

    def _schedule_manual_study_nudge(self, conv_id: int, label: str, delay_sec: float = 180.0) -> None:
        """Debounced 3-min quiet-period study nudge (rate-limited 1/2h per chat, NEVER silent-save)."""
        now = time.time()
        cd_key = f"copilot:study_nudge_cd:{int(conv_id)}"
        last_nudge = self._manual_nudge_cooldown.get(int(conv_id), 0.0)
        if (now - last_nudge) < 7200:
            return
        if self.redis_conn is not None:
            try:
                if self.redis_conn.get(cd_key):
                    return
            except Exception:
                pass

        old_task = self._manual_nudge_tasks.get(int(conv_id))
        if old_task and not old_task.done():
            old_task.cancel()

        async def _delayed_nudge() -> None:
            try:
                await asyncio.sleep(delay_sec)
                if self.shutdown_event is not None and self.shutdown_event.is_set():
                    return
                hist = self.get_conversation_history(conv_id, max_messages=10)
                if not any(str(m.get("sender_role", "")).lower() == "lead" for m in hist):
                    return
                self._manual_nudge_cooldown[int(conv_id)] = time.time()
                if self.redis_conn is not None:
                    try:
                        self.redis_conn.set(cd_key, "1", ex=7200)
                    except Exception:
                        pass
                clean_lbl = f"@{str(label).lstrip('@')}" if not str(label).lstrip("@").isdigit() else str(label)
                await self.control_bot.broadcast_message(
                    f"🎓 شوفتك رديت بنفسك على <b>{esc(clean_lbl)}</b> — تحب أدرس الشات ده وأتعلم منه؟",
                    reply_markup={
                        "inline_keyboard": [[
                            {"text": "🎓 ادرسه الآن", "callback_data": f"sc:study_conv:{int(conv_id)}"},
                            {"text": "تجاهل", "callback_data": f"sc:study_nudge_skip:{int(conv_id)}"},
                        ]]
                    },
                    disable_notification=True,
                )
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug(f"Manual study nudge skipped for conv {conv_id}: {exc}")

        try:
            self._manual_nudge_tasks[int(conv_id)] = asyncio.create_task(_delayed_nudge())
        except RuntimeError:
            pass

    async def study_manual_chat(
        self,
        chat_id: int,
        target: str,
        conv_id: Optional[int] = None,
        owner_correction: Optional[str] = None,
        reuse_study_key: Optional[str] = None,
    ) -> Optional[str]:
        """
        Read last 25 messages of a Telegram chat (read-only), analyze WHY the owner replied that way
        via Smart Coach, stash result in Redis (TTL 2h) WITHOUT saving anything to memory yet,
        and send the Human-in-the-Loop Approval Card.
        """
        if owner_correction and reuse_study_key:
            cached = self._load_study_payload(reuse_study_key)
            if not cached:
                await self.control_bot.send_message("⚠️ انتهت صلاحية بيانات الدراسة — أعد إرسال /learn @username.", chat_id=chat_id)
                return None
            turns = cached.get("turns") or []
            target_label = str(cached.get("target_label") or target)
            conv_id = cached.get("conv_id")
            lead_meta = cached.get("lead_meta") or {}
        else:
            raw_target = str(target or "").strip()
            clean_target = raw_target
            if "t.me/" in clean_target.lower():
                clean_target = clean_target.split("t.me/", 1)[1].split("?", 1)[0].strip("/")
            clean_target = clean_target.lstrip("@")
            conv = self.get_conversation_by_id(int(conv_id)) if conv_id else None
            if conv is None and clean_target:
                conn = self._conn()
                if conn is not None:
                    try:
                        with conn.cursor(cursor_factory=RealDictCursor) as cur:
                            if clean_target.isdigit():
                                cur.execute("SELECT * FROM lead_conversations WHERE telegram_user_id = %s LIMIT 1;", (int(clean_target),))
                            else:
                                cur.execute("SELECT * FROM lead_conversations WHERE LOWER(contact_username) = LOWER(%s) LIMIT 1;", (clean_target,))
                            row = cur.fetchone()
                            if row:
                                conv = dict(row)
                                conv_id = int(conv["id"])
                    except Exception:
                        pass

            target_label = (
                f"@{conv.get('contact_username')}" if conv and conv.get("contact_username")
                else (clean_target if clean_target.isdigit() else f"@{clean_target}")
            )
            lead_meta = {
                "contact_username": (conv.get("contact_username") if conv else (None if clean_target.isdigit() else clean_target)),
                "channel_username": (conv.get("channel_username") if conv else None),
            }

            raw_msgs: List[Dict[str, Any]] = []
            known_auto_ids, known_auto_texts = self._load_auto_message_signatures(conv_id=conv_id)
            if self.user_client is not None and hasattr(self.user_client, "get_entity") and hasattr(self.user_client, "get_messages"):
                entity_ref: Any = int(conv["telegram_user_id"]) if (conv and conv.get("telegram_user_id")) else (
                    int(clean_target) if clean_target.isdigit() else clean_target
                )
                rw_blocked, rw_rem = is_method_floodwait_active(self.redis_conn, "resolve_username")
                if isinstance(entity_ref, str) and rw_blocked:
                    logger.info(f"ManualChatStudy: resolve_username cooldown ({rw_rem}s) — using DB history only for {target_label}.")
                else:
                    try:
                        entity = await self.user_client.get_entity(entity_ref)
                        if getattr(entity, "broadcast", False) or getattr(entity, "megagroup", False) or getattr(entity, "bot", False):
                            await self.control_bot.send_message(
                                f"⚠️ <b>{esc(target_label)}</b> ليست محادثة شخصية مع عميل (قناة/جروب/بوت) — اختر حساب عميل شخصي.",
                                chat_id=chat_id,
                            )
                            return None
                        if getattr(entity, "username", None):
                            target_label = f"@{entity.username}"
                        elif clean_target.isdigit():
                            fn = str(getattr(entity, "first_name", "") or "").strip()
                            ln = str(getattr(entity, "last_name", "") or "").strip()
                            full_nm = " ".join(p for p in (fn, ln) if p).strip()
                            if full_nm:
                                target_label = full_nm
                        tg_msgs = await self.user_client.get_messages(entity, limit=25)
                        for m in reversed(list(tg_msgs or [])):
                            txt = (getattr(m, "raw_text", None) or getattr(m, "message", None) or "").strip()
                            if not txt:
                                continue
                            is_out = bool(getattr(m, "out", False))
                            if is_out:
                                is_auto = is_automated_outreach_or_bot_message(
                                    txt,
                                    telegram_msg_id=getattr(m, "id", None),
                                    known_auto_msg_ids=known_auto_ids,
                                    known_auto_texts=known_auto_texts,
                                    dispatch_queue=self.dispatch_queue,
                                )
                                s_role = "automated_outreach" if is_auto else "tamer_human"
                            else:
                                is_auto = False
                                s_role = "lead"
                            raw_msgs.append({
                                "sender_role": s_role,
                                "is_automated": is_auto,
                                "content_text": txt,
                                "created_at": str(getattr(m, "date", "") or ""),
                            })
                    except Exception as tg_err:
                        if tg_err.__class__.__name__ == "FloodWaitError" or hasattr(tg_err, "seconds"):
                            record_method_floodwait(self.redis_conn, "resolve_username", int(getattr(tg_err, "seconds", 60) or 60))
                        logger.warning(f"ManualChatStudy: Telethon read failed for {target_label}: {type(tg_err).__name__}: {tg_err}")

            if not raw_msgs and conv_id:
                for hm in self.get_conversation_history(int(conv_id), max_messages=25):
                    h_role = str(hm.get("sender_role") or "lead").lower()
                    h_txt = str(hm.get("content_text") or "").strip()
                    h_is_out = h_role not in ("lead", "user", "client", "inbound")
                    h_is_auto = h_is_out and is_automated_outreach_or_bot_message(
                        h_txt,
                        sender_role=h_role,
                        telegram_msg_id=hm.get("telegram_msg_id"),
                        known_auto_msg_ids=known_auto_ids,
                        known_auto_texts=known_auto_texts,
                        dispatch_queue=self.dispatch_queue,
                    )
                    raw_msgs.append({
                        "sender_role": "automated_outreach" if h_is_auto else ("tamer_human" if h_is_out else "lead"),
                        "is_automated": h_is_auto,
                        "content_text": h_txt,
                        "created_at": str(hm.get("created_at") or ""),
                    })

            turns = self.merge_raw_messages_into_turns(raw_msgs)
            if not turns:
                await self.control_bot.send_message(
                    f"⚠️ لم أجد رسائل كافية لدراسة الشات <b>{esc(target_label)}</b>.",
                    chat_id=chat_id,
                )
                return None
            if not any(str(t.get("sender_role") or "") == "tamer_human" for t in turns):
                await self.control_bot.send_message(
                    f"⚠️ لم أجد ردوداً يدوية منك داخل <b>{esc(target_label)}</b> — الرسائل الصادرة كلها رسائل حملة آلية/بوت فقط.\n"
                    "<i>(لا يتم التعلّم من القوالب الآلية لحماية أسلوبك الحقيقي.)</i>",
                    chat_id=chat_id,
                )
                return None

        active_rules = (
            self.learner.get_active_instructions_detailed(limit=30)
            if hasattr(self.learner, "get_active_instructions_detailed")
            else []
        )
        await self.control_bot.send_message(
            f"🔍 جارٍ قراءة وتحليل ردودك في <b>{esc(target_label)}</b> ({len(turns)} دور محادثة)...",
            chat_id=chat_id,
        )
        study_res = await self.brain.study_manual_chat_turns(
            target_label=target_label,
            turns=turns,
            active_rules=active_rules,
            owner_correction=owner_correction,
            lead_meta=lead_meta,
        )
        study_key = reuse_study_key or f"{int(time.time())}_{abs(hash(target_label)) % 99999}"
        payload = {
            "target_label": target_label,
            "conv_id": conv_id,
            "turns": turns,
            "lead_meta": lead_meta,
            "study": study_res.to_dict(),
        }
        self._stash_study_payload(study_key, payload)
        card_text, card_kb = render_manual_study_card(study_key, payload["study"], target_label)
        await self.control_bot.send_message(card_text, reply_markup=card_kb, chat_id=chat_id)
        return study_key

    async def _apply_manual_study_approval(self, chat_id: int, study_key: str, save_rule: bool, bot_msg_id: Optional[int] = None) -> None:
        payload = self._load_study_payload(study_key)
        if not payload:
            await self.control_bot.send_message("⚠️ انتهت صلاحية بطاقة الدراسة (TTL ساعتان) — أعد إرسال /learn @username.", chat_id=chat_id)
            return
        study = payload.get("study") or {}
        target_label = str(payload.get("target_label") or "")
        examples = study.get("golden_examples") or []

        saved_mem = 0
        saved_fb = 0
        for ex in examples[:3]:
            ct = str(ex.get("client_turn") or "").strip()
            rep = str(ex.get("owner_reply") or "").strip()
            intent = str(ex.get("intent") or "GENERAL_NEGOTIATION").upper().strip()
            note = str(ex.get("scenario_note") or "")
            if not ct or not rep:
                continue
            ok_mem = False
            try:
                ok_mem = await self.style_memory.upsert_episode(
                    client_turn_context=ct,
                    tamer_reply=rep,
                    intent_tag=intent,
                    language=detect_language(ct),
                    outcome="OWNER_TAUGHT",
                    why_it_worked=note or str(study.get("why_owner_replied_ar") or "")[:240],
                    outcome_weight=4.5,
                    source="manual_learn",
                )
            except Exception as exc:
                logger.warning(f"ManualChatStudy: style_memory upsert failed: {exc}")
            if ok_mem:
                saved_mem += 1
            else:
                fid = self.learner.add_taught_example(ct, rep, intent=intent)
                if fid:
                    saved_fb += 1

        new_rule_id = 0
        deactivated_ids: List[int] = []
        prop_rule = str(study.get("proposed_rule") or "").strip()
        if save_rule and prop_rule:
            new_rule_id = self.learner.add_gemini_instruction(
                instruction_text=prop_rule,
                trigger_context=f"تعلم يدوي من {target_label}",
                intent="GLOBAL_RULE",
            )
            deact_req = study.get("deactivate_rule_ids") or []
            if deact_req and hasattr(self.learner, "deactivate_instructions"):
                deactivated_ids = self.learner.deactivate_instructions(deact_req, reason=f"superseded_by:#{new_rule_id}")

        self._drop_study_payload(study_key)

        done_lines = [f"✅ <b>تم حفظ التعلّم من {esc(target_label)}!</b>"]
        done_lines.append(f"• أمثلة أسلوب محفوظة في الذاكرة (Style-RAG): <b>{saved_mem}</b>" + (f" (+{saved_fb} في السجل الاحتياطي)" if saved_fb else ""))
        if save_rule and new_rule_id:
            done_lines.append(f"• قاعدة عامة جديدة (#{new_rule_id}): {esc(prop_rule, 240)}")
            if deactivated_ids:
                done_lines.append(f"• تم إيقاف قواعد متعارضة: {'، '.join(f'#{i}' for i in deactivated_ids)}")
        elif not save_rule and prop_rule:
            done_lines.append("• تم حفظ أمثلة الأسلوب فقط بدون قاعدة عامة.")

        kb = None
        if new_rule_id or deactivated_ids:
            undo_key = f"study_{study_key}"
            undo_payload = {"new_rule_id": int(new_rule_id), "reactivate_ids": list(deactivated_ids)}
            self._rule_undo_map[undo_key] = undo_payload
            if self.redis_conn is not None:
                try:
                    self.redis_conn.set(f"copilot:rule_undo:{undo_key}", json.dumps(undo_payload), ex=86400)
                except Exception:
                    pass
            kb = {"inline_keyboard": [[{"text": "↩️ تراجع عن القاعدة", "callback_data": f"sc:rule_undo:{undo_key}"}]]}

        if bot_msg_id:
            await self.control_bot.edit_message_text(bot_msg_id, "\n".join(done_lines), reply_markup=kb, chat_id=chat_id)
        else:
            await self.control_bot.send_message("\n".join(done_lines), reply_markup=kb, chat_id=chat_id)

    def _get_card_msgs(self, feedback_id: int, fallback_chat_id: Optional[int] = None, fallback_msg_id: Optional[int] = None) -> Dict[int, int]:
        out: Dict[int, int] = dict(self._card_msgs_mem.get(int(feedback_id), {}))
        if not out and self.redis_conn is not None and hasattr(self.redis_conn, "hgetall"):
            try:
                raw = self.redis_conn.hgetall(f"{CARD_MSGS_PREFIX}{feedback_id}") or {}
                for k, v in raw.items():
                    ks = k.decode() if isinstance(k, bytes) else str(k)
                    vs = v.decode() if isinstance(v, bytes) else str(v)
                    out[int(ks)] = int(vs)
            except Exception:
                pass
        if not out and fallback_chat_id and fallback_msg_id:
            out[int(fallback_chat_id)] = int(fallback_msg_id)
        return out

    async def _ensure_main_account_authorized(self) -> None:
        allow_main = os.getenv("COPILOT_ALLOW_MAIN_ACCOUNT", "true").strip().lower() in ("1", "true", "yes", "on")
        if not allow_main or not self.user_client:
            return
        try:
            me = await self.user_client.get_me()
            if me and getattr(me, "id", None):
                self._me_id = int(me.id)
                self.control_bot.add_owner_id(int(me.id))
        except Exception:
            pass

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

    async def _unread_scan_trigger_loop(self) -> None:
        """Optional Redis trigger (`copilot:unread_scan:trigger`) for live read-only diagnostics."""
        while not self.shutdown_event.is_set():
            try:
                if self.redis_conn is not None and self.redis_conn.get("copilot:unread_scan:trigger"):
                    self.redis_conn.delete("copilot:unread_scan:trigger")
                    items_nc = await self.unread_scanner.scan_unread_leads(
                        self.user_client, self._conn(), filter_mode="non_contacts"
                    )
                    self._save_unread_queue(items_nc, mode="non_contacts")
                    items_cp = [x for x in items_nc if x.get("source_tag") == "campaign"]
                    self._save_unread_queue(items_cp, mode="campaign_only")
                    self.redis_conn.set(
                        "copilot:unread_scan:result",
                        json.dumps({"non_contacts": len(items_nc), "campaign_only": len(items_cp)}),
                        ex=3600,
                    )
                    logger.info(
                        f"UnreadLeadScanner live trigger complete: non_contacts={len(items_nc)}, campaign_only={len(items_cp)}"
                    )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning(f"UnreadLeadScanner trigger error: {type(exc).__name__}: {exc}")
            await asyncio.sleep(3)

    async def _admin_pending_watcher_loop(self) -> None:
        """0-token background watcher checking stalled agreed_to_trial/awaiting_admin leads every 15 min."""
        while not self.shutdown_event.is_set():
            try:
                if is_copilot_enabled(self.redis_conn):
                    await self.check_admin_pending_followups()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug(f"AdminPendingWatcher loop note: {exc}")
            try:
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=900)
            except asyncio.TimeoutError:
                pass

    async def on_admin_channels_synced(self, admin_usernames, admin_channel_ids=None) -> int:
        """
        Closed-loop Admin Detection hooked into 2-hour Auto Folder Sync (My_Channels).
        When an active lead_conversations channel becomes Admin:
          1) Mark stage = 'ADMIN_GRANTED'
          2) Upsert scrubbed + price-normalized winning turns into copilot_style_memory (weight=4.5)
          3) Push warm onboarding card asking for dedicated custom Invite Link.
        """
        clean_names = {str(u or "").strip().lstrip("@").lower() for u in (admin_usernames or set()) if str(u or "").strip()}
        if not clean_names:
            return 0
        conn = self._conn()
        if conn is None:
            return 0

        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT lc.id, lc.contact_username, lc.telegram_user_id, lc.stage, l.channel_username
                    FROM lead_conversations lc
                    JOIN leads l ON l.id = COALESCE(lc.lead_id, lc.inherited_lead_id)
                    WHERE UPPER(COALESCE(lc.stage, '')) NOT IN ('CLOSED_WON', 'DECLINED', 'ADMIN_GRANTED', 'REFERRED_TO_OWNER')
                      AND LOWER(REPLACE(COALESCE(l.channel_username, ''), '@', '')) = ANY(%s);
                    """,
                    (list(clean_names),),
                )
                matches = [dict(r) for r in cur.fetchall()]
        except Exception as exc:
            logger.debug(f"on_admin_channels_synced query note: {exc}")
            return 0

        if not matches:
            return 0

        from app.sales_copilot.gemini_sales_brain import PIIScrubber
        from scripts.mine_tamer_chats import normalize_legacy_prices

        scrubber = PIIScrubber()
        processed = 0
        for conv in matches:
            cid = int(conv["id"])
            self.update_conversation(cid, stage="ADMIN_GRANTED")
            turns = self.get_last_5_messages(cid)
            # Extract winning (lead -> tamer) persuasion pairs and store at weight=4.5
            for i in range(len(turns) - 1):
                if str(turns[i].get("sender_role", "")).lower() == "lead" and str(turns[i + 1].get("sender_role", "")).lower() != "lead":
                    l_txt, _ = scrubber.scrub(str(turns[i].get("content_text") or ""), conv.get("contact_username"), conv.get("channel_username"))
                    t_txt, _ = scrubber.scrub(str(turns[i + 1].get("content_text") or ""), conv.get("contact_username"), conv.get("channel_username"))
                    l_norm = normalize_legacy_prices(l_txt)
                    t_norm = normalize_legacy_prices(t_txt)
                    if len(l_norm) >= 4 and len(t_norm) >= 4:
                        try:
                            await self.style_memory.upsert_episode(
                                client_turn_context=l_norm[:400],
                                tamer_reply=t_norm[:500],
                                intent_tag="ADMIN_ASK",
                                language=detect_language(l_norm),
                                outcome="ADMIN_GRANTED",
                                outcome_weight=4.5,
                                source="admin_win",
                            )
                        except Exception:
                            pass

            opts = [
                {"text": "تسلم يغالي تم استلام صلاحية الأدمن بنجاح 🤝 ممكن تنشئلي رابط دعوة خاص باسمي وتبعتهولي عشان نتابع عدد الأعضاء بشفافية ونبدأ فوراً؟", "action_tag": "NONE", "should_pin": True},
                {"text": "نورت الدنيا يغالي ❤️ كل حاجة تمام (نشر وحذف فقط). ابعتلي رابط الدعوة المخصص ليا وأبدأ أدخللك متداولين حالاً.", "action_tag": "NONE", "should_pin": True},
                {"text": "تمام يا غالي، اعملي رابط دعوة باسمي عشان تحسب بنفسك كل عضو بيدخل من عندي وبالتوفيق لينا سوا 🤝", "action_tag": "NONE", "should_pin": True},
            ]
            fid = self.learner.create_pending_card(
                conversation_id=cid,
                trigger_message_text="[تم اكتشاف رفعك أدمن تلقائياً في My_Channels]",
                detected_intent="ADMIN_GRANTED",
                stage="ADMIN_GRANTED",
                route_mode="admin_onboarding",
                coach_tip="🎉 تم رصد القناة في My_Channels! أرسل الترحيب واطلب رابط الدعوة المخصص.",
                options=opts,
            )
            lead_label = f"@{conv.get('contact_username')}" if conv.get("contact_username") else str(conv.get("telegram_user_id"))
            dry_run = is_copilot_dry_run(self.redis_conn)
            card_txt = render_suggestion_card(
                lead_label=lead_label,
                stage="ADMIN_GRANTED",
                route_mode="llm_low",
                incoming_text="تم إضافة القناة تلقائياً لمجلد My_Channels (أدمن فعلي!).",
                coach_tip="🎉 مبروك! تم ترقية المرحلة إلى ADMIN_GRANTED وحفظ المحادثة في Style-RAG بوزن 4.5.",
                options=opts,
                dry_run=dry_run,
                model_used="admin_sync",
            )
            kb = build_suggestion_keyboard(fid, "ADMIN_GRANTED", pin_override=False, dry_run=dry_run)
            sent_map = await self.control_bot.broadcast_message(card_txt, reply_markup=kb)
            if sent_map:
                self._save_card_msgs(fid, sent_map)
                self.learner.set_control_bot_msg_id(fid, next(iter(sent_map.values())))
            processed += 1
        return processed

    async def check_admin_pending_followups(self) -> int:
        """0-token check: triggers ONE gentle follow-up card if awaiting_admin/agreed_to_trial stalls 20-48h."""
        conn = self._conn()
        if conn is None:
            return 0
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT lc.*, l.channel_username
                    FROM lead_conversations lc
                    LEFT JOIN leads l ON l.id = COALESCE(lc.lead_id, lc.inherited_lead_id)
                    WHERE UPPER(COALESCE(lc.stage, '')) IN ('AGREED_TO_TRIAL', 'AWAITING_ADMIN', 'ADMIN_PENDING', 'TRIAL_SETUP')
                      AND lc.mode = 'copilot'
                      AND COALESCE(lc.last_lead_msg_at, lc.last_ai_msg_at, lc.updated_at)
                          BETWEEN NOW() - INTERVAL '48 hours' AND NOW() - INTERVAL '20 hours'
                    ORDER BY lc.updated_at ASC
                    LIMIT 3;
                    """
                )
                rows = [dict(r) for r in cur.fetchall()]
        except Exception as exc:
            logger.debug(f"AdminPendingWatcher query note: {exc}")
            return 0

        if not rows:
            return 0

        sent_count = 0
        for conv in rows:
            cid = int(conv["id"])
            if str(conv.get("stage") or "").upper() in TERMINAL_STAGES:
                continue
            if self.redis_conn is not None:
                try:
                    uname = str(conv.get("contact_username") or "").strip().lstrip("@").lower()
                    tg_id = conv.get("telegram_user_id")
                    if (uname and self.redis_conn.sismember("outreach:dnc_contacts", uname)) or (
                        tg_id and self.redis_conn.sismember("outreach:dnc_contacts", str(tg_id))
                    ):
                        continue
                except Exception:
                    pass
            nudge_key = f"copilot:admin_nudge_sent:{cid}"
            if self.redis_conn is not None:
                try:
                    if self.redis_conn.get(nudge_key):
                        continue
                    self.redis_conn.set(nudge_key, "1", ex=86400 * 7)
                except Exception:
                    pass

            nudge_instruction = (
                "العميل وافق على التجربة أو رفع الأدمن وتوقف عن الرد من ~24 ساعة. "
                "اكتب تذكير مصري لطيف جداً وقصير بدون ضغط أو إلحاح، وطمّنه إن صلاحية الأدمن نشر وحذف فقط مع رابط دعوة خاص."
            )
            recent_msgs = self.get_last_5_messages(cid)
            dec = self.router.route("متابعة رفع أدمن")
            brain_out = await self.brain.generate(
                decision=dec,
                current_stage=conv.get("stage", "AWAITING_ADMIN"),
                latest_lead_message="[متابعة هادئة بعد 24 ساعة بدون رد]",
                recent_messages=recent_msgs,
                pinned_message_text=conv.get("pinned_message_text"),
                summary_notes=conv.get("summary_notes"),
                turn_instruction=nudge_instruction,
                force_ai=True,
            )
            opt_dicts = brain_out.to_option_dicts()
            fid = self.learner.create_pending_card(
                conversation_id=cid,
                trigger_message_text="[متابعة 24 ساعة — بانتظار رفع الأدمن]",
                detected_intent="ADMIN_FOLLOWUP_24H",
                stage=conv.get("stage", "AWAITING_ADMIN"),
                route_mode=brain_out.route_mode,
                coach_tip="⏰ مرّ أكثر من 20 ساعة بدون رد — اقتراح متابعة واحدة هادئة بدون ضغط.",
                options=opt_dicts,
                model_used=brain_out.model_used,
                input_tokens=brain_out.input_tokens,
                output_tokens=brain_out.output_tokens,
                estimated_cost_usd=brain_out.estimated_cost_usd,
            )
            lead_label = f"@{conv.get('contact_username')}" if conv.get("contact_username") else str(conv.get("telegram_user_id"))
            dry_run = is_copilot_dry_run(self.redis_conn)
            card_txt = render_suggestion_card(
                lead_label=lead_label,
                stage=conv.get("stage", "AWAITING_ADMIN"),
                route_mode=brain_out.route_mode,
                incoming_text="⏰ متابعة تلقائية (20–24 ساعة بدون رد)",
                coach_tip=brain_out.coach_tip,
                options=opt_dicts,
                dry_run=dry_run,
                model_used=brain_out.model_used,
            )
            kb = build_suggestion_keyboard(fid, conv.get("stage", "AWAITING_ADMIN"), pin_override=False, dry_run=dry_run)
            sent_map = await self.control_bot.broadcast_message(card_txt, reply_markup=kb)
            if sent_map:
                self._save_card_msgs(fid, sent_map)
                self.learner.set_control_bot_msg_id(fid, next(iter(sent_map.values())))
            sent_count += 1
        return sent_count

    async def run_control_bot_loop(self) -> None:
        await self._ensure_main_account_authorized()
        if self._outbox_task is None or self._outbox_task.done():
            self._outbox_task = asyncio.create_task(
                self.outbox.run_worker_loop(self.shutdown_event, self._execute_scheduled_send)
            )
        if self._scan_trigger_task is None or self._scan_trigger_task.done():
            self._scan_trigger_task = asyncio.create_task(self._unread_scan_trigger_loop())
        if self._admin_watcher_task is None or self._admin_watcher_task.done():
            self._admin_watcher_task = asyncio.create_task(self._admin_pending_watcher_loop())
        await self.control_bot.run_polling_loop(self.shutdown_event)

    def shutdown(self) -> None:
        self.debouncer.cancel_all()
        for t in list(self._manual_nudge_tasks.values()):
            if t and not t.done():
                t.cancel()
        self._manual_nudge_tasks.clear()
        if self._outbox_task and not self._outbox_task.done():
            self._outbox_task.cancel()
        if self._scan_trigger_task and not self._scan_trigger_task.done():
            self._scan_trigger_task.cancel()
        if self._admin_watcher_task and not self._admin_watcher_task.done():
            self._admin_watcher_task.cancel()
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
            cur.execute(
                """
                SELECT lc.*, l.channel_username
                FROM lead_conversations lc
                LEFT JOIN leads l ON l.id = COALESCE(lc.lead_id, lc.inherited_lead_id)
                WHERE (lc.telegram_user_id IS NOT NULL AND lc.telegram_user_id = %s)
                   OR (%s != '' AND LOWER(lc.contact_username) = LOWER(%s))
                LIMIT 1;
                """,
                (sender_id, clean_user, clean_user),
            )
            existing = cur.fetchone()
            if existing:
                return dict(existing)

            # Strict post-Message #2 scope gate + 30s grace after Auto-Reply
            # Prevents Copilot from firing on the initial "عليكم السلام" that triggered Message #2!
            cur.execute(
                """
                SELECT cl.id AS campaign_log_id, cl.lead_id, l.contact_username, l.channel_username
                FROM campaign_logs cl
                JOIN leads l ON cl.lead_id = l.id
                WHERE cl.status = 'sent'
                  AND cl.auto_reply_sent = TRUE
                  AND cl.auto_reply_sent_at IS NOT NULL
                  AND cl.auto_reply_sent_at <= NOW() - INTERVAL '30 seconds'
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

            # Double-guard: skip if Auto-Reply Engine is currently mid-flight on this log
            if self.redis_conn is not None:
                try:
                    if self.redis_conn.get(f"autoreply_in_flight:{matched['campaign_log_id']}"):
                        return None
                except Exception:
                    pass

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
        created_at: Any = None,
        update_activity_ts: bool = True,
    ) -> None:
        conn = self._conn()
        if conn is None:
            return
        with conn.cursor() as cur:
            if telegram_msg_id is not None:
                if created_at is not None:
                    cur.execute(
                        """
                        INSERT INTO conversation_messages
                            (conversation_id, telegram_msg_id, sender_role, message_type, content_text, transcription_source, is_pinned, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (conversation_id, telegram_msg_id) WHERE telegram_msg_id IS NOT NULL DO NOTHING;
                        """,
                        (conversation_id, telegram_msg_id, sender_role, message_type, content_text, transcription_source, is_pinned, created_at),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO conversation_messages
                            (conversation_id, telegram_msg_id, sender_role, message_type, content_text, transcription_source, is_pinned)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (conversation_id, telegram_msg_id) WHERE telegram_msg_id IS NOT NULL DO NOTHING;
                        """,
                        (conversation_id, telegram_msg_id, sender_role, message_type, content_text, transcription_source, is_pinned),
                    )
            else:
                if created_at is not None:
                    cur.execute(
                        """
                        INSERT INTO conversation_messages
                            (conversation_id, telegram_msg_id, sender_role, message_type, content_text, transcription_source, is_pinned, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
                        """,
                        (conversation_id, telegram_msg_id, sender_role, message_type, content_text, transcription_source, is_pinned, created_at),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO conversation_messages
                            (conversation_id, telegram_msg_id, sender_role, message_type, content_text, transcription_source, is_pinned)
                        VALUES (%s, %s, %s, %s, %s, %s, %s);
                        """,
                        (conversation_id, telegram_msg_id, sender_role, message_type, content_text, transcription_source, is_pinned),
                    )
            if update_activity_ts:
                if sender_role == "lead":
                    if telegram_msg_id is not None:
                        cur.execute(
                            """
                            UPDATE lead_conversations
                            SET last_lead_msg_at = NOW(),
                                last_inbound_at = COALESCE(%s, NOW()),
                                last_inbound_message_id = GREATEST(COALESCE(last_inbound_message_id, 0), %s),
                                last_message_sender = CASE
                                    WHEN GREATEST(COALESCE(last_inbound_message_id, 0), %s) >= COALESCE(last_outbound_message_id, 0)
                                    THEN 'inbound' ELSE 'outbound'
                                END,
                                updated_at = NOW()
                            WHERE id = %s;
                            """,
                            (created_at, int(telegram_msg_id), int(telegram_msg_id), conversation_id),
                        )
                    else:
                        cur.execute(
                            "UPDATE lead_conversations SET last_lead_msg_at = NOW(), updated_at = NOW() WHERE id = %s;",
                            (conversation_id,),
                        )
                elif sender_role == "tamer_human":
                    if telegram_msg_id is not None:
                        cur.execute(
                            """
                            UPDATE lead_conversations
                            SET last_human_msg_at = NOW(),
                                last_outbound_at = COALESCE(%s, NOW()),
                                last_outbound_message_id = GREATEST(COALESCE(last_outbound_message_id, 0), %s),
                                last_message_sender = CASE
                                    WHEN GREATEST(COALESCE(last_outbound_message_id, 0), %s) > COALESCE(last_inbound_message_id, 0)
                                    THEN 'outbound' ELSE 'inbound'
                                END,
                                updated_at = NOW()
                            WHERE id = %s;
                            """,
                            (created_at, int(telegram_msg_id), int(telegram_msg_id), conversation_id),
                        )
                    else:
                        cur.execute(
                            "UPDATE lead_conversations SET last_human_msg_at = NOW(), updated_at = NOW() WHERE id = %s;",
                            (conversation_id,),
                        )
                elif sender_role == "ai_copilot":
                    if telegram_msg_id is not None:
                        cur.execute(
                            """
                            UPDATE lead_conversations
                            SET last_ai_msg_at = NOW(),
                                last_outbound_at = COALESCE(%s, NOW()),
                                last_outbound_message_id = GREATEST(COALESCE(last_outbound_message_id, 0), %s),
                                last_message_sender = CASE
                                    WHEN GREATEST(COALESCE(last_outbound_message_id, 0), %s) > COALESCE(last_inbound_message_id, 0)
                                    THEN 'outbound' ELSE 'inbound'
                                END,
                                ai_turn_count = ai_turn_count + 1,
                                updated_at = NOW()
                            WHERE id = %s;
                            """,
                            (created_at, int(telegram_msg_id), int(telegram_msg_id), conversation_id),
                        )
                    else:
                        cur.execute(
                            "UPDATE lead_conversations SET last_ai_msg_at = NOW(), ai_turn_count = ai_turn_count + 1, updated_at = NOW() WHERE id = %s;",
                            (conversation_id,),
                        )
            conn.commit()

    def get_conversation_history(self, conversation_id: int, max_messages: int = 200) -> List[Dict[str, Any]]:
        """Fetch chronological full history ordered strictly by telegram_msg_id ASC (ignoring phantom DRY_RUN rows)."""
        conn = self._conn()
        if conn is None:
            return []
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT sender_role, message_type, content_text, created_at, telegram_msg_id
                FROM conversation_messages
                WHERE conversation_id = %s
                  AND NOT (sender_role = 'ai_copilot' AND telegram_msg_id IS NULL)
                ORDER BY COALESCE(telegram_msg_id, 0) DESC, created_at DESC, id DESC
                LIMIT %s;
                """,
                (conversation_id, int(max_messages)),
            )
            rows = [dict(r) for r in cur.fetchall()]
        rows.reverse()
        return rows

    def get_last_5_messages(self, conversation_id: int) -> List[Dict[str, Any]]:
        """Fetch last 25 raw messages and merge them into last 5 conversational turns."""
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
                LIMIT 25;
                """,
                (conversation_id,),
            )
            rows = [dict(r) for r in cur.fetchall()]
        rows.reverse()
        return merge_messages_into_turns(rows, max_turns=5)

    get_last_5_turns = get_last_5_messages

    def get_conversation_by_id(self, conversation_id: int) -> Optional[Dict[str, Any]]:
        conn = self._conn()
        if conn is None:
            return None
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT lc.*, l.channel_username
                FROM lead_conversations lc
                LEFT JOIN leads l ON l.id = COALESCE(lc.lead_id, lc.inherited_lead_id)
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

    # ── Lazy Full-History Backfill (Up to 60 msgs, Run Once per Chat) ────────
    async def ensure_chat_history_synced(
        self,
        conv: Dict[str, Any],
        peer=None,
        max_messages: int = 60,
    ) -> Dict[str, Any]:
        """
        Backfill up to the last 60 messages from Telegram once per conversation,
        preserving direction, timestamps, and concise placeholders for non-text media.
        Tracked via `history_synced_at` on `lead_conversations`.
        """
        if not self.user_client:
            return conv

        conv_id = int(conv["id"])
        # Incremental sync when already backfilled: fetch ONLY messages newer than max_saved telegram_msg_id
        if conv.get("history_synced_at"):
            conn_inc = self._conn()
            max_saved_id = 0
            if conn_inc is not None:
                try:
                    with conn_inc.cursor() as cur_inc:
                        cur_inc.execute(
                            "SELECT COALESCE(MAX(telegram_msg_id), 0) FROM conversation_messages WHERE conversation_id = %s;",
                            (conv_id,),
                        )
                        row_inc = cur_inc.fetchone()
                        max_saved_id = int((row_inc[0] if not isinstance(row_inc, dict) else next(iter(row_inc.values()))) or 0)
                except Exception:
                    max_saved_id = 0
            if max_saved_id <= 0:
                return conv
            if peer is None:
                try:
                    if conv.get("telegram_user_id"):
                        peer = await self.user_client.get_input_entity(int(conv["telegram_user_id"]))
                    elif conv.get("contact_username"):
                        if not is_method_floodwait_active(self.redis_conn, "resolve_username")[0]:
                            peer = await self.user_client.get_input_entity(str(conv["contact_username"]).strip().lstrip("@"))
                except Exception:
                    return conv
            if peer is None:
                return conv
            try:
                newer = await self.user_client.get_messages(peer, limit=25, min_id=max_saved_id)
            except Exception as exc:
                if exc.__class__.__name__ == "FloodWaitError":
                    from app.sales_copilot.dispatch_queue import record_account_floodwait
                    record_account_floodwait(self.redis_conn, seconds=int(getattr(exc, "seconds", 0)))
                return conv
            for m in reversed(list(newer or [])):
                is_out = bool(getattr(m, "out", False))
                role = "tamer_human" if is_out else "lead"
                actor = "Tamer" if is_out else "Client"
                raw_txt = (getattr(m, "message", "") or "").strip()
                msg_type = "text"
                if getattr(m, "photo", None):
                    msg_type = "photo"
                    content = f"[{actor} sent an image/screenshot]" + (f" {raw_txt}" if raw_txt else "")
                elif getattr(m, "voice", None):
                    msg_type = "voice"
                    content = f"[{actor} sent a voice note: {raw_txt}]" if raw_txt else f"[{actor} sent a voice note]"
                elif getattr(m, "sticker", None):
                    msg_type = "sticker"
                    content = f"[{actor} sent a sticker]"
                elif getattr(m, "media", None) and not raw_txt:
                    msg_type = "media"
                    content = f"[{actor} sent a media file]"
                else:
                    content = raw_txt
                if not content:
                    continue
                self.record_message(
                    conversation_id=conv_id,
                    sender_role=role,
                    content_text=content,
                    message_type=msg_type,
                    telegram_msg_id=getattr(m, "id", None),
                    created_at=_to_naive_utc(getattr(m, "date", None)),
                    update_activity_ts=True,
                )
            return conv
        if peer is None:
            tg_id = conv.get("telegram_user_id")
            uname = (conv.get("contact_username") or "").strip().lstrip("@")
            try:
                if tg_id:
                    peer = await self.user_client.get_input_entity(int(tg_id))
                elif uname:
                    if not is_method_floodwait_active(self.redis_conn, "resolve_username")[0]:
                        peer = await self.user_client.get_input_entity(uname)
            except Exception as exc:
                logger.debug(f"ensure_chat_history_synced: peer lookup skipped for conv {conv_id}: {exc}")
                return conv
        if peer is None:
            return conv

        pinned_id = conv.get("pinned_message_id")
        pinned_text = conv.get("pinned_message_text")
        if not pinned_text:
            try:
                from telethon.tl.types import InputMessagesFilterPinned

                pinned_msgs = await self.user_client.get_messages(peer, limit=1, filter=InputMessagesFilterPinned)
                if pinned_msgs:
                    pm = pinned_msgs[0]
                    pinned_id = getattr(pm, "id", None)
                    pinned_text = (getattr(pm, "message", "") or "").strip()[:400] or None
            except Exception as exc:
                logger.debug(f"ensure_chat_history_synced: Pinned fetch skipped for conv {conv_id}: {exc}")

        try:
            hist = await self.user_client.get_messages(peer, limit=int(max_messages))
        except Exception as exc:
            if exc.__class__.__name__ == "FloodWaitError":
                from app.sales_copilot.dispatch_queue import record_account_floodwait
                record_account_floodwait(self.redis_conn, seconds=int(getattr(exc, "seconds", 0)))
                logger.warning(f"ensure_chat_history_synced: FloodWait for conv {conv_id}; will retry later.")
            else:
                logger.debug(f"ensure_chat_history_synced: History fetch skipped for conv {conv_id}: {exc}")
            return conv

        for m in reversed(list(hist or [])):
            is_out = bool(getattr(m, "out", False))
            role = "tamer_human" if is_out else "lead"
            actor = "Tamer" if is_out else "Client"
            raw_txt = (getattr(m, "message", "") or "").strip()
            msg_type = "text"
            if getattr(m, "photo", None):
                msg_type = "photo"
                content = f"[{actor} sent an image/screenshot]" + (f" {raw_txt}" if raw_txt else "")
            elif getattr(m, "voice", None):
                msg_type = "voice"
                content = f"[{actor} sent a voice note: {raw_txt}]" if raw_txt else f"[{actor} sent a voice note]"
            elif getattr(m, "sticker", None):
                msg_type = "sticker"
                content = f"[{actor} sent a sticker]"
            elif getattr(m, "media", None) and not raw_txt:
                msg_type = "media"
                content = f"[{actor} sent a media file]"
            else:
                content = raw_txt

            if not content:
                continue
            msg_dt = getattr(m, "date", None)
            if msg_dt is not None and getattr(msg_dt, "tzinfo", None) is not None:
                msg_dt = msg_dt.replace(tzinfo=None)
            self.record_message(
                conversation_id=conv_id,
                sender_role=role,
                content_text=content,
                message_type=msg_type,
                telegram_msg_id=getattr(m, "id", None),
                is_pinned=(pinned_id is not None and getattr(m, "id", None) == pinned_id),
                created_at=msg_dt,
                update_activity_ts=False,
            )

        import datetime as _dt
        synced_ts = _dt.datetime.utcnow()
        conn = self._conn()
        if conn is not None:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE lead_conversations
                        SET history_bootstrapped = TRUE,
                            history_synced_at = NOW(),
                            pinned_message_id = COALESCE(%s, pinned_message_id),
                            pinned_message_text = COALESCE(%s, pinned_message_text),
                            updated_at = NOW()
                        WHERE id = %s;
                        """,
                        (pinned_id, pinned_text, conv_id),
                    )
                    conn.commit()
            except Exception:
                self.update_conversation(
                    conv_id,
                    history_bootstrapped=True,
                    history_synced_at=synced_ts,
                    pinned_message_id=pinned_id,
                    pinned_message_text=pinned_text,
                )
        conv["history_bootstrapped"] = True
        conv["history_synced_at"] = synced_ts
        conv["pinned_message_id"] = pinned_id
        conv["pinned_message_text"] = pinned_text
        if len(list(hist or [])) >= int(max_messages):
            existing_df = conv.get("deal_facts") if isinstance(conv.get("deal_facts"), dict) else {}
            existing_df = dict(existing_df)
            existing_df["is_partial_history"] = True
            conv["deal_facts"] = existing_df
            try:
                self.update_conversation(conv_id, deal_facts=json.dumps(existing_df, ensure_ascii=False))
            except Exception:
                pass
        return conv

    # Back-compat alias
    async def bootstrap_history_if_needed(self, conv: Dict[str, Any], peer) -> Dict[str, Any]:
        return await self.ensure_chat_history_synced(conv, peer=peer, max_messages=60)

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
                created_at=_to_naive_utc(getattr(event, "date", None)),
            )

            if conv.get("stage") in TERMINAL_STAGES or conv.get("mode") == "paused_human":
                return

            if int(conv.get("ai_turn_count") or 0) >= MAX_AI_TURNS_PER_CHAT:
                self.update_conversation(conv_id, mode="paused_human", stage="HUMAN_HANDOFF")
                await self.control_bot.broadcast_message(
                    f"✋ تم إيقاف المساعد مؤقتاً للعميل <b>@{esc(conv.get('contact_username') or sender_id)}</b> "
                    f"(تجاوز الحد الأقصى {MAX_AI_TURNS_PER_CHAT} رد)."
                )
                return

            # Phase 2 Stale-Reply Protection: cancel any queued scheduled reply when a newer inbound arrives
            if conv.get("stage") not in TERMINAL_STAGES:
                cancelled_stale = self.outbox.cancel_for_conversation(conv_id, reason="stale_new_inbound_message")
                if cancelled_stale:
                    logger.info(f"SalesCopilotEngine: Cancelled {cancelled_stale} stale queued send(s) for conv {conv_id} due to new inbound msg.")

            if msg_type == "voice" and transcription_source == "manual_review_needed":
                label = f"@{esc(conv.get('contact_username') or sender_id)}"
                await self.control_bot.broadcast_message(
                    f"🎙️ <b>رسالة صوتية من {label} تتطلب مراجعة يدوية</b>\n"
                    "<i>(لم يُرفع الصوت إلى Gemini التزاماً بسياسة الخصوصية — استمع لها في تيليجرام ورد يدوياً.)</i>"
                )

            stale_ids = self.learner.supersede_pending_cards(conv_id)
            for mid in stale_ids:
                await self.control_bot.edit_message_text(mid, "🔄 <i>تم استبدال هذه البطاقة برسالة أحدث من العميل.</i>")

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
                return

            chat_id = getattr(event, "chat_id", None)
            if not chat_id:
                return
            txt = (getattr(event, "raw_text", "") or "").strip()

            # Track genuine manual outgoing private chats in Redis (even if not yet in lead_conversations!)
            try:
                uid = int(chat_id)
                if uid > 0 and uid != 777000 and (not self._me_id or uid != int(self._me_id)):
                    chat_ent = None
                    if hasattr(event, "get_chat"):
                        try:
                            chat_ent = await event.get_chat()
                        except Exception:
                            chat_ent = None
                    is_bad_target = bool(
                        chat_ent is not None
                        and (
                            getattr(chat_ent, "bot", False)
                            or getattr(chat_ent, "is_self", False)
                            or getattr(chat_ent, "broadcast", False)
                            or getattr(chat_ent, "megagroup", False)
                        )
                    )
                    if not is_bad_target:
                        _, known_auto_texts = self._load_auto_message_signatures()
                        if not is_automated_outreach_or_bot_message(
                            txt,
                            telegram_msg_id=msg_id,
                            known_auto_texts=known_auto_texts,
                            dispatch_queue=self.dispatch_queue,
                        ):
                            uname = str(getattr(chat_ent, "username", "") or "").strip().lstrip("@") if chat_ent else ""
                            fn = str(getattr(chat_ent, "first_name", "") or "").strip() if chat_ent else ""
                            ln = str(getattr(chat_ent, "last_name", "") or "").strip() if chat_ent else ""
                            disp = " ".join(p for p in (fn, ln) if p).strip()
                            self.record_recent_manual_chat(
                                uid,
                                username=uname,
                                display_name=disp,
                                ts=_msg_unix_ts(getattr(event, "date", None)),
                            )
            except Exception as rec_err:
                logger.debug(f"Manual chat tracker note: {rec_err}")

            conv = self.lookup_or_create_conversation(chat_id, "")
            if conv is None:
                return

            conv_id = conv["id"]
            if txt:
                self.record_message(
                    conversation_id=conv_id,
                    sender_role="tamer_human",
                    content_text=txt,
                    telegram_msg_id=msg_id,
                    created_at=_to_naive_utc(getattr(event, "date", None)),
                )

            if conv.get("mode") != "paused_human":
                self.update_conversation(conv_id, mode="paused_human")
                self.debouncer.cancel(conv_id)
                cancelled_q = self.outbox.cancel_for_conversation(conv_id, reason="tamer_replied_manually")
                stale_ids = self.learner.supersede_pending_cards(conv_id)
                for mid in stale_ids:
                    await self.control_bot.edit_message_text(mid, "✋ <i>تم إيقاف البطاقة — تامر رد يدوياً.</i>")
                label = f"@{esc(conv.get('contact_username'))}" if conv.get("contact_username") else str(chat_id)
                q_note = f"\n<i>(تم إلغاء {cancelled_q} رسالة مجدولة لهذا العميل)</i>" if cancelled_q else ""
                await self.control_bot.broadcast_message(
                    f"✋ تم اكتشاف رد يدوي منك للعميل <b>{label}</b> — تم إيقاف المساعد مؤقتاً.{q_note}",
                    reply_markup={
                        "inline_keyboard": [
                            [{"text": "▶️ إعادة تفعيل المساعد", "callback_data": f"sc:resume:{conv_id}"}],
                            [{"text": "🎓 ادرسه الآن وتعلّم منه", "callback_data": f"sc:study_conv:{conv_id}"}],
                        ]
                    },
                    disable_notification=True,
                )
            # Schedule non-intrusive 3-min quiet-period study nudge (NEVER silent-save!)
            if txt:
                self._schedule_manual_study_nudge(conv_id, conv.get("contact_username") or str(chat_id))
        except Exception as exc:
            logger.error(f"SalesCopilotEngine outgoing takeover error: {exc}", exc_info=True)

    async def _relay_photo_to_owner(self, conv: Dict[str, Any], event, caption: str) -> None:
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
                await self.control_bot.broadcast_photo_bytes(data, caption=cap)
        except Exception as exc:
            logger.warning(f"SalesCopilotEngine photo relay failed: {exc}")
        finally:
            buf.close()

    async def resolve_and_validate_referral(
        self,
        referred_handle: str,
        conv: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Safety Entity Resolution (Telethon Read-Only, FloodWait-guarded) + Postgres/Redis Dedup.
        Confirms the referred target is a real NEW human User (NOT a Channel/Chat/Bot/DNC/Active).
        """
        handle = str(referred_handle or "").strip().lstrip("@")
        low = handle.lower()
        inherited_lead_id = conv.get("lead_id") or conv.get("inherited_lead_id")
        channel_username = conv.get("channel_username")

        result: Dict[str, Any] = {
            "referred_handle": handle,
            "referred_user_id": None,
            "target_status": "unresolved",
            "can_message_owner": False,
            "status_badge_ar": "⚠️ تعذر التحقق من الحساب",
            "inherited_lead_id": str(inherited_lead_id) if inherited_lead_id else None,
            "channel_username": channel_username,
            "support_conv_id": int(conv["id"]) if conv.get("id") is not None else None,
        }
        if not handle:
            return result

        # 1. Redis DNC check
        if self.redis_conn is not None:
            try:
                if self.redis_conn.sismember("outreach:dnc_contacts", low):
                    result["target_status"] = "dnc_or_rejected"
                    result["status_badge_ar"] = "⛔ محظور (DNC/مرفوض مسبقاً)"
                    return result
            except Exception:
                pass

        # 2. Postgres DNC / blacklist / active chat dedup
        conn = self._conn()
        if conn is not None:
            try:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute(
                        """
                        SELECT id, stage, telegram_user_id
                        FROM lead_conversations
                        WHERE LOWER(REPLACE(COALESCE(contact_username, ''), '@', '')) = %s
                        LIMIT 1;
                        """,
                        (low,),
                    )
                    ex_conv = cur.fetchone()
                    if ex_conv:
                        ex_stage = str(ex_conv.get("stage") or "").upper()
                        result["referred_user_id"] = ex_conv.get("telegram_user_id")
                        if ex_stage in ("DECLINED", "DO_NOT_CONTACT"):
                            result["target_status"] = "dnc_or_rejected"
                            result["status_badge_ar"] = "⛔ محظور (DNC/مرفوض مسبقاً)"
                            return result
                        if ex_conv.get("id") != conv.get("id"):
                            result["target_status"] = "already_active_chat"
                            result["existing_conv_id"] = int(ex_conv["id"])
                            result["status_badge_ar"] = "ℹ️ محادثة نشطة مسبقاً"
                            return result
            except Exception as exc:
                logger.debug(f"resolve_and_validate_referral lead_conversations check note: {exc}")
                try:
                    conn.rollback()
                except Exception:
                    pass

            try:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute(
                        """
                        SELECT 1 FROM blacklist
                        WHERE LOWER(REPLACE(REPLACE(COALESCE(entity_username_or_link, ''), 'https://t.me/', ''), '@', '')) = %s
                        LIMIT 1;
                        """,
                        (low,),
                    )
                    if cur.fetchone():
                        result["target_status"] = "dnc_or_rejected"
                        result["status_badge_ar"] = "⛔ في القائمة السوداء (Blacklist)"
                        return result
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass

        # 3. Telethon Read-Only Entity Resolution (FloodWait-guarded)
        if self.user_client is None:
            return result

        fw_active, fw_rem = is_floodwait_active(self.redis_conn)
        if fw_active:
            result["target_status"] = "floodwait"
            result["status_badge_ar"] = f"⏳ FloodWait ({fw_rem}ث — تم تجنب ResolveUsername)"
            return result

        try:
            entity = await self.user_client.get_entity(handle)
        except Exception as exc:
            cls_name = exc.__class__.__name__
            if cls_name == "FloodWaitError" or hasattr(exc, "seconds"):
                secs = int(getattr(exc, "seconds", 300) or 300)
                try:
                    from app.sales_copilot.dispatch_queue import record_account_floodwait
                    record_account_floodwait(self.redis_conn, secs)
                except Exception:
                    pass
                result["target_status"] = "floodwait"
                result["status_badge_ar"] = f"⏳ FloodWait ({secs}ث)"
                return result
            result["target_status"] = "unresolved"
            result["status_badge_ar"] = "⚠️ تعذر العثور على الحساب"
            return result

        is_bot = bool(getattr(entity, "bot", False))
        is_broadcast = bool(getattr(entity, "broadcast", False))
        is_megagroup = bool(getattr(entity, "megagroup", False))
        entity_type = entity.__class__.__name__.lower()

        if is_bot:
            result["target_status"] = "not_a_user_bot"
            result["status_badge_ar"] = "⚠️ بوت وليس حساب شخصي"
            return result

        if is_broadcast or is_megagroup or "channel" in entity_type or "chat" in entity_type:
            result["target_status"] = "not_a_user_channel"
            result["status_badge_ar"] = "⚠️ قناة/مجموعة وليس حساب شخصي"
            return result

        tg_id = int(getattr(entity, "id", 0) or 0)
        if tg_id:
            result["referred_user_id"] = tg_id
            if self.redis_conn is not None:
                try:
                    if self.redis_conn.sismember("outreach:dnc_contacts", str(tg_id)):
                        result["target_status"] = "dnc_or_rejected"
                        result["status_badge_ar"] = "⛔ محظور (DNC/مرفوض مسبقاً)"
                        return result
                except Exception:
                    pass
            if conn is not None:
                try:
                    with conn.cursor(cursor_factory=RealDictCursor) as cur:
                        cur.execute(
                            "SELECT id, stage FROM lead_conversations WHERE telegram_user_id = %s LIMIT 1;",
                            (tg_id,),
                        )
                        ex_by_id = cur.fetchone()
                        if ex_by_id:
                            ex_stage = str(ex_by_id.get("stage") or "").upper()
                            if ex_stage in ("DECLINED", "DO_NOT_CONTACT"):
                                result["target_status"] = "dnc_or_rejected"
                                result["status_badge_ar"] = "⛔ محظور (DNC/مرفوض مسبقاً)"
                                return result
                            if ex_by_id.get("id") != conv.get("id"):
                                result["target_status"] = "already_active_chat"
                                result["existing_conv_id"] = int(ex_by_id["id"])
                                result["status_badge_ar"] = "ℹ️ محادثة نشطة مسبقاً"
                                return result
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass

        result["target_status"] = "valid_new_user"
        result["can_message_owner"] = True
        result["status_badge_ar"] = "✅ حساب شخصي جديد"
        return result

    def create_or_link_referred_owner_conversation(self, referral_info: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Create or update lead_conversations row for referred decision-maker, inheriting audited lead_id."""
        conn = self._conn()
        if conn is None:
            return None
        handle = str(referral_info.get("referred_handle") or "").strip().lstrip("@")
        tg_id = referral_info.get("referred_user_id")
        inherited_lead_id = referral_info.get("inherited_lead_id")
        support_conv_id = referral_info.get("support_conv_id")

        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT lc.*, l.channel_username
                FROM lead_conversations lc
                LEFT JOIN leads l ON l.id = COALESCE(lc.lead_id, lc.inherited_lead_id)
                WHERE (%s IS NOT NULL AND lc.telegram_user_id = %s)
                   OR (%s != '' AND LOWER(REPLACE(COALESCE(lc.contact_username, ''), '@', '')) = LOWER(%s))
                LIMIT 1;
                """,
                (tg_id, tg_id, handle, handle),
            )
            existing = cur.fetchone()
            if existing:
                cur.execute(
                    """
                    UPDATE lead_conversations
                    SET inherited_lead_id = COALESCE(inherited_lead_id, %s),
                        referred_from_conv_id = COALESCE(referred_from_conv_id, %s),
                        telegram_user_id = COALESCE(telegram_user_id, %s),
                        updated_at = NOW()
                    WHERE id = %s
                    RETURNING *;
                    """,
                    (inherited_lead_id, support_conv_id, tg_id, int(existing["id"])),
                )
                row = dict(cur.fetchone())
                row["channel_username"] = existing.get("channel_username") or referral_info.get("channel_username")
                conn.commit()
                return row

            cur.execute(
                """
                INSERT INTO lead_conversations (
                    telegram_user_id, contact_username, inherited_lead_id, referred_from_conv_id, stage, mode
                )
                VALUES (%s, %s, %s, %s, 'INQUIRY', 'copilot')
                RETURNING *;
                """,
                (tg_id, handle, inherited_lead_id, support_conv_id),
            )
            row = dict(cur.fetchone())
            row["channel_username"] = referral_info.get("channel_username")
            conn.commit()
            return row

    async def _run_referral_handoff_flow(
        self,
        conv: Dict[str, Any],
        ref_match: Dict[str, Any],
        combined_text: str,
        recent_msgs: List[Dict[str, Any]],
        saved_instructions: Optional[List[str]] = None,
        recent_corrections: Optional[List[Dict[str, Any]]] = None,
        lead_intel_badge: Optional[str] = None,
        channel_username_override: Optional[str] = None,
        progress_label: Optional[str] = None,
        unread_idx: Optional[int] = None,
        unread_next_idx: Optional[int] = None,
    ) -> None:
        conv_id = int(conv["id"])
        ch_username = channel_username_override or conv.get("channel_username")
        ref_info = await self.resolve_and_validate_referral(ref_match["referred_handle"], conv)
        ch_audit = await self.channel_auditor.audit_from_message(
            self.user_client,
            combined_text,
            redis_conn=self.redis_conn,
            db_conn=self._conn(),
            fallback_channel=ch_username,
        )
        decision = self.router.route(combined_text)
        brain_out = await self.brain.generate(
            decision=decision,
            current_stage=conv.get("stage", "INQUIRY"),
            latest_lead_message=combined_text,
            recent_messages=recent_msgs,
            pinned_message_text=conv.get("pinned_message_text"),
            summary_notes=conv.get("summary_notes"),
            recent_corrections=recent_corrections,
            lead_meta={"contact_username": conv.get("contact_username"), "channel_username": ch_username},
            force_ai=True,
            saved_instructions=saved_instructions,
            channel_audit_card=(ch_audit.get("audit_card") if ch_audit else None),
            deal_facts=conv.get("deal_facts"),
            turn_mode="owner_referral_handoff",
            channel_known_from_leads=bool(ch_audit),
            referred_handle=ref_info["referred_handle"],
        )
        opt_dicts = brain_out.to_option_dicts()
        validation = self.hydrator.enforce_option_guards(
            opt_dicts,
            deal_facts=brain_out.deal_facts_update,
            channel_tier=(ch_audit.get("channel_tier") if ch_audit else None),
        )
        sup_reply = brain_out.referral_support_reply or (opt_dicts[0]["text"] if len(opt_dicts) > 0 else "")
        own_opener = brain_out.referral_owner_opener or (opt_dicts[1]["text"] if len(opt_dicts) > 1 else "")
        referral_payload = dict(ref_info)
        referral_payload["support_reply"] = sup_reply
        referral_payload["referred_owner_opener"] = own_opener

        feedback_id = self.learner.create_pending_card(
            conversation_id=conv_id,
            trigger_message_text=combined_text,
            detected_intent="OWNER_REFERRAL",
            stage="REFERRED_TO_OWNER",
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
            referral_payload=referral_payload,
        )
        if unread_idx is not None:
            self._unread_fb_idx[feedback_id] = unread_idx

        lead_label = f"@{conv.get('contact_username')}" if conv.get("contact_username") else str(conv.get("telegram_user_id"))
        dry_run = is_copilot_dry_run(self.redis_conn)
        card_text = render_referral_handoff_card(
            lead_label=lead_label,
            referred_handle=ref_info["referred_handle"],
            status_badge_ar=ref_info["status_badge_ar"],
            can_message_owner=bool(ref_info["can_message_owner"]),
            incoming_text=combined_text,
            support_reply=sup_reply,
            referred_owner_opener=own_opener,
            coach_tip=brain_out.coach_tip,
            guardrail_warning=validation.warning_badge,
            channel_username=ch_username,
            channel_audit_badge=format_audit_badge_ar(ch_audit),
            lead_intel_badge=lead_intel_badge,
            progress_label=progress_label,
            model_used=brain_out.model_used,
            dry_run=dry_run,
        )
        kb = build_referral_handoff_keyboard(
            feedback_id,
            can_message_owner=bool(ref_info["can_message_owner"]),
            dry_run=dry_run,
            unread_next_idx=unread_next_idx,
        )
        sent_map = await self.control_bot.broadcast_message(card_text, reply_markup=kb)
        if sent_map:
            self._save_card_msgs(feedback_id, sent_map)
            first_msg_id = next(iter(sent_map.values()))
            self.learner.set_control_bot_msg_id(feedback_id, first_msg_id)

    def mark_do_not_contact(self, conv: Dict[str, Any], reason: str = "explicit_rejection") -> None:
        """Deterministically block all future outreach/follow-ups for a firmly rejecting lead."""
        conv_id = int(conv["id"])
        self.update_conversation(conv_id, stage="DO_NOT_CONTACT", mode="paused_human")
        self.debouncer.cancel(conv_id)
        self.outbox.cancel_for_conversation(conv_id, reason=reason)
        if self.redis_conn is not None:
            try:
                uname = str(conv.get("contact_username") or "").strip().lstrip("@").lower()
                tg_id = conv.get("telegram_user_id")
                if uname:
                    self.redis_conn.sadd("outreach:dnc_contacts", uname)
                if tg_id:
                    self.redis_conn.sadd("outreach:dnc_contacts", str(tg_id))
            except Exception:
                pass
        lead_id = conv.get("lead_id")
        conn = self._conn()
        if lead_id and conn is not None:
            try:
                with conn.cursor() as cur:
                    cur.execute("UPDATE leads SET status = 'rejected' WHERE id = %s;", (lead_id,))
                    conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass

    def _is_owner_in_client_channel(self, conv: Dict[str, Any], channel_username: Optional[str] = None) -> bool:
        """Read-only check whether Tamer is already Admin/in client's channel (0 Telegram RPC calls)."""
        if str(conv.get("stage") or "").upper() in ("ADMIN_GRANTED", "CLOSED_WON"):
            return True
        df = conv.get("deal_facts") if isinstance(conv.get("deal_facts"), dict) else {}
        if df.get("owner_in_channel") or str(df.get("admin_status") or "").lower() == "granted":
            return True
        ch = str(channel_username or conv.get("channel_username") or "").strip().lstrip("@").lower()
        if not ch:
            return False
        conn = self._conn()
        if conn is not None:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT in_my_channels FROM leads WHERE LOWER(REPLACE(COALESCE(channel_username, ''), '@', '')) = %s LIMIT 1;",
                        (ch,),
                    )
                    row = cur.fetchone()
                    if row is not None:
                        val = row.get("in_my_channels") if isinstance(row, dict) else row[0]
                        if bool(val):
                            return True
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
        return False

    async def hydrate_full_conversation_context(
        self,
        conv: Dict[str, Any],
        peer=None,
        raw_fallback: Optional[List[Dict[str, Any]]] = None,
        channel_username: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any], bool]:
        """
        Verify and load full merged conversation history + active deal_facts BEFORE drafting or auto-sending.
        Returns (conv, full_history, merged_turns, active_deal_facts, context_verified).
        """
        conv_id = int(conv["id"])
        conv = await self.ensure_chat_history_synced(conv, peer=peer, max_messages=60)
        full_history = self.get_conversation_history(conv_id, max_messages=200) or list(raw_fallback or [])
        merged_turns = merge_messages_into_turns(full_history, max_turns=40)

        existing_df = conv.get("deal_facts")
        if isinstance(existing_df, str) and existing_df.strip():
            try:
                existing_df = json.loads(existing_df)
            except Exception:
                existing_df = {}
        elif not isinstance(existing_df, dict):
            existing_df = {}

        from app.sales_copilot.gemini_sales_brain import extract_deal_facts
        active_df = extract_deal_facts(merged_turns, existing_facts=existing_df)
        owner_in_ch = self._is_owner_in_client_channel(conv, channel_username=channel_username)
        active_df["owner_in_channel"] = owner_in_ch
        if conv.get("stage") == "PAYMENT_VERIFY" and active_df.get("payment_status") == "none":
            active_df["payment_status"] = "receipt_sent_unverified"
        conv["deal_facts"] = active_df
        context_verified = bool(full_history or merged_turns)
        return conv, full_history, merged_turns, active_df, context_verified

    # ── Debounced Turn Processing ───────────────────────────────────────────
    async def _process_debounced_turn(self, conversation_id: int, batch: List[BufferedMessage]) -> None:
        conv = self.get_conversation_by_id(conversation_id)
        if not conv or conv.get("stage") in TERMINAL_STAGES or conv.get("mode") == "paused_human":
            return

        combined_text = "\n".join(b.text for b in batch if b.text).strip()
        has_photo = any(b.message_type == "photo" for b in batch)
        msg_type = "voice" if any(b.message_type == "voice" for b in batch) else ("photo" if has_photo else "text")
        if not combined_text and not has_photo:
            return

        decision = self.router.route(combined_text, has_photo=has_photo)

        # Phase 2 Zero-Token Explicit Rejection Fast-Path (0 LLM calls, immediate DNC!)
        if decision.route_mode == "zero_token_reject":
            self.mark_do_not_contact(conv, reason="explicit_rejection_fast_path")
            lead_label = f"@{esc(conv.get('contact_username'))}" if conv.get("contact_username") else str(conv.get("telegram_user_id"))
            await self.control_bot.broadcast_message(
                f"⛔ <b>رفض صريح من {lead_label} (0 توكنز)</b>\n"
                f"<blockquote>{esc(combined_text, 240)}</blockquote>\n"
                "تم تحويل المحادثة إلى <code>DO_NOT_CONTACT</code> وإلغاء أي رسائل مجدولة ومتابعات مستقبلية."
            )
            return

        conv, recent_msgs, merged_turns, active_df, context_verified = await self.hydrate_full_conversation_context(
            conv,
            channel_username=conv.get("channel_username"),
        )
        recent_corrections = self.learner.get_recent_corrections(decision.intent, limit=3)
        saved_instructions = self.learner.get_active_instructions(limit=8)

        # Pre-Scrub Owner-Referral Handoff Detector (runs BEFORE PIIScrubber!)
        ref_match = detect_owner_referral(
            combined_text,
            channel_username=conv.get("channel_username"),
            current_stage=conv.get("stage", ""),
            recent_messages=recent_msgs,
        )
        if ref_match:
            await self._run_referral_handoff_flow(
                conv=conv,
                ref_match=ref_match,
                combined_text=combined_text,
                recent_msgs=recent_msgs,
                saved_instructions=saved_instructions,
                recent_corrections=recent_corrections,
            )
            return

        # V2 Zero-Token Channel Auto-Auditor (hooked BEFORE PIIScrubber!)
        ch_audit = await self.channel_auditor.audit_from_message(
            self.user_client,
            combined_text,
            redis_conn=self.redis_conn,
            db_conn=self._conn(),
            fallback_channel=conv.get("channel_username"),
        )

        ch_tier = ch_audit.get("channel_tier") if ch_audit else None
        allow_trial = compute_allow_trial_offer(
            latest_message=combined_text,
            recent_messages=recent_msgs,
            deal_facts=active_df,
            decision_intent=decision.intent,
            channel_tier=ch_tier,
        )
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
            saved_instructions=saved_instructions,
            channel_audit_card=(ch_audit.get("audit_card") if ch_audit else None),
            deal_facts=active_df,
            channel_known_from_leads=bool(ch_audit),
            allow_trial_offer=allow_trial,
            channel_tier=ch_tier,
        )

        opt_dicts = brain_out.to_option_dicts()
        merged_out_df = dict(active_df)
        if isinstance(brain_out.deal_facts_update, dict):
            merged_out_df.update(brain_out.deal_facts_update)
        merged_out_df["owner_in_channel"] = bool(active_df.get("owner_in_channel", False))
        handoff = compute_post_agreement_handoff(
            merged_out_df,
            channel_known=bool(ch_audit or merged_out_df.get("channel_shared")),
            owner_in_channel=bool(merged_out_df.get("owner_in_channel", False)),
        )
        merged_out_df["handoff_status"] = handoff["handoff_action"].lower()
        validation = self.hydrator.enforce_option_guards(
            opt_dicts,
            deal_facts=merged_out_df,
            channel_tier=ch_tier,
            allow_trial_offer=allow_trial,
        )

        if merged_out_df:
            self.update_conversation(conversation_id, deal_facts=json.dumps(merged_out_df, ensure_ascii=False))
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

        # Safe 7-day Autopilot auto-send gate (routine intents only, full context verified, prepaid gate, 0 warnings)
        ap_status = get_autopilot_status(self.redis_conn)
        primary_opt = opt_dicts[0] if opt_dicts else None
        primary_leak = (
            detect_coaching_leak(str(primary_opt.get("text") or ""))
            if primary_opt
            else None
        )
        auto_ok, auto_reason = evaluate_autopilot_eligibility(
            redis_conn=self.redis_conn,
            router_intent=decision.intent,
            detected_intent=brain_out.detected_intent,
            suggested_stage=brain_out.suggested_stage,
            option=primary_opt,
            is_safe_for_autopilot=validation.is_safe_for_autopilot,
            warnings=validation.warnings,
            ai_turn_count=int(conv.get("ai_turn_count") or 0),
            has_photo=has_photo,
            route_mode=brain_out.route_mode,
            model_used=brain_out.model_used,
            leak_reason=primary_leak,
            context_verified=context_verified,
            deal_facts=merged_out_df,
            force_manual_approval=bool(handoff.get("requires_manual_approval")),
        )

        lead_label = f"@{conv.get('contact_username')}" if conv.get("contact_username") else str(conv.get("telegram_user_id"))
        if auto_ok and primary_opt:
            reply_text = str(primary_opt.get("text") or "").strip()
            opt_action = str(primary_opt.get("action_tag") or "NONE").upper()
            claimed = self.learner.claim_card_atomic(
                feedback_id,
                decision="autopilot_queued",
                final_sent_text=reply_text,
                was_edited=False,
                did_pin=False,
            )
            if claimed:
                q_info = self.outbox.enqueue(
                    conversation_id=conversation_id,
                    feedback_id=feedback_id,
                    telegram_user_id=conv.get("telegram_user_id"),
                    contact_username=conv.get("contact_username"),
                    message_text=reply_text,
                    secondary_bubble=None,
                    should_pin=False,
                    opt_action=opt_action,
                    was_edited=False,
                    idempotency_key=f"fb:{feedback_id}:auto",
                )
                if not q_info.get("duplicate"):
                    sent_today = increment_autopilot_daily_sent(self.redis_conn)
                    eta_txt = format_eta(int(q_info.get("eta_seconds", 0) or 0))
                    rem_txt = format_remaining_ar(int(ap_status.get("remaining_sec", 0) or 0))
                    await self.control_bot.broadcast_message(
                        f"🤖 <b>أوتوبيلوت — تم جدولة رد تلقائي لـ {esc(lead_label)}</b>\n"
                        f"🏷️ <code>{esc(brain_out.detected_intent)}</code>  |  🗓️ #{q_info['queue_position']} (خلال {eta_txt})\n"
                        f"📊 اليوم: <b>{sent_today}/{ap_status['daily_cap']}</b>  |  ⏳ متبقي بالتجربة: <b>{rem_txt}</b>\n"
                        "━━━━━━━━━━━━━━━━━━\n"
                        f"<b>📩 رسالة العميل:</b>\n<blockquote>{esc(combined_text, 220)}</blockquote>\n"
                        f"<b>🤖 الرد المجدول:</b>\n<blockquote>{esc(reply_text, 340)}</blockquote>\n"
                        "<i>(تقدر تلغيه قبل ما يتبعت أو توقف الأوتوبيلوت فوراً من الأزرار تحت)</i>",
                        reply_markup={"inline_keyboard": [
                            [
                                {"text": "❌ إلغاء قبل الإرسال", "callback_data": f"sc:q:cancel:{q_info['id']}"},
                                {"text": "✋ يدوي", "callback_data": f"sc:chat_pause:{conversation_id}"},
                            ],
                            [{"text": "⏸️ إيقاف الأوتوبيلوت فوراً", "callback_data": "sc:autopilot:off"}],
                        ]},
                    )
                    return

        coach_tip_display = brain_out.coach_tip
        if ap_status.get("active") and not auto_ok:
            prefix = f"🛡️ موقوف عن الإرسال التلقائي — يحتاج موافقتك ({auto_reason})."
            coach_tip_display = f"{prefix}\n{coach_tip_display}" if coach_tip_display else prefix

        card_text = render_suggestion_card(
            lead_label=lead_label,
            stage=brain_out.suggested_stage,
            route_mode=brain_out.route_mode,
            incoming_text=combined_text,
            coach_tip=coach_tip_display,
            options=opt_dicts,
            guardrail_warning=validation.warning_badge,
            pinned_text=conv.get("pinned_message_text"),
            channel_username=conv.get("channel_username"),
            dry_run=is_copilot_dry_run(self.redis_conn),
            message_type=msg_type,
            model_used=brain_out.model_used,
            channel_audit_badge=format_audit_badge_ar(ch_audit),
        )
        default_pin = False
        dry_run = is_copilot_dry_run(self.redis_conn)
        kb = build_suggestion_keyboard(feedback_id, brain_out.suggested_stage, pin_override=default_pin, dry_run=dry_run, option_count=len(opt_dicts))
        sent_map = await self.control_bot.broadcast_message(card_text, reply_markup=kb)
        if sent_map:
            self._save_card_msgs(feedback_id, sent_map)
            first_msg_id = next(iter(sent_map.values()))
            self.learner.set_control_bot_msg_id(feedback_id, first_msg_id)

    # ── Scheduled Outbox Execution ──────────────────────────────────────────
    async def _execute_scheduled_send(self, item: Dict[str, Any]) -> None:
        item_id = int(item["id"])
        conv_id = int(item["conversation_id"])
        conv = self.get_conversation_by_id(conv_id)
        if not conv or conv.get("mode") == "paused_human" or conv.get("stage") in TERMINAL_STAGES:
            self.outbox.cancel_item(item_id, reason="paused_or_terminal_before_send")
            return

        text = str(item.get("message_text", "") or "").strip()
        secondary = item.get("secondary_bubble") or None
        should_pin = bool(item.get("should_pin", False))
        opt_action = str(item.get("opt_action", "NONE") or "NONE")
        was_edited = bool(item.get("was_edited", False))
        peer = conv.get("telegram_user_id") or conv.get("contact_username")
        label = f"@{esc(conv.get('contact_username') or conv.get('telegram_user_id'))}"

        res = await self.dispatch_queue.send_copilot_reply(
            user_client=self.user_client,
            peer=peer,
            chat_id=int(conv.get("telegram_user_id") or 0),
            text=text,
            secondary_bubble=secondary,
            should_pin=should_pin,
        )
        if res.ok:
            self.outbox.mark_sent(item_id)
            if not res.dry_run:
                role = "tamer_human" if was_edited else "ai_copilot"
                self.record_message(conv_id, role, text, telegram_msg_id=res.primary_msg_id, is_pinned=res.pinned)
                if res.pinned:
                    self.update_conversation(conv_id, pinned_message_id=res.primary_msg_id, pinned_message_text=text[:400])
                if opt_action == "MARK_DECLINED":
                    self.update_conversation(conv_id, stage="DECLINED")
                elif opt_action == "ALERT_TAMER_PAYMENT":
                    self.update_conversation(conv_id, stage="PAYMENT_VERIFY")
                else:
                    self.update_conversation(
                        conv_id,
                        last_message_sender="outbound",
                        followup_count=int(conv.get("followup_count") or 0) + (1 if str(conv.get("stage") or "").upper() == "PITCH_SENT" else 0),
                    )
            suffix = " · 🟡 DRY_RUN (لم يُرسل فعلياً)" if res.dry_run else " · 🟢 أُرسل فعلياً!"
            pin_note = " + 📌 مثبّت" if res.pinned else ""
            await self.control_bot.broadcast_message(
                f"📤 <b>اكتمل الإرسال المجدول لـ {label}</b>{pin_note}{suffix}\n<blockquote>{esc(text, 240)}</blockquote>",
                disable_notification=True,
            )
        else:
            self.outbox.mark_failed(item_id, str(res.error or "unknown"))
            await self.control_bot.broadcast_message(
                f"❌ <b>فشل الإرسال المجدول لـ {label}:</b> <code>{esc(res.error)}</code>"
            )

    # ── App Screens Renderer ────────────────────────────────────────────────
    def _build_home_payload(self) -> tuple:
        st = self.learner.get_stats() or {}
        convs = self.learner.list_conversations(limit=100)
        active = sum(1 for c in convs if c.get("stage") not in TERMINAL_STAGES)
        blocked, _ = self.dispatch_queue.is_hard_blocked()
        text = render_home_screen(
            enabled=is_copilot_enabled(self.redis_conn),
            dry_run=is_copilot_dry_run(self.redis_conn),
            model=self.brain.get_active_model(),
            owner_count=len(self.control_bot.get_owner_ids()),
            stats=st,
            active_chats=active,
            kill_switch=bool(blocked),
            queued_count=self.outbox.count_queued(),
            grace_sec=get_grace_window_sec(self.redis_conn),
            autopilot_status=get_autopilot_status(self.redis_conn),
        )
        return text, build_home_keyboard()

    def _save_unread_queue(self, items: List[Dict[str, Any]], mode: str = "non_contacts") -> None:
        key_mode = mode if mode in ("non_contacts", "campaign_only", "followup_24h") else "non_contacts"
        self._unread_queues_mem[key_mode] = list(items)
        if self.redis_conn is not None:
            try:
                self.redis_conn.set(f"{UNREAD_QUEUE_KEY}:{key_mode}", json.dumps(items, ensure_ascii=False), ex=1800)
            except Exception:
                pass

    def _load_unread_queue(self, mode: Optional[str] = None) -> List[Dict[str, Any]]:
        key_mode = mode if mode in ("non_contacts", "campaign_only", "followup_24h") else "non_contacts"
        if key_mode in self._unread_queues_mem:
            return list(self._unread_queues_mem[key_mode])
        if self.redis_conn is not None:
            try:
                raw = self.redis_conn.get(f"{UNREAD_QUEUE_KEY}:{key_mode}")
                if raw:
                    s = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                    data = json.loads(s)
                    if isinstance(data, list):
                        self._unread_queues_mem[key_mode] = data
                        return data
            except Exception:
                pass
        return []

    def _unread_next_button(self, feedback_id: int, chat_id: Optional[int] = None) -> Optional[Dict[str, str]]:
        idx = self._unread_fb_idx.get(int(feedback_id))
        if idx is None:
            return None
        mode = self._unread_mode_by_chat.get(int(chat_id or 0), "non_contacts")
        q = self._load_unread_queue(mode)
        nxt = idx + 1
        if nxt < len(q):
            return {"text": f"⏭️ التالي في غير المقروءة ({nxt + 1}/{len(q)})", "callback_data": f"sc:unread:open:{nxt}"}
        return {"text": "✅ انتهت القائمة — إعادة فحص", "callback_data": "sc:unread:rescan"}

    async def _open_unread_item(self, chat_id: int, idx: int, edit_msg_id: Optional[int] = None) -> None:
        mode = self._unread_mode_by_chat.get(int(chat_id), "non_contacts")
        queue = self._load_unread_queue(mode)
        if idx < 0 or idx >= len(queue):
            await self.control_bot.send_message(
                "✅ <b>خلصت مراجعة كل الرسائل غير المقروءة!</b>",
                reply_markup={"inline_keyboard": [
                    [{"text": "🔄 إعادة فحص", "callback_data": "sc:unread:rescan"}, {"text": "🗓️ الطابور المجدول", "callback_data": "sc:nav:queue"}],
                ]},
                chat_id=chat_id,
            )
            return

        item = queue[idx]
        tg_id = int(item.get("telegram_user_id") or 0)
        uname = str(item.get("username") or "").strip().lstrip("@")
        lead_label = f"@{uname}" if uname else str(tg_id)
        if edit_msg_id:
            await self.control_bot.edit_message_text(
                edit_msg_id,
                f"🧠 جارٍ تحليل محادثة <b>{esc(lead_label)}</b> ({idx + 1}/{len(queue)}) — تحليل السياق الكامل بالـ AI...",
                chat_id=chat_id,
            )

        ctx: Dict[str, Any] = {}
        tg_fetch_err: Optional[Exception] = None
        try:
            ctx = await self.unread_scanner.fetch_single_lead_context(
                self.user_client, telegram_user_id=tg_id, username=uname, transcriber=self.transcriber, redis_conn=self.redis_conn
            )
        except Exception as exc:
            tg_fetch_err = exc

        conv = self.lookup_or_create_conversation(tg_id, uname)
        if conv is None:
            if tg_fetch_err is not None:
                await self.control_bot.send_message(
                    f"⚠️ تعذر قراءة محادثة <b>{esc(lead_label)}</b>: <code>{esc(tg_fetch_err)}</code>",
                    reply_markup={"inline_keyboard": [
                        [{"text": "⏭️ تخطي للعميل التالي", "callback_data": f"sc:unread:skip:{idx}"}],
                    ]},
                    chat_id=chat_id,
                )
                return
            # Ensure manually matched/active lead exists cleanly
            conn = self._conn()
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    INSERT INTO lead_conversations (telegram_user_id, contact_username, stage, mode, history_bootstrapped, pinned_message_text)
                    VALUES (%s, %s, 'INQUIRY', 'copilot', TRUE, %s)
                    ON CONFLICT DO NOTHING
                    RETURNING *;
                    """,
                    (tg_id, uname, ctx.get("pinned_text")),
                )
                row = cur.fetchone()
                conn.commit()
            conv = dict(row) if row else self.lookup_or_create_conversation(tg_id, uname)
        if conv is None:
            await self.control_bot.send_message(f"⚠️ تعذر فتح سجل المحادثة لـ {esc(lead_label)}", chat_id=chat_id)
            return

        conv_id = conv["id"]
        ch_name = item.get("channel_username") or conv.get("channel_username")
        conv, full_history, merged_turns, active_df, _ctx_ok = await self.hydrate_full_conversation_context(
            conv,
            peer=ctx.get("peer"),
            raw_fallback=ctx.get("raw_messages") or ctx.get("messages") or [],
            channel_username=ch_name,
        )
        if tg_fetch_err is not None and not full_history:
            await self.control_bot.send_message(
                f"⚠️ تعذر قراءة محادثة <b>{esc(lead_label)}</b>: <code>{esc(tg_fetch_err)}</code>",
                reply_markup={"inline_keyboard": [
                    [{"text": "⏭️ تخطي للعميل التالي", "callback_data": f"sc:unread:skip:{idx}"}],
                ]},
                chat_id=chat_id,
            )
            return
        msgs = merged_turns[-5:]
        latest_text = ctx.get("latest_lead_text") or (
            next((str(m.get("content_text") or "") for m in reversed(merged_turns) if str(m.get("sender_role") or "").lower() == "lead"), "")
        ) or item.get("last_msg_preview") or ""
        msg_type = ctx.get("latest_msg_type") or "text"

        if ctx.get("pinned_text"):
            self.update_conversation(conv_id, pinned_message_text=ctx["pinned_text"], pinned_message_id=ctx.get("pinned_id"))

        # True chronological awareness: check who actually sent the last message!
        turn_mode, hours_since, last_msg = compute_turn_mode_from_history(
            full_history,
            followup_count=int(conv.get("followup_count") or 0),
        )
        if turn_mode == "waiting_client_reply":
            next_idx = idx + 1 if idx + 1 < len(queue) else None
            kb_wait = {"inline_keyboard": [[{"text": "⏭️ تخطي للعميل التالي", "callback_data": f"sc:unread:skip:{idx}"}]]} if next_idx is not None else None
            await self.control_bot.send_message(
                f"⏳ <b>{esc(lead_label)}</b>: آخر رسالة كانت <b>منك (أنت/العرض) منذ {hours_since:.0f} ساعة</b>.\n"
                "<i>تم تخطي الرد التلقائي لتجنب إرسال رسالة مزدوجة قبل مرور 24 ساعة.</i>",
                reply_markup=kb_wait,
                chat_id=chat_id,
            )
            return

        display_last_text = str((last_msg or {}).get("content_text") or latest_text)
        last_sender_flag = "outbound" if turn_mode in ("outbound_followup_nudge", "followup_capped") else "inbound"

        # Pre-Scrub Owner-Referral Handoff Detector (runs BEFORE PIIScrubber!)
        if last_sender_flag == "inbound":
            ref_match = detect_owner_referral(
                latest_text,
                channel_username=item.get("channel_username") or conv.get("channel_username"),
                current_stage=conv.get("stage", ""),
                recent_messages=full_history,
            )
            if ref_match:
                decision_ref = self.router.route(latest_text)
                recent_corr_ref = self.learner.get_recent_corrections(decision_ref.intent, limit=3)
                saved_inst_ref = self.learner.get_active_instructions(limit=8)
                await self._run_referral_handoff_flow(
                    conv=conv,
                    ref_match=ref_match,
                    combined_text=ref_match.get("combined_text") or latest_text,
                    recent_msgs=full_history,
                    saved_instructions=saved_inst_ref,
                    recent_corrections=recent_corr_ref,
                    lead_intel_badge=item.get("lead_badge"),
                    channel_username_override=item.get("channel_username") or conv.get("channel_username"),
                    progress_label=f"{idx + 1}/{len(queue)}",
                    unread_idx=idx,
                    unread_next_idx=(idx + 1 if idx + 1 < len(queue) else None),
                )
                return

        # Real AI analysis + Zero-Token Channel Auto-Audit (BEFORE PIIScrubber!)
        decision = self.router.route(latest_text if last_sender_flag == "inbound" else display_last_text)
        recent_corrections = self.learner.get_recent_corrections(decision.intent, limit=3)
        saved_instructions = self.learner.get_active_instructions(limit=8)
        ch_audit = await self.channel_auditor.audit_from_message(
            self.user_client,
            latest_text,
            redis_conn=self.redis_conn,
            db_conn=self._conn(),
            fallback_channel=item.get("channel_username") or conv.get("channel_username"),
        )
        msg_for_ai = latest_text if last_sender_flag == "inbound" else display_last_text
        ch_tier = ch_audit.get("channel_tier") if ch_audit else None
        allow_trial = compute_allow_trial_offer(
            latest_message=msg_for_ai,
            recent_messages=full_history,
            deal_facts=conv.get("deal_facts") if isinstance(conv.get("deal_facts"), dict) else None,
            decision_intent=decision.intent,
            channel_tier=ch_tier,
        )
        brain_out = await self.brain.generate(
            decision=decision,
            current_stage=conv.get("stage", "INQUIRY"),
            latest_lead_message=msg_for_ai,
            recent_messages=full_history,
            pinned_message_text=ctx.get("pinned_text") or conv.get("pinned_message_text"),
            summary_notes=conv.get("summary_notes"),
            recent_corrections=recent_corrections,
            lead_meta={"contact_username": uname, "channel_username": item.get("channel_username")},
            force_ai=True,
            saved_instructions=saved_instructions,
            channel_audit_card=(ch_audit.get("audit_card") if ch_audit else None),
            deal_facts=conv.get("deal_facts"),
            turn_mode=turn_mode,
            hours_since_last_outbound=hours_since,
            channel_known_from_leads=bool(ch_audit),
            allow_trial_offer=allow_trial,
            channel_tier=ch_tier,
        )
        opt_dicts = brain_out.to_option_dicts()
        validation = self.hydrator.enforce_option_guards(
            opt_dicts,
            deal_facts=brain_out.deal_facts_update,
            channel_tier=ch_tier,
            allow_trial_offer=allow_trial,
        )

        if brain_out.deal_facts_update:
            self.update_conversation(conv_id, deal_facts=json.dumps(brain_out.deal_facts_update, ensure_ascii=False))
        if brain_out.updated_summary:
            self.update_conversation(conv_id, summary_notes=brain_out.updated_summary, language=decision.language)

        feedback_id = self.learner.create_pending_card(
            conversation_id=conv_id,
            trigger_message_text=latest_text,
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
        self._unread_fb_idx[feedback_id] = idx

        dry_run = is_copilot_dry_run(self.redis_conn)
        card_text = render_suggestion_card(
            lead_label=lead_label,
            stage=brain_out.suggested_stage,
            route_mode=brain_out.route_mode,
            incoming_text=display_last_text,
            coach_tip=brain_out.coach_tip,
            options=opt_dicts,
            guardrail_warning=validation.warning_badge,
            pinned_text=ctx.get("pinned_text") or conv.get("pinned_message_text"),
            channel_username=item.get("channel_username") or conv.get("channel_username"),
            dry_run=dry_run,
            message_type=msg_type,
            ai_understanding=brain_out.updated_summary or None,
            progress_label=f"{idx + 1}/{len(queue)}",
            history_preview=msgs,
            model_used=brain_out.model_used,
            channel_audit_badge=format_audit_badge_ar(ch_audit),
            lead_intel_badge=item.get("lead_badge"),
            last_msg_sender=last_sender_flag,
            hours_since_last_outbound=hours_since if last_sender_flag == "outbound" else None,
        )
        default_pin = False
        next_idx = idx + 1 if idx + 1 < len(queue) else None
        kb = build_suggestion_keyboard(
            feedback_id, brain_out.suggested_stage, pin_override=default_pin, dry_run=dry_run, unread_next_idx=next_idx, option_count=len(opt_dicts)
        )
        sent_map = await self.control_bot.broadcast_message(card_text, reply_markup=kb)
        if sent_map:
            self._save_card_msgs(feedback_id, sent_map)
            first_msg_id = next(iter(sent_map.values()))
            self.learner.set_control_bot_msg_id(feedback_id, first_msg_id)

    async def _show_section(self, chat_id: int, section: str, edit_msg_id: Optional[int] = None) -> None:
        if section == "home":
            text, kb = self._build_home_payload()
        elif section == "unread":
            mode = self._unread_mode_by_chat.get(int(chat_id), "non_contacts")
            if mode == "followup_24h":
                q = self.unread_scanner.query_db_followup_queue(self._conn())
                self._save_unread_queue(q, mode="followup_24h")
                text, kb = render_unread_overview_screen(
                    q,
                    filter_mode=mode,
                    page=0,
                    skipped_waiting_count=getattr(self.unread_scanner, "last_scan_skipped_waiting", 0),
                )
            else:
                q = self._load_unread_queue(mode)
                tg_temp_err = False
                if not q:
                    try:
                        items_nc = await self.unread_scanner.scan_unread_leads(
                            self.user_client, self._conn(), filter_mode="non_contacts", redis_conn=self.redis_conn
                        )
                        self._save_unread_queue(items_nc, mode="non_contacts")
                        items_cp = [x for x in items_nc if x.get("source_tag") == "campaign"]
                        self._save_unread_queue(items_cp, mode="campaign_only")
                        q = items_cp if mode == "campaign_only" else items_nc
                    except TelegramTemporaryError as tg_err:
                        logger.warning(f"Copilot unread section temporary Telegram error: {tg_err}")
                        tg_temp_err = True
                if tg_temp_err:
                    text, kb = _render_tg_temp_error_screen()
                else:
                    text, kb = render_unread_overview_screen(
                        q,
                        filter_mode=mode,
                        page=0,
                        skipped_waiting_count=getattr(self.unread_scanner, "last_scan_skipped_waiting", 0),
                    )
        elif section == "inbox":
            text, kb = render_inbox_screen(self.learner.get_pending_cards(limit=8))
        elif section == "queue":
            text, kb = render_queue_screen(
                self.outbox.list_queued(limit=12),
                dry_run=is_copilot_dry_run(self.redis_conn),
            )
        elif section == "chats":
            text, kb = render_chats_screen(self.learner.list_conversations(limit=12))
        elif section == "learn":
            text, kb = render_learning_center_screen(
                self.learner.get_stats() or {},
                self.learner.get_recent_edits_full(limit=5),
            )
        elif section == "stats":
            text, kb = render_stats_screen(self.learner.get_stats() or {})
        elif section == "settings":
            blocked, _ = self.dispatch_queue.is_hard_blocked()
            gap_lo, gap_hi = get_send_gap_range_sec(self.redis_conn)
            text, kb = render_settings_screen(
                enabled=is_copilot_enabled(self.redis_conn),
                dry_run=is_copilot_dry_run(self.redis_conn),
                model=self.brain.get_active_model(),
                playbook_version=self.config_store.playbook.get("version", "n/a"),
                owner_ids=self.control_bot.get_owner_ids(),
                kill_switch=bool(blocked),
                grace_sec=get_grace_window_sec(self.redis_conn),
                send_gap_min_sec=gap_lo,
                send_gap_max_sec=gap_hi,
                autopilot_status=get_autopilot_status(self.redis_conn),
            )
        elif section == "test":
            self.control_bot.set_chat_state(chat_id, {"mode": "simulate"})
            text = (
                "<b>🧪 محاكي اختبار الذكاء</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "اكتب أي رسالة كأنك عميل (مثلاً: <i>«السعر غالي مفيش أسبوعي؟»</i> أو <i>«ده رشق؟»</i>)، "
                "وهتشوف رد المساعد وتصنيفه فوراً <b>بدون إرسال أي شيء لأي عميل حقيقي</b>."
            )
            kb = {"inline_keyboard": [[{"text": "❌ إلغاء", "callback_data": "sc:cancel"}]]}
        else:
            text, kb = self._build_home_payload()

        if edit_msg_id:
            await self.control_bot.edit_message_text(edit_msg_id, text, reply_markup=kb, chat_id=chat_id)
        else:
            await self.control_bot.send_message(text, reply_markup=kb, chat_id=chat_id)

    async def _run_simulator(self, chat_id: int, sample_msg: str) -> None:
        decision = self.router.route(sample_msg)
        recent_edits = self.learner.get_recent_corrections(decision.intent, limit=3)
        saved_instructions = self.learner.get_active_instructions(limit=8)
        sim_allow_trial = compute_allow_trial_offer(
            latest_message=sample_msg,
            recent_messages=[{"sender_role": "lead", "content_text": sample_msg}],
            decision_intent=decision.intent,
        )
        brain_out = await self.brain.generate(
            decision=decision,
            current_stage="PRICE_NEGOTIATION" if "PRICE" in decision.intent else "INQUIRY",
            latest_lead_message=sample_msg,
            recent_messages=[{"sender_role": "lead", "content_text": sample_msg}],
            recent_corrections=recent_edits,
            saved_instructions=saved_instructions,
            allow_trial_offer=sim_allow_trial,
        )
        opt_dicts = brain_out.to_option_dicts()
        validation = self.hydrator.enforce_option_guards(
            opt_dicts,
            deal_facts=brain_out.deal_facts_update,
            allow_trial_offer=sim_allow_trial,
        )
        self._last_sim_prompt[chat_id] = {"text": sample_msg, "intent": brain_out.detected_intent}
        txt, kb = render_simulator_result(
            sample_msg=sample_msg,
            intent=brain_out.detected_intent,
            route_mode=brain_out.route_mode,
            coach_tip=brain_out.coach_tip,
            options=opt_dicts,
            guardrail_warning=validation.warning_badge,
            model_used=brain_out.model_used,
        )
        await self.control_bot.send_message(txt, reply_markup=kb, chat_id=chat_id)

    # ── Menu / Wizard / Command Handlers ────────────────────────────────────
    async def _handle_menu_action(self, chat_id: int, action_key: str) -> None:
        await self._show_section(chat_id, action_key)

    async def _handle_unmatched_text(self, chat_id: int, text: str) -> None:
        self._last_sim_prompt[chat_id] = {"text": text, "intent": self.router.route(text).intent}
        await self.control_bot.send_message(
            f"💬 وصلت رسالتك:\n<blockquote>{esc(text, 220)}</blockquote>\n"
            "اختر من القائمة تحت أو جرّبها فوراً في المحاكي:",
            reply_markup={"inline_keyboard": [
                [{"text": "🧪 اختبرها في محاكي الذكاء", "callback_data": "sc:sim:run_last"}],
                [{"text": "📬 غير المقروءة", "callback_data": "sc:nav:unread"}, {"text": "🏠 الرئيسية", "callback_data": "sc:nav:home"}],
            ]},
            chat_id=chat_id,
        )

    async def _regenerate_with_instruction(self, chat_id: int, feedback_id: int, instruction_text: str) -> None:
        """
        2-Step Smart Coach Pipeline:
          1) Coach Distiller translates raw colloquial owner meta-feedback into:
             - owner_ack (shown to owner)
             - clean distilled_rule (only if global_rule / both — NEVER raw feedback!)
             - deactivate_rule_ids (auto-disables conflicting old rules)
             - sanitized rewrite_directive (sent inside <internal_coach_directive>)
          2) Reply Generator drafts a fresh client reply guarded by programmatic Anti-Leak Guard
             (1 clean retry on leak; hard-blocks draft if still leaked).
        """
        card = self.learner.get_card(feedback_id)
        if not card:
            await self.control_bot.send_message("⚠️ تعذر العثور على البطاقة.", chat_id=chat_id)
            return
        conv = self.get_conversation_by_id(card["conversation_id"]) if card.get("conversation_id") else None
        if not conv:
            await self.control_bot.send_message("⚠️ تعذر العثور على المحادثة.", chat_id=chat_id)
            return

        trigger_msg = str(card.get("trigger_message_text") or "")
        prev_draft = str(card.get("option_1") or "")
        conv_id = conv["id"]
        recent_msgs = self.get_conversation_history(conv_id, max_messages=200)
        excerpt_lines = []
        for m in recent_msgs[-8:]:
            who = "العميل" if str(m.get("sender_role", "")).lower() == "lead" else "تامر"
            t = str(m.get("content_text") or "").strip().replace("\n", " ")[:120]
            if t:
                excerpt_lines.append(f"{who}: {t}")
        conv_excerpt = "\n".join(excerpt_lines)

        active_detailed = (
            self.learner.get_active_instructions_detailed(limit=30)
            if hasattr(self.learner, "get_active_instructions_detailed")
            else []
        )

        # Step 1: Smart Coach Distiller (stronger model, never dumps raw owner text into flash-lite)
        distill = await self.brain.distill_coaching_feedback(
            raw_feedback=instruction_text,
            client_message=trigger_msg,
            previous_draft=prev_draft,
            conversation_excerpt=conv_excerpt,
            active_rules=active_detailed,
            lead_meta={
                "contact_username": conv.get("contact_username"),
                "channel_username": conv.get("channel_username"),
            },
        )

        # Step 2: Persist distilled rule & deactivate conflicting old rules (never persist raw text on fallback)
        inst_id = 0
        deactivated_ids: List[int] = []
        if not distill.used_fallback:
            if distill.scope in ("global_rule", "both") and distill.distilled_rule:
                inst_id = self.learner.add_gemini_instruction(
                    instruction_text=distill.distilled_rule,
                    trigger_context=trigger_msg,
                    intent=str(card.get("detected_intent") or "GLOBAL_RULE"),
                )
            if distill.deactivate_rule_ids and hasattr(self.learner, "deactivate_instructions"):
                reason = f"superseded_by:#{inst_id}" if inst_id else "coach_conflict"
                deactivated_ids = self.learner.deactivate_instructions(distill.deactivate_rule_ids, reason=reason)

        # Step 3: Send clean Coach acknowledgement to owner (+ Undo button when DB rules changed)
        ack_lines = [f"🧠 <b>{esc(distill.owner_ack)}</b>"]
        if inst_id and distill.distilled_rule:
            ack_lines.append(f"📌 <b>القاعدة المحفوظة (#{inst_id}):</b> {esc(distill.distilled_rule)}")
        if deactivated_ids:
            ids_str = "، ".join(f"#{i}" for i in deactivated_ids)
            ack_lines.append(f"🧹 <b>تم إيقاف قواعد متعارضة:</b> {ids_str}")
        if distill.scope == "global_rule":
            ack_lines.append("ℹ️ تم تحديث القواعد العامة فقط بدون إعادة توليد الرد.")
        else:
            ack_lines.append("جارٍ توليد رد جديد للعميل بناءً على التوجيه النظيف...")

        ack_kb = None
        if inst_id or deactivated_ids:
            undo_key = f"{int(feedback_id)}_{int(time.time())}"
            undo_payload = {"new_rule_id": int(inst_id or 0), "reactivate_ids": list(deactivated_ids)}
            self._rule_undo_map[undo_key] = undo_payload
            if self.redis_conn is not None:
                try:
                    self.redis_conn.set(f"copilot:rule_undo:{undo_key}", json.dumps(undo_payload), ex=86400)
                except Exception:
                    pass
            ack_kb = {"inline_keyboard": [[{"text": "↩️ تراجع عن القاعدة", "callback_data": f"sc:rule_undo:{undo_key}"}]]}

        await self.control_bot.send_message("\n".join(ack_lines), reply_markup=ack_kb, chat_id=chat_id)

        if distill.scope == "global_rule":
            return

        # Step 4: Regenerate client reply using ONLY sanitized rewrite_directive (never raw feedback)
        decision = self.router.route(trigger_msg)
        recent_corrections = self.learner.get_recent_corrections(decision.intent, limit=3)
        saved_instructions = self.learner.get_active_instructions(limit=8)

        clean_directive = (distill.rewrite_directive or "").strip()
        brain_out = None
        opt_dicts: List[Dict[str, Any]] = []
        leak_reason: Optional[str] = None
        for attempt in range(2):
            eff_directive = clean_directive
            if attempt == 1:
                eff_directive = (
                    (clean_directive + "\n" if clean_directive else "")
                    + "تحذير حرج: مسودتك السابقة كررت كلمات من التوجيه الداخلي! اكتب رد العميل فقط بأسلوب طبيعي تماماً بدون أي إشارة أو اقتباس من التوجيه."
                )
            brain_out = await self.brain.generate(
                decision=decision,
                current_stage=conv.get("stage", card.get("stage", "INQUIRY")),
                latest_lead_message=trigger_msg,
                recent_messages=recent_msgs,
                pinned_message_text=conv.get("pinned_message_text"),
                summary_notes=conv.get("summary_notes"),
                recent_corrections=recent_corrections,
                lead_meta={
                    "contact_username": conv.get("contact_username"),
                    "channel_username": conv.get("channel_username"),
                },
                force_ai=True,
                saved_instructions=saved_instructions,
                turn_instruction=eff_directive or None,
                deal_facts=conv.get("deal_facts"),
                num_options=1,
                is_guardrail_retry=(attempt == 1),
            )
            opt_dicts = brain_out.to_option_dicts()
            leak_reason = None
            for od in opt_dicts:
                lr = detect_coaching_leak(str(od.get("text") or ""), owner_raw_feedback=instruction_text)
                if lr:
                    leak_reason = lr
                    break
            if not leak_reason:
                break
            logger.warning(f"AntiLeakGuard: blocked draft attempt {attempt + 1}/2 for card #{feedback_id}: {leak_reason}")

        if leak_reason or not opt_dicts:
            # Hard-reject leaked draft — NEVER show leaked owner coaching as a sendable client reply!
            await self.control_bot.send_message(
                f"🛡️ <b>تم حجب المسودة تلقائياً لحمايتك</b>\n"
                f"السبب: تسريب محتمل لتوجيهك الداخلي داخل رد العميل ({esc(leak_reason or 'مسودة فارغة')}).\n"
                "جرّب الضغط على «✏️ تصحيح وتعليم» لإعادة المحاولة أو اكتب الرد اليدوي مباشرة.",
                reply_markup={"inline_keyboard": [
                    [{"text": "✍️ اكتب الرد النهائي بنفسي", "callback_data": f"sc:edit_raw:{feedback_id}"}],
                    [{"text": "🔄 اقتراح بديل", "callback_data": f"sc:alt:{feedback_id}"}],
                ]},
                chat_id=chat_id,
            )
            return

        validation = self.hydrator.enforce_option_guards(
            opt_dicts,
            deal_facts=brain_out.deal_facts_update,
            owner_raw_feedback=instruction_text,
        )

        # Supersede old card and create a brand-new pending card
        old_msgs = self._get_card_msgs(feedback_id, chat_id, card.get("control_bot_msg_id"))
        self.learner.resolve_card(feedback_id, decision="superseded")
        if old_msgs:
            await self.control_bot.sync_card_messages(old_msgs, "🔄 <i>تم التحديث برد جديد بناءً على توجيهك المنقّح.</i>")

        new_fid = self.learner.create_pending_card(
            conversation_id=conv_id,
            trigger_message_text=trigger_msg,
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
        if feedback_id in self._unread_fb_idx:
            self._unread_fb_idx[new_fid] = self._unread_fb_idx[feedback_id]

        lead_label = f"@{conv.get('contact_username')}" if conv.get("contact_username") else str(conv.get("telegram_user_id"))
        dry_run = is_copilot_dry_run(self.redis_conn)
        card_text = render_suggestion_card(
            lead_label=lead_label,
            stage=brain_out.suggested_stage,
            route_mode=brain_out.route_mode,
            incoming_text=trigger_msg,
            coach_tip=brain_out.coach_tip,
            options=opt_dicts,
            guardrail_warning=validation.warning_badge,
            pinned_text=conv.get("pinned_message_text"),
            channel_username=conv.get("channel_username"),
            dry_run=dry_run,
            ai_understanding=brain_out.updated_summary or None,
            model_used=brain_out.model_used,
        )
        default_pin = False
        unread_idx = self._unread_fb_idx.get(new_fid)
        next_idx = unread_idx + 1 if unread_idx is not None else None
        kb = build_suggestion_keyboard(new_fid, brain_out.suggested_stage, pin_override=default_pin, dry_run=dry_run, unread_next_idx=next_idx, option_count=len(opt_dicts))
        sent_map = await self.control_bot.broadcast_message(card_text, reply_markup=kb)
        if sent_map:
            self._save_card_msgs(new_fid, sent_map)
            self.learner.set_control_bot_msg_id(new_fid, next(iter(sent_map.values())))

    async def _generate_alternative_reply(self, chat_id: int, feedback_id: int) -> None:
        """On-demand 🔄 اقتراح بديل: generates 1 different angle ONLY when tapped."""
        card = self.learner.get_card(feedback_id)
        if not card:
            return
        conv = self.get_conversation_by_id(card["conversation_id"]) if card.get("conversation_id") else None
        if not conv:
            return
        ref_pl = card.get("referral_payload")
        if isinstance(ref_pl, str) and ref_pl.strip():
            try:
                ref_pl = json.loads(ref_pl)
            except Exception:
                ref_pl = None
        if isinstance(ref_pl, dict) and ref_pl.get("referred_handle"):
            recent_msgs = self.get_conversation_history(int(conv["id"]), max_messages=200)
            old_msgs = self._get_card_msgs(feedback_id, chat_id, card.get("control_bot_msg_id"))
            self.learner.resolve_card(feedback_id, decision="superseded")
            if old_msgs:
                await self.control_bot.sync_card_messages(old_msgs, "🔄 <i>تم توليد صياغة إحالة بديلة جديدة.</i>")
            unread_idx = self._unread_fb_idx.get(feedback_id)
            await self._run_referral_handoff_flow(
                conv=conv,
                ref_match={"referred_handle": ref_pl["referred_handle"]},
                combined_text=str(card.get("trigger_message_text") or ""),
                recent_msgs=recent_msgs,
                saved_instructions=self.learner.get_active_instructions(limit=8),
                unread_idx=unread_idx,
            )
            return
        conv_id = int(conv["id"])
        trigger_msg = str(card.get("trigger_message_text") or "")
        prev_reply = str(card.get("option_1") or "").strip()[:180]
        recent_msgs = self.get_conversation_history(conv_id, max_messages=200)
        decision = self.router.route(trigger_msg)
        recent_corrections = self.learner.get_recent_corrections(decision.intent, limit=3)
        saved_instructions = self.learner.get_active_instructions(limit=8)

        brain_out = await self.brain.generate(
            decision=decision,
            current_stage=conv.get("stage", card.get("stage", "INQUIRY")),
            latest_lead_message=trigger_msg,
            recent_messages=recent_msgs,
            pinned_message_text=conv.get("pinned_message_text"),
            summary_notes=conv.get("summary_notes"),
            recent_corrections=recent_corrections,
            lead_meta={
                "contact_username": conv.get("contact_username"),
                "channel_username": conv.get("channel_username"),
            },
            force_ai=True,
            saved_instructions=saved_instructions,
            turn_instruction=f"اقترح رداً بديلاً مختلفاً بزاوية إقناع أخرى غير الرد السابق: {prev_reply}",
            deal_facts=conv.get("deal_facts"),
            num_options=1,
        )
        opt_dicts = brain_out.to_option_dicts()
        validation = self.hydrator.enforce_option_guards(opt_dicts, deal_facts=brain_out.deal_facts_update)

        old_msgs = self._get_card_msgs(feedback_id, chat_id, card.get("control_bot_msg_id"))
        self.learner.resolve_card(feedback_id, decision="superseded")
        if old_msgs:
            await self.control_bot.sync_card_messages(old_msgs, "🔄 <i>تم توليد اقتراح بديل جديد.</i>")

        new_fid = self.learner.create_pending_card(
            conversation_id=conv_id,
            trigger_message_text=trigger_msg,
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
        if feedback_id in self._unread_fb_idx:
            self._unread_fb_idx[new_fid] = self._unread_fb_idx[feedback_id]

        lead_label = f"@{conv.get('contact_username')}" if conv.get("contact_username") else str(conv.get("telegram_user_id"))
        dry_run = is_copilot_dry_run(self.redis_conn)
        card_text = render_suggestion_card(
            lead_label=lead_label,
            stage=brain_out.suggested_stage,
            route_mode=brain_out.route_mode,
            incoming_text=trigger_msg,
            coach_tip=brain_out.coach_tip,
            options=opt_dicts,
            guardrail_warning=validation.warning_badge,
            pinned_text=conv.get("pinned_message_text"),
            channel_username=conv.get("channel_username"),
            dry_run=dry_run,
            ai_understanding=brain_out.updated_summary or None,
            model_used=brain_out.model_used,
        )
        default_pin = False
        unread_idx = self._unread_fb_idx.get(new_fid)
        next_idx = unread_idx + 1 if unread_idx is not None else None
        kb = build_suggestion_keyboard(new_fid, brain_out.suggested_stage, pin_override=default_pin, dry_run=dry_run, unread_next_idx=next_idx, option_count=len(opt_dicts))
        sent_map = await self.control_bot.broadcast_message(card_text, reply_markup=kb)
        if sent_map:
            self._save_card_msgs(new_fid, sent_map)
            self.learner.set_control_bot_msg_id(new_fid, next(iter(sent_map.values())))

    async def _handle_wizard_text(self, chat_id: int, state: Dict[str, Any], text: str) -> None:
        mode = state.get("mode")
        if mode == "awaiting_edit_mode_choice":
            fid = int(state["feedback_id"])
            self._pending_captured_edit[int(chat_id)] = {
                "feedback_id": fid,
                "text": text,
                "expires_at": time.time() + 300,
            }
            await self.control_bot.send_message(
                "✍️ <b>استلمت كلامك!</b> تحب أتعامل معاه إزاي؟\n"
                f"<blockquote>{esc(text, 320)}</blockquote>",
                reply_markup={"inline_keyboard": [
                    [{"text": "🧠 حفظ كتوجيه دائم لـ Gemini + إعادة التوليد", "callback_data": f"sc:edit_cap_inst:{fid}"}],
                    [{"text": "✍️ إرسال هذا النص كرد يدوي للعميل", "callback_data": f"sc:edit_cap_raw:{fid}"}],
                    [{"text": "❌ إلغاء", "callback_data": "sc:cancel"}],
                ]},
                chat_id=chat_id,
            )
            return
        if mode == "edit_card":
            await self._handle_bot_edit_text(int(state["feedback_id"]), text, chat_id=chat_id)
            return
        if mode == "edit_instruction":
            await self._regenerate_with_instruction(chat_id, int(state["feedback_id"]), text)
            return
        if mode == "global_instruction":
            inst_id = self.learner.add_gemini_instruction(instruction_text=text, trigger_context="قاعدة دائمة من مركز التعلّم", intent="GLOBAL_RULE")
            await self.control_bot.send_message(
                f"🧠 <b>تم حفظ التوجيه الدائم لـ Gemini (#{inst_id})!</b>\n"
                f"<blockquote>{esc(text, 300)}</blockquote>\n"
                "المساعد هيلتزم بيه في كل الردود الجاية تلقائياً.",
                reply_markup={"inline_keyboard": [
                    [{"text": "🧠 توجيه جديد", "callback_data": "sc:learn:inst_add"}, {"text": "🎓 مركز التعلّم", "callback_data": "sc:nav:learn"}],
                ]},
                chat_id=chat_id,
            )
            return
        if mode == "simulate":
            await self._run_simulator(chat_id, text)
            return
        if mode == "teach_q":
            self.control_bot.set_chat_state(chat_id, {"mode": "teach_a", "trigger_text": text})
            await self.control_bot.send_message(
                f"✍️ تمام! الرسالة هي:\n<blockquote>{esc(text, 250)}</blockquote>\n"
                "دلوقتي اكتب <b>ردك المثالي بأسلوبك</b> عشان المساعد يتعلّمه ويستخدمه فوراً:",
                reply_markup={"inline_keyboard": [[{"text": "❌ إلغاء", "callback_data": "sc:cancel"}]]},
                chat_id=chat_id,
            )
            return
        if mode == "teach_a":
            trig = str(state.get("trigger_text", "") or "").strip()
            intent = str(state.get("intent") or self.router.route(trig).intent)
            fid = self.learner.add_taught_example(trig, text, intent=intent)
            try:
                await self.style_memory.upsert_episode(
                    client_turn_context=trig,
                    tamer_reply=text,
                    intent_tag=intent,
                    language=detect_language(trig),
                    outcome="OWNER_GOLD",
                    outcome_weight=5.0,
                    source="taught_manual",
                )
            except Exception as exc:
                logger.debug(f"StyleMemory taught upsert skipped: {exc}")
            await self.control_bot.send_message(
                f"🎓 <b>تم الحفظ بنجاح!</b> (مثال #{fid} · <code>{esc(intent)}</code>)\n"
                "المساعد هيبدأ يستخدم أسلوبك ده في الردود الجاية تلقائياً.",
                reply_markup={"inline_keyboard": [
                    [{"text": "➕ علّمه مثال تاني", "callback_data": "sc:learn:teach"}, {"text": "🎓 مركز التعلّم", "callback_data": "sc:nav:learn"}]
                ]},
                chat_id=chat_id,
            )
            return
        if mode == "enroll":
            uname = text.strip().lstrip("@")
            conn = self._conn()
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO lead_conversations (contact_username, stage, mode) VALUES (%s, 'POST_OFFER', 'copilot') ON CONFLICT DO NOTHING;",
                    (uname,),
                )
                conn.commit()
            await self.control_bot.send_message(
                f"✅ تم إضافة <b>@{esc(uname)}</b> لنطاق المساعد.",
                reply_markup={"inline_keyboard": [[{"text": "💬 المحادثات", "callback_data": "sc:nav:chats"}]]},
                chat_id=chat_id,
            )
            return
        if mode == "learn_target":
            await self.study_manual_chat(chat_id, text)
            return
        if mode == "study_correction":
            s_key = str(state.get("study_key") or "")
            await self.study_manual_chat(chat_id, "", owner_correction=text, reuse_study_key=s_key)
            return
        if mode == "pin_note":
            cid = int(state["conversation_id"])
            self.update_conversation(cid, pinned_message_text=text[:400])
            conv = self.get_conversation_by_id(cid)
            if conv:
                dt, dk = render_chat_detail_screen(conv, self.get_last_5_messages(cid))
                await self.control_bot.send_message(f"📌 تم تحديث الملاحظة المثبتة!\n\n{dt}", reply_markup=dk, chat_id=chat_id)

    # ── Control Bot Callbacks ───────────────────────────────────────────────
    async def _handle_bot_callback(self, data: str, cq: Dict[str, Any]) -> None:
        parts = data.split(":")
        if len(parts) < 2 or parts[0] != "sc":
            return
        action = parts[1]
        msg_obj = cq.get("message") or {}
        bot_msg_id = msg_obj.get("message_id")
        chat_id = int((msg_obj.get("chat") or {}).get("id") or (cq.get("from") or {}).get("id") or self.control_bot.owner_id)

        if action == "cancel":
            self.control_bot.set_chat_state(chat_id, None)
            self._pending_captured_edit.pop(int(chat_id), None)
            await self._show_section(chat_id, "home", edit_msg_id=bot_msg_id)
            return

        if action == "nav" and len(parts) >= 3:
            await self._show_section(chat_id, parts[2], edit_msg_id=bot_msg_id)
            return

        if action == "unread" and len(parts) >= 3:
            sub = parts[2]
            mode = self._unread_mode_by_chat.get(chat_id, "non_contacts")
            if sub == "rescan":
                if mode == "followup_24h":
                    q = self.unread_scanner.query_db_followup_queue(self._conn())
                    self._save_unread_queue(q, mode="followup_24h")
                    t, kb = render_unread_overview_screen(q, filter_mode=mode, page=0)
                else:
                    if bot_msg_id:
                        await self.control_bot.edit_message_text(bot_msg_id, "🔍 جارٍ فحص كل الرسائل غير المقروءة (0 توكنز — يستبعد أصحابك 100%)...", chat_id=chat_id)
                    try:
                        items_nc = await self.unread_scanner.scan_unread_leads(
                            self.user_client, self._conn(), filter_mode="non_contacts", redis_conn=self.redis_conn
                        )
                        self._save_unread_queue(items_nc, mode="non_contacts")
                        items_cp = [x for x in items_nc if x.get("source_tag") == "campaign"]
                        self._save_unread_queue(items_cp, mode="campaign_only")
                        active_list = items_cp if mode == "campaign_only" else items_nc
                        t, kb = render_unread_overview_screen(
                            active_list,
                            filter_mode=mode,
                            page=0,
                            skipped_waiting_count=getattr(self.unread_scanner, "last_scan_skipped_waiting", 0),
                        )
                    except TelegramTemporaryError as tg_err:
                        logger.warning(f"Copilot unread rescan temporary Telegram error: {tg_err}")
                        t, kb = _render_tg_temp_error_screen()
                if bot_msg_id:
                    await self.control_bot.edit_message_text(bot_msg_id, t, reply_markup=kb, chat_id=chat_id)
                else:
                    await self.control_bot.send_message(t, reply_markup=kb, chat_id=chat_id)
            elif sub == "mode" and len(parts) >= 4:
                if parts[3] == "followup_24h":
                    new_mode = "followup_24h"
                    q = self.unread_scanner.query_db_followup_queue(self._conn())
                    self._save_unread_queue(q, mode="followup_24h")
                else:
                    new_mode = "campaign_only" if parts[3] == "campaign_only" else "non_contacts"
                    q = self._load_unread_queue(new_mode)
                self._unread_mode_by_chat[chat_id] = new_mode
                t, kb = render_unread_overview_screen(
                    q,
                    filter_mode=new_mode,
                    page=0,
                    skipped_waiting_count=getattr(self.unread_scanner, "last_scan_skipped_waiting", 0),
                )
                await self.control_bot.edit_message_text(bot_msg_id, t, reply_markup=kb, chat_id=chat_id)
            elif sub == "page" and len(parts) >= 4:
                q = self._load_unread_queue(mode)
                t, kb = render_unread_overview_screen(q, filter_mode=mode, page=int(parts[3]))
                await self.control_bot.edit_message_text(bot_msg_id, t, reply_markup=kb, chat_id=chat_id)
            elif sub == "open" and len(parts) >= 4:
                await self._open_unread_item(chat_id, int(parts[3]), edit_msg_id=bot_msg_id)
            elif sub == "skip" and len(parts) >= 4:
                await self._open_unread_item(chat_id, int(parts[3]) + 1, edit_msg_id=bot_msg_id)
            return

        if action == "inbox" and len(parts) >= 3 and parts[2] == "next":
            pending = self.learner.get_pending_cards(limit=1)
            if not pending:
                await self.control_bot.send_message(
                    "✅ مفيش عملاء تانيين معلّقين حالياً!",
                    reply_markup={"inline_keyboard": [[{"text": "🗓️ عرض الطابور المجدول", "callback_data": "sc:nav:queue"}]]},
                    chat_id=chat_id,
                )
                return
            await self._handle_bot_callback(f"sc:open:{pending[0]['id']}", cq)
            return

        if action == "q" and len(parts) >= 3:
            sub = parts[2]
            if sub == "cancel" and len(parts) >= 4:
                self.outbox.cancel_item(int(parts[3]))
                await self._show_section(chat_id, "queue", edit_msg_id=bot_msg_id)
            elif sub == "now" and len(parts) >= 4:
                if is_copilot_dry_run(self.redis_conn):
                    await self.control_bot.send_message(
                        "🟡 النظام حالياً في وضع <b>DRY_RUN</b> — فعّل <b>LIVE</b> أولاً من ⚙️ الإعدادات لإرسال الرسائل.",
                        chat_id=chat_id,
                    )
                else:
                    self.outbox.bump_to_now(int(parts[3]))
                    await self.control_bot.send_message("⚡ تم تقديم الرسالة للإرسال الفوري في الدورة القادمة (خلال ثوانٍ).", chat_id=chat_id)
                await self._show_section(chat_id, "queue", edit_msg_id=bot_msg_id)
            elif sub == "activate_staged":
                if is_copilot_dry_run(self.redis_conn):
                    await self.control_bot.send_message(
                        "🟡 فعّل وضع <b>LIVE</b> أولاً من الإعدادات قبل إطلاق الطابور المجهّز.",
                        chat_id=chat_id,
                    )
                else:
                    res = self.outbox.activate_staged_queue()
                    await self.control_bot.send_message(
                        f"🚀 <b>تم إطلاق الطابور المجهّز!</b>\n"
                        f"• تم تفعيل وجدولة: <b>{res['activated']}</b> رسالة (بفاصل 1–3 د)\n"
                        f"• تم إلغاء رسائل قديمة (ردّ العميل بعدها): <b>{res['cancelled_stale']}</b>",
                        chat_id=chat_id,
                    )
                await self._show_section(chat_id, "queue", edit_msg_id=bot_msg_id)
            elif sub == "clear_staged":
                n = self.outbox.cancel_staged()
                await self.control_bot.send_message(f"🗑️ تم مسح {n} رسالة مجهّزة من وضع التجربة والبدء على نظافة.", chat_id=chat_id)
                await self._show_section(chat_id, "queue", edit_msg_id=bot_msg_id)
            elif sub == "clear":
                n = self.outbox.cancel_all()
                await self.control_bot.send_message(f"🧹 تم إلغاء {n} رسالة من الطابور.", chat_id=chat_id)
                await self._show_section(chat_id, "queue", edit_msg_id=bot_msg_id)
            return

        if action == "enroll":
            self.control_bot.set_chat_state(chat_id, {"mode": "enroll"})
            await self.control_bot.send_message(
                "➕ اكتب يوزر العميل (مثال: <code>@trader_owner</code>) لإضافته للمساعد:",
                reply_markup={"inline_keyboard": [[{"text": "❌ إلغاء", "callback_data": "sc:cancel"}]]},
                chat_id=chat_id,
            )
            return

        if action == "sim" and len(parts) >= 3:
            if parts[2] == "run_last":
                sim = self._last_sim_prompt.get(chat_id)
                if sim and sim.get("text"):
                    await self._run_simulator(chat_id, sim["text"])
                return
            if parts[2] == "teach":
                sim = self._last_sim_prompt.get(chat_id)
                if not sim:
                    self.control_bot.set_chat_state(chat_id, {"mode": "teach_q"})
                    await self.control_bot.send_message("✍️ اكتب رسالة العميل الأول:", chat_id=chat_id)
                    return
                self.control_bot.set_chat_state(chat_id, {"mode": "teach_a", "trigger_text": sim["text"], "intent": sim["intent"]})
                await self.control_bot.send_message(
                    f"✍️ اكتب ردك المثالي للرسالة:\n<blockquote>{esc(sim['text'], 250)}</blockquote>",
                    reply_markup={"inline_keyboard": [[{"text": "❌ إلغاء", "callback_data": "sc:cancel"}]]},
                    chat_id=chat_id,
                )
                return

        # Learning Center actions
        if action == "study_conv" and len(parts) >= 3:
            await self.study_manual_chat(chat_id, "", conv_id=int(parts[2]))
            return

        if action == "study_uid" and len(parts) >= 3:
            await self.study_manual_chat(chat_id, str(parts[2]).strip())
            return

        if action == "study_picker" and len(parts) >= 3 and parts[2] == "refresh":
            await self._show_recent_manual_picker(chat_id, edit_msg_id=bot_msg_id, force_refresh=True)
            return

        if action == "study_nudge_skip" and len(parts) >= 3:
            if bot_msg_id:
                await self.control_bot.edit_message_text(bot_msg_id, "👍 تمام، تم تجاهل اقتراح دراسة الشات.", chat_id=chat_id)
            return

        if action == "study_ok" and len(parts) >= 3:
            await self._apply_manual_study_approval(chat_id, parts[2], save_rule=True, bot_msg_id=bot_msg_id)
            return

        if action == "study_style" and len(parts) >= 3:
            await self._apply_manual_study_approval(chat_id, parts[2], save_rule=False, bot_msg_id=bot_msg_id)
            return

        if action == "study_fix" and len(parts) >= 3:
            s_key = parts[2]
            self.control_bot.set_chat_state(chat_id, {"mode": "study_correction", "study_key": s_key, "expires_at": time.time() + 300})
            await self.control_bot.send_message(
                "✏️ <b>صحّح فهمي في سطر واحد:</b>\n"
                "<i>(مثال: لأ أنا قلتله كده عشان قناته ضعيفة مش عشان السعر)</i>",
                reply_markup={"inline_keyboard": [[{"text": "❌ إلغاء", "callback_data": "sc:cancel"}]]},
                chat_id=chat_id,
            )
            return

        if action == "study_skip" and len(parts) >= 3:
            self._drop_study_payload(parts[2])
            if bot_msg_id:
                await self.control_bot.edit_message_text(bot_msg_id, "❌ <i>تم تجاهل الدراسة — لم يُحفظ أي شيء.</i>", chat_id=chat_id)
            return

        if action == "learn" and len(parts) >= 3:
            sub = parts[2]
            if sub == "study_prompt":
                await self._show_recent_manual_picker(chat_id, edit_msg_id=bot_msg_id, force_refresh=False)
                return
            if sub == "study_manual_input":
                self.control_bot.set_chat_state(chat_id, {"mode": "learn_target", "expires_at": time.time() + 300})
                await self.control_bot.send_message(
                    "🎓 <b>أرسل يوزرنيم العميل أو رابط المحادثة أو الـ ID</b>\n"
                    "<i>(مثال: <code>@Global_goold</code>)</i> — هقرأ آخر 25 رسالة وأشرح لك ليه رديت كده قبل ما أحفظ أي حاجة.",
                    reply_markup={"inline_keyboard": [[{"text": "❌ إلغاء", "callback_data": "sc:cancel"}]]},
                    chat_id=chat_id,
                )
                return
            if sub == "inst_add":
                self.control_bot.set_chat_state(chat_id, {"mode": "global_instruction"})
                await self.control_bot.send_message(
                    "🧠 <b>توجيه دائم لـ Gemini (Instructions for Gemini)</b>\n"
                    "اكتب أي قاعدة أو أسلوب عايز الذكاء يلتزم بيه دايماً (مثال: <i>«اطلب رابط القناة الأول، لو كبيرة اشتغل شهر مجاني تبادل، لو صغيرة دفع مقدم»</i>):",
                    reply_markup={"inline_keyboard": [[{"text": "❌ إلغاء", "callback_data": "sc:cancel"}]]},
                    chat_id=chat_id,
                )
            elif sub == "teach":
                self.control_bot.set_chat_state(chat_id, {"mode": "teach_q"})
                await self.control_bot.send_message(
                    "🎓 <b>إضافة مثال تدريبي (خطوة 1/2)</b>\n"
                    "اكتب سؤال أو اعتراض العميل (مثال: <i>«بكام النشر الخارجي؟»</i> أو <i>«ده رشق؟»</i>):",
                    reply_markup={"inline_keyboard": [[{"text": "❌ إلغاء", "callback_data": "sc:cancel"}]]},
                    chat_id=chat_id,
                )
            elif sub == "edits":
                t, kb = render_edits_list_screen(self.learner.get_recent_edits_full(limit=8))
                await self.control_bot.edit_message_text(bot_msg_id, t, reply_markup=kb, chat_id=chat_id)
            elif sub == "del" and len(parts) >= 4:
                self.learner.delete_correction(int(parts[3]))
                t, kb = render_edits_list_screen(self.learner.get_recent_edits_full(limit=8))
                await self.control_bot.edit_message_text(bot_msg_id, t, reply_markup=kb, chat_id=chat_id)
            elif sub == "templates":
                t, kb = render_templates_screen(self.config_store)
                await self.control_bot.edit_message_text(bot_msg_id, t, reply_markup=kb, chat_id=chat_id)
            elif sub == "distill":
                rep = self.learner.generate_distillation_report(limit=30)
                await self.control_bot.send_message(
                    f"<b>🧠 تقرير التقطير</b>\n<pre>{esc(rep, 3400)}</pre>",
                    reply_markup={"inline_keyboard": [[{"text": "🔙 مركز التعلّم", "callback_data": "sc:nav:learn"}]]},
                    chat_id=chat_id,
                )
            elif sub == "reload":
                info = self.config_store.reload()
                await self.control_bot.send_message(
                    f"🔄 <b>تم تحديث القوالب والأسلوب!</b>\n{format_reload_info_ar(info)}",
                    chat_id=chat_id,
                )
            return

        # Autopilot Kill Switch & 7-Day Trial Toggle
        if action == "autopilot" and len(parts) >= 3:
            sub = parts[2]
            if sub == "off":
                disable_autopilot(self.redis_conn)
                q_rem = self.outbox.count_queued()
                await self.control_bot.send_message(
                    f"⏸️ <b>تم إيقاف الأوتوبيلوت فوراً!</b>\n"
                    f"كل الردود القادمة ستعود لموافقتك اليدوية.\n"
                    f"• الرسائل المتبقية حالياً في الطابور: <b>{q_rem}</b>",
                    reply_markup={"inline_keyboard": [
                        [{"text": "🗓️ مراجعة/إلغاء الطابور", "callback_data": "sc:nav:queue"}],
                        [{"text": "⚙️ الإعدادات", "callback_data": "sc:nav:settings"}],
                    ]},
                    chat_id=chat_id,
                )
            elif sub == "on7":
                enable_autopilot(self.redis_conn, days=7)
                await self._show_section(chat_id, "settings", edit_msg_id=bot_msg_id)
            return

        # Settings actions (with 2-step confirmation before LIVE)
        if action == "set" and len(parts) >= 3:
            sub = parts[2]
            if sub == "toggle_en":
                new_val = "false" if is_copilot_enabled(self.redis_conn) else "true"
                if self.redis_conn is not None:
                    self.redis_conn.set("copilot:enabled", new_val)
                await self._show_section(chat_id, "settings", edit_msg_id=bot_msg_id)
            elif sub == "dry_on":
                if self.redis_conn is not None:
                    self.redis_conn.set("copilot:dry_run", "true")
                await self._show_section(chat_id, "settings", edit_msg_id=bot_msg_id)
            elif sub == "live_ask":
                await self.control_bot.edit_message_text(
                    bot_msg_id,
                    "⚠️ <b>تأكيد تفعيل الإرسال الفعلي (LIVE)</b>\n"
                    "━━━━━━━━━━━━━━━━━━\n"
                    "بعد التأكيد، أي ضغطة على <b>[🗓️ جدولة الرد]</b> ستُرسل الرسالة فعلياً من حسابك <b>@tamerads1</b> إلى العميل.\n"
                    "(لن يُرسل أي شيء بدون ضغطتك!)",
                    reply_markup={"inline_keyboard": [
                        [{"text": "🟢 نعم، فعّل الإرسال الفعلي", "callback_data": "sc:set:live_confirm"}],
                        [{"text": "🟡 لا، خلّيه تجريبي (DRY_RUN)", "callback_data": "sc:nav:settings"}],
                    ]},
                    chat_id=chat_id,
                )
            elif sub == "live_confirm":
                if self.redis_conn is not None:
                    self.redis_conn.set("copilot:dry_run", "false")
                staged_cnt = self.outbox.count_staged()
                if staged_cnt > 0:
                    await self.control_bot.edit_message_text(
                        bot_msg_id,
                        f"🟢 <b>تم تفعيل الإرسال الفعلي (LIVE)!</b>\n"
                        "━━━━━━━━━━━━━━━━━━\n"
                        f"📦 لديك <b>{staged_cnt}</b> رسالة مجهّزة في الطابور من وضع التجربة:\n"
                        "<i>(لن يُرسل أي شيء تلقائياً — اختر الإجراء المطلوب)</i>",
                        reply_markup={"inline_keyboard": [
                            [{"text": f"🚀 بدء إرسال الرسائل المجهّزة ({staged_cnt}) بفاصل 1–3 د", "callback_data": "sc:q:activate_staged"}],
                            [{"text": "🗑️ مسح الطابور المجهّز والبدء على نظافة", "callback_data": "sc:q:clear_staged"}],
                            [{"text": "🗓️ عرض الطابور أولاً", "callback_data": "sc:nav:queue"}],
                        ]},
                        chat_id=chat_id,
                    )
                else:
                    await self._show_section(chat_id, "settings", edit_msg_id=bot_msg_id)
            elif sub == "grace" and len(parts) >= 4:
                sec = max(60, min(300, int(parts[3])))
                if self.redis_conn is not None:
                    self.redis_conn.set("copilot:grace_sec", str(sec))
                await self._show_section(chat_id, "settings", edit_msg_id=bot_msg_id)
            elif sub == "model" and len(parts) >= 4:
                try:
                    self.brain.set_active_model(parts[3])
                except ValueError:
                    pass
                await self._show_section(chat_id, "settings", edit_msg_id=bot_msg_id)
            return

        # Chat management callbacks
        if action == "chat" and len(parts) >= 3:
            cid = int(parts[2])
            conv = self.get_conversation_by_id(cid)
            if conv:
                dt, dk = render_chat_detail_screen(conv, self.get_last_5_messages(cid))
                await self.control_bot.edit_message_text(bot_msg_id, dt, reply_markup=dk, chat_id=chat_id)
            return

        if action in ("chat_pause", "chat_resume", "chat_close") and len(parts) >= 3:
            cid = int(parts[2])
            if action == "chat_pause":
                self.update_conversation(cid, mode="paused_human")
                self.debouncer.cancel(cid)
            elif action == "chat_resume":
                self.update_conversation(cid, mode="copilot")
            elif action == "chat_close":
                self.update_conversation(cid, stage="CLOSED_WON")
            conv = self.get_conversation_by_id(cid)
            if conv:
                dt, dk = render_chat_detail_screen(conv, self.get_last_5_messages(cid))
                await self.control_bot.edit_message_text(bot_msg_id, dt, reply_markup=dk, chat_id=chat_id)
            return

        if action == "chat_pin" and len(parts) >= 3:
            cid = int(parts[2])
            self.control_bot.set_chat_state(chat_id, {"mode": "pin_note", "conversation_id": cid})
            await self.control_bot.send_message(
                "📌 اكتب الملاحظة أو الاتفاق المختصر لتثبيته في ذاكرة هذه المحادثة (يوفّر توكنز جداً):",
                reply_markup={"inline_keyboard": [[{"text": "❌ إلغاء", "callback_data": "sc:cancel"}]]},
                chat_id=chat_id,
            )
            return

        if action == "resume" and len(parts) >= 3:
            conv_id = int(parts[2])
            self.update_conversation(conv_id, mode="copilot")
            if bot_msg_id:
                await self.control_bot.edit_message_text(
                    bot_msg_id, "▶️ <b>تم إعادة تفعيل المساعد لهذه المحادثة.</b>", chat_id=chat_id
                )
            return

        # Suggestion card callbacks
        if len(parts) < 3:
            return
        feedback_id = int(parts[2])
        card = self.learner.get_card(feedback_id)
        if not card:
            return
        conv = self.get_conversation_by_id(card["conversation_id"]) if card.get("conversation_id") else None
        if not conv:
            return
        card_msgs = self._get_card_msgs(feedback_id, chat_id, bot_msg_id)

        if action == "open":
            ref_pl = card.get("referral_payload")
            if isinstance(ref_pl, str) and ref_pl.strip():
                try:
                    ref_pl = json.loads(ref_pl)
                except Exception:
                    ref_pl = None
            if isinstance(ref_pl, dict) and ref_pl.get("referred_handle"):
                lead_label = f"@{conv.get('contact_username')}" if conv.get("contact_username") else str(conv.get("telegram_user_id"))
                dry_run = is_copilot_dry_run(self.redis_conn)
                txt = render_referral_handoff_card(
                    lead_label=lead_label,
                    referred_handle=str(ref_pl.get("referred_handle", "")),
                    status_badge_ar=str(ref_pl.get("status_badge_ar", "")),
                    can_message_owner=bool(ref_pl.get("can_message_owner", False)),
                    incoming_text=card.get("trigger_message_text", ""),
                    support_reply=str(ref_pl.get("support_reply") or card.get("option_1") or ""),
                    referred_owner_opener=str(ref_pl.get("referred_owner_opener") or card.get("option_2") or ""),
                    coach_tip=card.get("coach_tip", ""),
                    guardrail_warning=card.get("guardrail_warning") or "",
                    channel_username=ref_pl.get("channel_username") or conv.get("channel_username"),
                    model_used=card.get("model_used"),
                    dry_run=dry_run,
                )
                kb = build_referral_handoff_keyboard(
                    feedback_id,
                    can_message_owner=bool(ref_pl.get("can_message_owner", False)),
                    dry_run=dry_run,
                )
                mid = await self.control_bot.send_message(txt, reply_markup=kb, chat_id=chat_id)
                if mid:
                    card_msgs[chat_id] = mid
                    self._save_card_msgs(feedback_id, card_msgs)
                return
            opts = [
                {"text": card.get("option_1", ""), "action_tag": card.get("option_1_action", "NONE"), "should_pin": card.get("option_1_pin", False)},
                {"text": card.get("option_2", ""), "action_tag": card.get("option_2_action", "NONE"), "should_pin": card.get("option_2_pin", False)},
                {"text": card.get("option_3", ""), "action_tag": card.get("option_3_action", "NONE"), "should_pin": card.get("option_3_pin", False)},
            ]
            lead_label = f"@{conv.get('contact_username')}" if conv.get("contact_username") else str(conv.get("telegram_user_id"))
            txt = render_suggestion_card(
                lead_label=lead_label,
                stage=card.get("stage", "POST_OFFER"),
                route_mode=card.get("route_mode", "llm"),
                incoming_text=card.get("trigger_message_text", ""),
                coach_tip=card.get("coach_tip", ""),
                options=opts,
                guardrail_warning=card.get("guardrail_warning") or "",
                pinned_text=conv.get("pinned_message_text"),
                channel_username=conv.get("channel_username"),
                dry_run=is_copilot_dry_run(self.redis_conn),
                model_used=card.get("model_used"),
            )
            default_pin = False
            dry_run = is_copilot_dry_run(self.redis_conn)
            opt_cnt = sum(1 for k in ("option_1", "option_2", "option_3") if str(card.get(k) or "").strip()) or 1
            kb = build_suggestion_keyboard(feedback_id, card.get("stage", "INQUIRY"), pin_override=default_pin, dry_run=dry_run, option_count=opt_cnt)
            mid = await self.control_bot.send_message(txt, reply_markup=kb, chat_id=chat_id)
            if mid:
                card_msgs[chat_id] = mid
                self._save_card_msgs(feedback_id, card_msgs)
            return

        if action == "hist":
            msgs = self.get_conversation_history(conv["id"], max_messages=20) or self.get_last_5_messages(conv["id"])
            lines = [f"<b>📜 سياق المحادثة — @{esc(conv.get('contact_username') or conv.get('telegram_user_id'))}</b>", "━━━━━━━━━━━━━━━━━━"]
            for m in msgs[-15:]:
                r = "👤 العميل" if m.get("sender_role") == "lead" else "🧑‍💼 تامر"
                lines.append(f"• <b>{r}:</b> {esc(m.get('content_text', ''), 180)}")
            await self.control_bot.send_message("\n".join(lines), chat_id=chat_id)
            return

        if action == "togglepin":
            new_pin = self.control_bot.toggle_pin_override(feedback_id, default_val=False)
            opt_cnt = sum(1 for k in ("option_1", "option_2", "option_3") if str(card.get(k) or "").strip()) or 1
            kb = build_suggestion_keyboard(
                feedback_id, card.get("stage", "INQUIRY"), pin_override=new_pin, dry_run=is_copilot_dry_run(self.redis_conn), option_count=opt_cnt
            )
            await self.control_bot.sync_card_markup(card_msgs, kb)
            return

        if action == "alt":
            await self._generate_alternative_reply(chat_id, feedback_id)
            return

        if action in ("ref_both", "ref_owner", "ref_sup_only"):
            ref_pl = card.get("referral_payload")
            if isinstance(ref_pl, str) and ref_pl.strip():
                try:
                    ref_pl = json.loads(ref_pl)
                except Exception:
                    ref_pl = None
            if not isinstance(ref_pl, dict) or not ref_pl.get("referred_handle"):
                await self.control_bot.send_message("⚠️ بيانات الإحالة غير متوفرة لهذه البطاقة.", chat_id=chat_id)
                return
            can_msg_owner = bool(ref_pl.get("can_message_owner", False)) and ref_pl.get("target_status") == "valid_new_user"
            if action in ("ref_both", "ref_owner") and not can_msg_owner:
                await self.control_bot.send_message(
                    f"⛔ تم منع مراسلة <code>@{esc(ref_pl.get('referred_handle'))}</code> تلقائياً: {esc(ref_pl.get('status_badge_ar', 'غير مؤهل'))}",
                    chat_id=chat_id,
                )
                return

            sup_text = str(ref_pl.get("support_reply") or card.get("option_1") or "").strip()
            own_text = str(ref_pl.get("referred_owner_opener") or card.get("option_2") or "").strip()
            claimed = self.learner.claim_card_atomic(
                feedback_id,
                decision=f"sent_{action}",
                final_sent_text=(own_text if action == "ref_owner" else sup_text),
                was_edited=False,
                did_pin=False,
            )
            if not claimed:
                await self.control_bot.edit_message_text(
                    bot_msg_id, f"✅ <i>تم التعامل مع هذه البطاقة بالفعل ({esc(card.get('decision'))}).</i>", chat_id=chat_id
                )
                return

            self.update_conversation(conv["id"], stage="REFERRED_TO_OWNER")
            summary_lines: List[str] = []
            cancel_kb_rows: List[List[Dict[str, str]]] = []
            dry_run = is_copilot_dry_run(self.redis_conn)
            suffix = " · 🟡 DRY_RUN (تجريبي)" if dry_run else " · 🟢 LIVE"

            if action in ("ref_both", "ref_sup_only") and sup_text:
                q_sup = self.outbox.enqueue(
                    conversation_id=conv["id"],
                    feedback_id=feedback_id,
                    telegram_user_id=conv.get("telegram_user_id"),
                    contact_username=conv.get("contact_username"),
                    message_text=sup_text,
                    secondary_bubble=None,
                    should_pin=False,
                    opt_action="REFERRAL_SUPPORT_THANKS",
                    was_edited=False,
                    idempotency_key=f"fb:{feedback_id}:sup",
                )
                lbl_sup = "🟡📥 شكر الدعم مجهّز لـ LIVE" if q_sup.get("staged") else f"1️⃣ شكر الدعم مجدول (#{q_sup['queue_position']} — {format_eta(q_sup['eta_seconds'])})"
                summary_lines.append(
                    f"{lbl_sup}\n<blockquote>{esc(sup_text, 200)}</blockquote>"
                )
                cancel_kb_rows.append([{"text": "❌ حذف شكر الدعم", "callback_data": f"sc:q:cancel:{q_sup['id']}"}])

            if action in ("ref_both", "ref_owner") and own_text:
                owner_conv = self.create_or_link_referred_owner_conversation(ref_pl)
                owner_conv_id = int(owner_conv["id"]) if owner_conv else int(conv["id"])
                q_own = self.outbox.enqueue(
                    conversation_id=owner_conv_id,
                    feedback_id=feedback_id,
                    telegram_user_id=(ref_pl.get("referred_user_id") or (owner_conv.get("telegram_user_id") if owner_conv else None)),
                    contact_username=ref_pl.get("referred_handle"),
                    message_text=own_text,
                    secondary_bubble=None,
                    should_pin=False,
                    opt_action="REFERRAL_OWNER_OPENER",
                    was_edited=False,
                    idempotency_key=f"fb:{feedback_id}:own",
                )
                lbl_own = f"🟡📥 رسالة المالك <code>@{esc(ref_pl.get('referred_handle'))}</code> مجهّزة لـ LIVE" if q_own.get("staged") else f"2️⃣ رسالة المالك <code>@{esc(ref_pl.get('referred_handle'))}</code> مجدولة (#{q_own['queue_position']} — {format_eta(q_own['eta_seconds'])})"
                summary_lines.append(
                    f"{lbl_own}\n<blockquote>{esc(own_text, 260)}</blockquote>"
                )
                cancel_kb_rows.append([{"text": "❌ حذف رسالة المالك", "callback_data": f"sc:q:cancel:{q_own['id']}"}])

            next_btn = self._unread_next_button(feedback_id, chat_id) or {"text": "⏭️ العميل التالي", "callback_data": "sc:inbox:next"}
            cancel_kb_rows.append([next_btn, {"text": "🗓️ الطابور", "callback_data": "sc:nav:queue"}])
            await self.control_bot.sync_card_messages(
                card_msgs,
                f"🤝 <b>تم اعتماد تحويل الإحالة بنجاح</b>{suffix}\n" + "\n".join(summary_lines),
                reply_markup={"inline_keyboard": cancel_kb_rows},
            )
            return

        if action == "send" and len(parts) >= 4:
            idx = int(parts[3])
            text = str(card.get(f"option_{idx}", "") or "").strip()
            opt_action = str(card.get(f"option_{idx}_action", "NONE") or "NONE")
            pin_ov = self.control_bot.get_pin_override(feedback_id)
            # Strictly opt-in: NEVER auto-pin unless the operator explicitly toggled تثبيت: ✅ on this card!
            should_pin = bool(pin_ov) if pin_ov is not None else False
            secondary = self.hydrator.hydrate_action_bubble(opt_action)

            # Atomic double-click protection across both owner accounts
            claimed = self.learner.claim_card_atomic(
                feedback_id, decision=f"sent_opt_{idx}", final_sent_text=text, was_edited=False, did_pin=should_pin
            )
            if not claimed:
                await self.control_bot.edit_message_text(
                    bot_msg_id, f"✅ <i>تم التعامل مع هذه البطاقة بالفعل ({esc(card.get('decision'))}).</i>", chat_id=chat_id
                )
                return

            # Enqueue into persistent staggered anti-ban outbox (stages as staged_dry_run in DRY_RUN!)
            q_info = self.outbox.enqueue(
                conversation_id=conv["id"],
                feedback_id=feedback_id,
                telegram_user_id=conv.get("telegram_user_id"),
                contact_username=conv.get("contact_username"),
                message_text=text,
                secondary_bubble=secondary,
                should_pin=should_pin,
                opt_action=opt_action,
                was_edited=False,
                idempotency_key=f"fb:{feedback_id}",
            )
            if q_info.get("duplicate"):
                await self.control_bot.edit_message_text(
                    bot_msg_id, "✅ <i>تمت جدولة هذه البطاقة بالفعل (منع التكرار).</i>", chat_id=chat_id
                )
                return
            pin_note = " + 📌 تثبيت (لك فقط)" if should_pin else ""
            next_btn = self._unread_next_button(feedback_id, chat_id) or {"text": "⏭️ العميل التالي", "callback_data": "sc:inbox:next"}
            if q_info.get("staged"):
                header_line = f"🟡📥 <b>تم الحفظ في الطابور المجهّز لـ LIVE (#{q_info['queue_position']})</b>{pin_note}\n<i>(لن يُرسل أو يُحذف حتى تفعّل LIVE وتؤكد البدء)</i>"
                cancel_lbl = "❌ حذف من التجهيز"
            else:
                eta_txt = format_eta(q_info["eta_seconds"])
                header_line = f"🗓️ <b>تمت الجدولة في الطابور (#{q_info['queue_position']} — خلال {eta_txt})</b>{pin_note} · 🟢 LIVE"
                cancel_lbl = "❌ إلغاء الجدولة"
            await self.control_bot.sync_card_messages(
                card_msgs,
                f"{header_line}\n<blockquote>{esc(text, 300)}</blockquote>",
                reply_markup={"inline_keyboard": [
                    [{"text": cancel_lbl, "callback_data": f"sc:q:cancel:{q_info['id']}"}, next_btn],
                    [{"text": "🗓️ فتح الطابور", "callback_data": "sc:nav:queue"}],
                ]},
            )
            return

        if action == "edit":
            self.control_bot.set_chat_state(
                chat_id,
                {"mode": "awaiting_edit_mode_choice", "feedback_id": feedback_id, "expires_at": time.time() + 300},
            )
            await self.control_bot.send_message(
                "✏️ <b>اختر طريقة التصحيح والتعلّم:</b>\n"
                "1️⃣ <b>Instructions for Gemini:</b> اكتب توجيهك للموديل — هيتعلّمه للأبد ويعيد توليد رد جديد فوراً.\n"
                "2️⃣ <b>رد يدوي مباشر:</b> اكتب الرد النهائي بنفسك ليتجهّز/يتجدوَل فوراً للعميل.\n"
                "<i>(تقدر تكتب كلامك مباشرة الآن وهسألك تحفظه كتوجيه أم رد يدوي!)</i>",
                reply_markup={"inline_keyboard": [
                    [{"text": "🧠 Instructions for Gemini (إعادة التوليد)", "callback_data": f"sc:edit_inst:{feedback_id}"}],
                    [{"text": "✍️ اكتب الرد النهائي بنفسي", "callback_data": f"sc:edit_raw:{feedback_id}"}],
                    [{"text": "❌ إلغاء", "callback_data": "sc:cancel"}],
                ]},
                chat_id=chat_id,
            )
            return

        if action == "edit_cap_inst":
            cap = self._pending_captured_edit.pop(int(chat_id), None)
            if not cap or int(cap.get("feedback_id", -1)) != feedback_id or time.time() > float(cap.get("expires_at", 0)):
                await self.control_bot.send_message("⚠️ انتهت مهلة النص الملتقط — اضغط «✏️ تصحيح وتعليم» مرة أخرى.", chat_id=chat_id)
                return
            await self._regenerate_with_instruction(chat_id, feedback_id, str(cap["text"]))
            return

        if action == "edit_cap_raw":
            cap = self._pending_captured_edit.pop(int(chat_id), None)
            if not cap or int(cap.get("feedback_id", -1)) != feedback_id or time.time() > float(cap.get("expires_at", 0)):
                await self.control_bot.send_message("⚠️ انتهت مهلة النص الملتقط — اضغط «✏️ تصحيح وتعليم» مرة أخرى.", chat_id=chat_id)
                return
            await self._handle_bot_edit_text(feedback_id, str(cap["text"]), chat_id=chat_id)
            return

        if action == "rule_undo" and len(parts) >= 3:
            undo_key = parts[2]
            payload = self._rule_undo_map.pop(undo_key, None)
            if payload is None and self.redis_conn is not None:
                try:
                    raw_u = self.redis_conn.get(f"copilot:rule_undo:{undo_key}")
                    if raw_u:
                        payload = json.loads(raw_u)
                        self.redis_conn.delete(f"copilot:rule_undo:{undo_key}")
                except Exception:
                    payload = None
            if not payload:
                await self.control_bot.send_message("⚠️ لا توجد قاعدة متاحة للتراجع (أو انتهت صلاحية الزر).", chat_id=chat_id)
                return
            new_rid = int(payload.get("new_rule_id") or 0)
            react_ids = [int(x) for x in (payload.get("reactivate_ids") or []) if int(x) > 0]
            if new_rid and hasattr(self.learner, "deactivate_instructions"):
                self.learner.deactivate_instructions([new_rid], reason="owner_undo")
            restored = self.learner.reactivate_instructions(react_ids) if (react_ids and hasattr(self.learner, "reactivate_instructions")) else []
            msg_parts = ["↩️ <b>تم التراجع عن التحديث بنجاح.</b>"]
            if new_rid:
                msg_parts.append(f"• تم إيقاف القاعدة #{new_rid}.")
            if restored:
                msg_parts.append(f"• تم إعادة تفعيل القواعد: {'، '.join(f'#{i}' for i in restored)}.")
            if bot_msg_id:
                await self.control_bot.edit_message_text(bot_msg_id, "\n".join(msg_parts), chat_id=chat_id)
            else:
                await self.control_bot.send_message("\n".join(msg_parts), chat_id=chat_id)
            return

        if action == "edit_inst":
            self.control_bot.set_chat_state(chat_id, {"mode": "edit_instruction", "feedback_id": feedback_id, "expires_at": time.time() + 300})
            await self.control_bot.send_message(
                "🧠 <b>اكتب توجيهك للـ Smart Coach الآن</b>\n"
                "<i>(مثال: بلاش نعرض تجربة مجانية دلوقتي وخليك في الباقات المدفوعة، أو اعتذر باحترافية بدون تبرير بظروف شخصية)</i>\n"
                "المدرب الذكي هيفهم كلامك ويحوّله لقاعدة نظيفة، ويوقف أي قاعدة قديمة متعارضة، ويعيد صياغة الرد بدون نسخ كلامك للعميل.",
                reply_markup={"inline_keyboard": [[{"text": "❌ إلغاء", "callback_data": "sc:cancel"}]]},
                chat_id=chat_id,
            )
            return

        if action == "edit_raw":
            self.control_bot.set_pending_edit(feedback_id, chat_id=chat_id)
            await self.control_bot.send_message(
                "✍️ اكتب الرد النهائي الصحيح الآن (هيتجدول للعميل ويتعلّم منه المساعد فوراً):",
                reply_markup={"inline_keyboard": [[{"text": "❌ إلغاء", "callback_data": "sc:cancel"}]]},
                chat_id=chat_id,
            )
            return

        if action == "reject":
            self.learner.resolve_card(feedback_id, decision="rejected")
            nb = self._unread_next_button(feedback_id, chat_id)
            kb = {"inline_keyboard": [[nb]]} if nb else None
            await self.control_bot.sync_card_messages(card_msgs, "❌ <i>تم رفض الاقتراحات.</i>", reply_markup=kb)
            return

        if action == "takeover":
            self.update_conversation(conv["id"], mode="paused_human")
            self.debouncer.cancel(conv["id"])
            self.learner.resolve_card(feedback_id, decision="takeover")
            nb = self._unread_next_button(feedback_id, chat_id)
            kb = {"inline_keyboard": [[nb]]} if nb else None
            await self.control_bot.sync_card_messages(card_msgs, "✋ <i>تم تحويل المحادثة للاستلام اليدوي.</i>", reply_markup=kb)
            return

        if action == "payok":
            self.update_conversation(conv["id"], stage="ADMIN_PENDING")
            await self.control_bot.broadcast_message(
                f"💰 تم تأكيد استلام الدفع للعميل <b>@{esc(conv.get('contact_username') or conv.get('telegram_user_id'))}</b> ← المرحلة الآن <code>ADMIN_PENDING</code>."
            )
            return

        if action == "closewon":
            self.update_conversation(conv["id"], stage="CLOSED_WON")
            await self.control_bot.broadcast_message(
                f"🏁 مبروك! تم إغلاق <b>@{esc(conv.get('contact_username') or conv.get('telegram_user_id'))}</b> كعميل حالي (<code>CLOSED_WON</code>)."
            )

    async def _handle_bot_edit_text(self, feedback_id: int, edited_text: str, chat_id: Optional[int] = None) -> None:
        card = self.learner.get_card(feedback_id)
        if not card:
            return
        conv = self.get_conversation_by_id(card["conversation_id"]) if card.get("conversation_id") else None
        if not conv:
            return
        pin_ov = self.control_bot.get_pin_override(feedback_id)
        should_pin = bool(pin_ov) if pin_ov is not None else False
        card_msgs = self._get_card_msgs(feedback_id, chat_id, card.get("control_bot_msg_id"))

        q_info = self.outbox.enqueue(
            conversation_id=conv["id"],
            feedback_id=feedback_id,
            telegram_user_id=conv.get("telegram_user_id"),
            contact_username=conv.get("contact_username"),
            message_text=edited_text,
            secondary_bubble=None,
            should_pin=should_pin,
            opt_action="NONE",
            was_edited=True,
        )
        self.learner.resolve_card(
            feedback_id, decision="edited", final_sent_text=edited_text, was_edited=True, did_pin=should_pin
        )
        # Closed-Loop Auto-Learning: embed owner edit with max weight=5.0
        try:
            trig_txt = str(card.get("trigger_message_text") or "").strip()
            if trig_txt:
                await self.style_memory.upsert_episode(
                    client_turn_context=trig_txt,
                    tamer_reply=edited_text,
                    intent_tag=str(card.get("detected_intent") or "GENERAL_NEGOTIATION"),
                    language=detect_language(trig_txt),
                    outcome="OWNER_GOLD",
                    outcome_weight=5.0,
                    source="owner_edit",
                )
        except Exception as exc:
            logger.debug(f"StyleMemory edit upsert skipped: {exc}")
        next_btn = self._unread_next_button(feedback_id, chat_id) or {"text": "⏭️ العميل التالي", "callback_data": "sc:inbox:next"}
        if q_info.get("staged"):
            edit_hdr = f"🎓🟡 <b>تم حفظ تصحيحك وتجهيزه لـ LIVE (#{q_info['queue_position']})</b>"
            c_lbl = "❌ حذف من التجهيز"
        else:
            eta_txt = format_eta(q_info["eta_seconds"])
            edit_hdr = f"🎓🗓️ <b>تم حفظ تصحيحك وجدولته (#{q_info['queue_position']} — خلال {eta_txt})</b> · 🟢 LIVE"
            c_lbl = "❌ إلغاء الجدولة"
        await self.control_bot.sync_card_messages(
            card_msgs,
            f"{edit_hdr}\n"
            f"<blockquote>{esc(edited_text, 300)}</blockquote>",
            reply_markup={"inline_keyboard": [
                [{"text": c_lbl, "callback_data": f"sc:q:cancel:{q_info['id']}"}, next_btn],
                [{"text": "🗓️ فتح الطابور", "callback_data": "sc:nav:queue"}],
            ]},
        )

    async def _handle_bot_command(self, cmd: str, arg: str, chat_id: Optional[int] = None) -> Optional[str]:
        target = chat_id or self.control_bot.owner_id
        if cmd in ("/start", "/home", "/menu"):
            text, inline_kb = self._build_home_payload()
            await self.control_bot.send_message(
                "👋 أهلاً بك يا تامر في لوحة تحكم <b>Sales Copilot</b>.",
                reply_markup=build_main_reply_keyboard(),
                chat_id=target,
            )
            await self.control_bot.send_message(text, reply_markup=inline_kb, chat_id=target)
            return None
        if cmd == "/unread":
            await self._show_section(target, "unread")
            return None
        if cmd == "/inbox":
            await self._show_section(target, "inbox")
            return None
        if cmd == "/queue":
            await self._show_section(target, "queue")
            return None
        if cmd == "/chats":
            await self._show_section(target, "chats")
            return None
        if cmd == "/learn":
            if arg and arg.strip():
                await self.study_manual_chat(target, arg.strip())
            else:
                await self._show_section(target, "learn")
            return None
        if cmd == "/test":
            await self._show_section(target, "test")
            return None
        if cmd == "/stats":
            await self._show_section(target, "stats")
            return None
        if cmd == "/settings":
            await self._show_section(target, "settings")
            return None
        if cmd == "/autopilot":
            ap = get_autopilot_status(self.redis_conn)
            if ap["active"]:
                msg = (
                    f"🤖 <b>الأوتوبيلوت الآمن نشط</b>\n"
                    f"• المتبقي بالتجربة: <b>{format_remaining_ar(ap['remaining_sec'])}</b>\n"
                    f"• المرسل اليوم: <b>{ap['sent_today']}/{ap['daily_cap']}</b>\n"
                    "• النطاق التلقائي: استفسارات روتينية فقط (0 تحذيرات)\n"
                    "• محجوز لموافقتك: الدفع، الشكاوى، الإحالات، أو &gt;6 ردود."
                )
                kb = {"inline_keyboard": [[{"text": "⏸️ إيقاف الأوتوبيلوت فوراً", "callback_data": "sc:autopilot:off"}]]}
            else:
                msg = "⚪ <b>الأوتوبيلوت متوقف حالياً</b> (كل الردود بموافقتك اليدوية)."
                kb = {"inline_keyboard": [[{"text": "🤖 تفعيل أوتوبيلوت آمن (7 أيام)", "callback_data": "sc:autopilot:on7"}]]}
            await self.control_bot.send_message(msg, reply_markup=kb, chat_id=target)
            return None
        if cmd == "/status":
            text, kb = self._build_home_payload()
            await self.control_bot.send_message(text, reply_markup=kb, chat_id=target)
            return None
        if cmd == "/reload_playbook":
            info = self.config_store.reload()
            return f"🔄 <b>تم تحديث القوالب والأسلوب!</b>\n{format_reload_info_ar(info)}"
        if cmd == "/distill":
            rep = self.learner.generate_distillation_report(limit=30)
            return f"<b>🧠 تقرير التحليل</b>\n<pre>{esc(rep, 3400)}</pre>"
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
            return f"✅ تم تنفيذ <code>{cmd}</code> على <b>@{esc(uname)}</b>"
        if cmd == "/enroll" and arg:
            uname = arg.strip().lstrip("@")
            conn = self._conn()
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO lead_conversations (contact_username, stage, mode) VALUES (%s, 'POST_OFFER', 'copilot') ON CONFLICT DO NOTHING;",
                    (uname,),
                )
                conn.commit()
            return f"✅ تم إضافة <b>@{esc(uname)}</b> لنطاق المساعد."
        text, kb = self._build_home_payload()
        await self.control_bot.send_message(text, reply_markup=kb, chat_id=target)
        return None
