"""
app/sales_copilot/unread_scanner.py
Strictly read-only Unread / Unreplied Business Chat Scanner.
- Scans ALL non-archived dialogs cleanly via iter_dialogs(archived=False) (never truncated at 200!).
- Default filter_mode='non_contacts' matches Tamer's exact Non-Contacts (~73) unread folder while
  100% EXCLUDING personal saved Contacts (unless explicitly in campaign_logs/lead_conversations),
  bots, self, deleted accounts, and Telegram service notifications (777000).
- filter_mode='campaign_only' limits strictly to verified campaign_logs/lead_conversations leads.
- NEVER marks messages read, NEVER calls GetHistory during list scanning (0 LLM tokens!).
- Fetches strictly last 5 messages + pinned message lazily when Tamer opens 1 specific lead.
"""

import asyncio
import datetime
import logging
from typing import Any, Dict, List, Optional, Set, Tuple
from psycopg2.extras import RealDictCursor

logger = logging.getLogger(__name__)


class TelegramTemporaryError(RuntimeError):
    """Raised when Telegram transiently fails GetDialogsRequest (e.g. RpcCallFailError / Telethon ValueError)."""


def is_transient_telegram_error(exc: Exception) -> bool:
    """Detect transient Telegram RPC failures including Telethon's raw ValueError('Request was unsuccessful ...')."""
    cls_name = exc.__class__.__name__.lower()
    msg = str(exc or "").lower()
    if any(k in cls_name for k in ("rpccallfail", "servererror", "timedout", "floodwait")):
        return True
    if isinstance(exc, ValueError) and "request was unsuccessful" in msg:
        return True
    if "telegram is having internal issues" in msg:
        return True
    return False


def classify_dialog_turn_mode(
    is_last_outbound: bool,
    msg_dt: Any = None,
    followup_count: int = 0,
    now_utc: Optional[datetime.datetime] = None,
) -> Tuple[str, float]:
    """
    True chronological awareness across Outreach + Copilot:
      - Client spoke last -> ('reply_to_client', 0.0)
      - Tamer/Outreach spoke last < 24h ago -> ('waiting_client_reply', hours)
      - Tamer/Outreach spoke last >= 24h ago & followup_count < 2 -> ('outbound_followup_nudge', hours)
      - Already nudged >= 2 times -> ('followup_capped', hours)
    """
    if not is_last_outbound:
        return "reply_to_client", 0.0
    now = now_utc or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    if now.tzinfo is not None:
        now = now.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    dt = None
    if isinstance(msg_dt, datetime.datetime):
        dt = msg_dt.astimezone(datetime.timezone.utc).replace(tzinfo=None) if msg_dt.tzinfo else msg_dt
    elif isinstance(msg_dt, str) and msg_dt.strip():
        try:
            parsed = datetime.datetime.fromisoformat(msg_dt.strip().replace("Z", "+00:00"))
            dt = parsed.astimezone(datetime.timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed
        except Exception:
            dt = None
    if dt is None:
        return "waiting_client_reply", 0.0
    hours = max(0.0, (now - dt).total_seconds() / 3600.0)
    if hours < 24.0:
        return "waiting_client_reply", round(hours, 1)
    if int(followup_count or 0) < 2:
        return "outbound_followup_nudge", round(hours, 1)
    return "followup_capped", round(hours, 1)


def _col(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (TypeError, KeyError, IndexError):
        return default


def compute_lead_value_rank(
    priority: Optional[str],
    tier: Optional[str],
    has_lead_record: bool,
) -> int:
    """Sort order: 0=P0/Tier_A, 1=P1/Tier_B, 2=P2/Tier_C, 3=Unknown, 4=P3/P4/Tier_D."""
    p = str(priority or "").upper().strip()
    t = str(tier or "").upper().strip()
    if p == "P0" or t == "TIER_A":
        return 0
    if p == "P1" or t == "TIER_B":
        return 1
    if p == "P2" or t == "TIER_C":
        return 2
    if not has_lead_record:
        return 3
    return 4


def compute_closing_goal(
    priority: Optional[str],
    tier: Optional[str],
    member_count: int = 0,
) -> str:
    p = str(priority or "").upper().strip()
    t = str(tier or "").upper().strip()
    subs = int(member_count or 0)
    if p == "P0" or t == "TIER_A" or subs >= 2000:
        return "Paid Deal First (Admin + Package)"
    if p == "P1" or t == "TIER_B" or subs >= 500:
        return "Paid Starter / Exchange"
    return "Prepaid Only"


def _focus_label_from_meta(meta: Optional[Dict[str, Any]]) -> str:
    if not meta:
        return "Forex"
    parts: List[str] = []
    if meta.get("vip"):
        parts.append("VIP")
    if meta.get("account_management"):
        parts.append("Mgmt")
    if meta.get("gold_score") and int(meta.get("gold_score") or 0) >= 40:
        parts.append("Gold")
    if meta.get("subscription"):
        parts.append("Subs")
    return "/".join(parts[:3]) if parts else "Forex"


def build_lead_intel_badge(meta: Optional[Dict[str, Any]], audit: Optional[Dict[str, Any]] = None) -> str:
    """Strictly anonymized top-of-card badge (NO raw username/URL)."""
    m = meta or {}
    a = audit or {}
    prio = str(m.get("outreach_priority") or m.get("priority") or a.get("priority") or "UNK").upper()
    tier = str(m.get("tier") or "Unclassified")
    subs = int(a.get("subscribers") or m.get("member_count") or 0)
    avg_v = int(round(float(a.get("avg_views_last_10") or (subs * 0.14 if subs else 0))))
    focus = _focus_label_from_meta(m)
    goal = compute_closing_goal(prio, tier, subs)
    return f"[{prio} | {tier} | ~{subs:,} subs | ~{avg_v:,} avg views | Focus: {focus}] · 🎯 {goal}"


class UnreadLeadScanner:
    def __init__(self):
        self.last_scan_skipped_waiting: int = 0

    def query_db_followup_queue(self, db_conn, limit: int = 30) -> List[Dict[str, Any]]:
        """
        Solve the Read-Chat Follow-Up Blind Spot:
        Query pitched chats directly from Postgres where Tamer/Outreach sent the last message
        >= 24h ago (even if already marked read on Telegram!), followup_count < 2, and not rejected/won.
        """
        if db_conn is None:
            return []
        try:
            with db_conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT lc.id AS conv_id, lc.lead_id, lc.campaign_log_id,
                           lc.telegram_user_id, lc.contact_username, lc.stage,
                           lc.last_outbound_at, COALESCE(lc.followup_count, 0) AS followup_count,
                           l.channel_username, l.member_count, l.tier,
                           l.outreach_priority, l.outreach_priority_score,
                           l.vip, l.account_management, l.subscription, l.gold_score,
                           EXTRACT(EPOCH FROM (NOW() - lc.last_outbound_at)) / 3600.0 AS hours_since_out
                    FROM lead_conversations lc
                    LEFT JOIN leads l ON l.id = COALESCE(lc.lead_id, lc.inherited_lead_id)
                    WHERE (
                        COALESCE(lc.last_outbound_message_id, 0) > COALESCE(lc.last_inbound_message_id, 0)
                        OR (lc.last_outbound_message_id IS NULL AND lc.last_message_sender = 'outbound')
                    )
                      AND lc.last_outbound_at IS NOT NULL
                      AND lc.last_outbound_at <= NOW() - INTERVAL '24 hours'
                      AND COALESCE(lc.followup_count, 0) < 2
                      AND UPPER(COALESCE(lc.stage, '')) NOT IN (
                          'REJECTED', 'DECLINED', 'DO_NOT_CONTACT',
                          'CLOSED_WON', 'CLOSED_PAID', 'ADMIN_GRANTED', 'REFERRED_TO_OWNER'
                      )
                    ORDER BY lc.last_outbound_at ASC
                    LIMIT %s;
                    """,
                    (int(limit),),
                )
                rows = [dict(r) for r in cur.fetchall()]
        except Exception as exc:
            logger.debug(f"UnreadLeadScanner.query_db_followup_queue error: {exc}")
            return []

        results: List[Dict[str, Any]] = []
        for r in rows:
            prio = str(r.get("outreach_priority") or "").upper()
            tier = str(r.get("tier") or "")
            m_cnt = int(r.get("member_count") or 0)
            hrs = round(float(r.get("hours_since_out") or 24.0), 1)
            v_rank = compute_lead_value_rank(prio, tier, has_lead_record=bool(r.get("lead_id")))
            goal = compute_closing_goal(prio, tier, m_cnt)
            results.append({
                "conv_id": int(r["conv_id"]),
                "telegram_user_id": int(r.get("telegram_user_id") or 0),
                "username": str(r.get("contact_username") or "").strip().lstrip("@"),
                "display_name": str(r.get("contact_username") or r.get("telegram_user_id") or ""),
                "unread_count": 0,
                "last_msg_preview": f"آخر عرض منذ {int(hrs)} ساعة بدون رد",
                "last_msg_ts": str(r.get("last_outbound_at") or ""),
                "last_msg_epoch": 0.0,
                "source_tag": "campaign",
                "lead_id": str(r.get("lead_id")) if r.get("lead_id") else None,
                "campaign_log_id": str(r.get("campaign_log_id")) if r.get("campaign_log_id") else None,
                "channel_username": str(r.get("channel_username") or ""),
                "priority": prio or "UNK",
                "tier": tier or "Unknown",
                "member_count": m_cnt,
                "value_rank": v_rank,
                "focus_tags": _focus_label_from_meta(r),
                "closing_goal": goal,
                "lead_badge": build_lead_intel_badge(r),
                "turn_mode": "outbound_followup_nudge",
                "hours_since_last_outbound": hrs,
                "last_msg_sender": "outbound",
            })
        results.sort(key=lambda x: (int(x.get("value_rank", 3)), -float(x.get("hours_since_last_outbound") or 0.0)))
        return results

    def load_eligible_leads_map(
        self,
        db_conn,
    ) -> Tuple[Dict[int, Dict[str, Any]], Dict[str, Dict[str, Any]], Set[int]]:
        """
        Return (by_tg_id, by_username_lower, excluded_ids).
        Enriches campaign leads AND discovered leads with priority/tier/member_count/focus.
        """
        by_id: Dict[int, Dict[str, Any]] = {}
        by_user: Dict[str, Dict[str, Any]] = {}
        excluded_ids: Set[int] = set()
        if db_conn is None:
            return by_id, by_user, excluded_ids

        with db_conn.cursor(cursor_factory=RealDictCursor) as cur:
            # 1. Verified post-Message #2 campaign leads (enriched from leads)
            cur.execute(
                """
                SELECT cl.id AS campaign_log_id, cl.lead_id, cl.telegram_user_id,
                       l.contact_username, l.channel_username,
                       l.member_count, l.tier, l.outreach_priority, l.outreach_priority_score,
                       l.vip, l.account_management, l.subscription, l.gold_score
                FROM campaign_logs cl
                JOIN leads l ON cl.lead_id = l.id
                WHERE cl.status = 'sent'
                  AND cl.auto_reply_sent = TRUE;
                """
            )
            for r in cur.fetchall():
                d = dict(r)
                d["is_campaign"] = True
                tg_id = _col(d, "telegram_user_id")
                uname = str(_col(d, "contact_username") or "").strip().lstrip("@").lower()
                if tg_id:
                    by_id[int(tg_id)] = d
                if uname:
                    by_user[uname] = d

            # 2. Existing lead_conversations (includes /enroll + terminal exclusions)
            cur.execute(
                """
                SELECT lc.id AS conv_id, lc.lead_id, lc.telegram_user_id,
                       lc.contact_username, lc.stage, lc.mode,
                       COALESCE(lc.followup_count, 0) AS followup_count,
                       l.channel_username, l.member_count, l.tier,
                       l.outreach_priority, l.outreach_priority_score,
                       l.vip, l.account_management, l.subscription, l.gold_score
                FROM lead_conversations lc
                LEFT JOIN leads l ON l.id = COALESCE(lc.lead_id, lc.inherited_lead_id);
                """
            )
            for r in cur.fetchall():
                d = dict(r)
                d["is_campaign"] = True
                tg_id = _col(d, "telegram_user_id")
                uname = str(_col(d, "contact_username") or "").strip().lstrip("@").lower()
                stage = str(_col(d, "stage") or "").upper()
                if stage in ("CLOSED_WON", "DECLINED", "ADMIN_GRANTED", "REFERRED_TO_OWNER"):
                    if tg_id:
                        excluded_ids.add(int(tg_id))
                    if uname:
                        by_user.pop(uname, None)
                    continue
                if tg_id:
                    by_id.setdefault(int(tg_id), d)
                if uname:
                    by_user.setdefault(uname, d)

            # 3. Direct leads enrichment for non-contact dialogs matched by contact_username
            try:
                cur.execute(
                    """
                    SELECT id AS lead_id, contact_username, channel_username,
                           member_count, tier, outreach_priority, outreach_priority_score,
                           vip, account_management, subscription, gold_score
                    FROM leads
                    WHERE status != 'rejected'
                      AND contact_username IS NOT NULL
                      AND contact_username != ''
                    ORDER BY COALESCE(outreach_priority_score, 0) DESC;
                    """
                )
                for r in cur.fetchall():
                    d = dict(r)
                    d["is_campaign"] = False
                    uname = str(_col(d, "contact_username") or "").strip().lstrip("@").lower()
                    if uname and uname not in by_user:
                        by_user[uname] = d
            except Exception:
                pass

            # 4. Skip leads that already have a queued outgoing message
            try:
                cur.execute(
                    """
                    SELECT telegram_user_id, LOWER(contact_username) AS uname
                    FROM copilot_scheduled_sends
                    WHERE status IN ('queued', 'staged_dry_run');
                    """
                )
                for r in cur.fetchall():
                    tg_id = _col(r, "telegram_user_id")
                    uname = str(_col(r, "uname") or "").strip().lstrip("@").lower()
                    if tg_id:
                        excluded_ids.add(int(tg_id))
                    if uname:
                        by_user.pop(uname, None)
            except Exception:
                pass

        return by_id, by_user, excluded_ids

    async def scan_unread_leads(
        self,
        user_client,
        db_conn,
        filter_mode: str = "non_contacts",
        limit_dialogs: Optional[int] = None,
        redis_conn=None,
    ) -> List[Dict[str, Any]]:
        """
        Scan non-archived dialogs read-only (0 LLM tokens).
        - filter_mode='non_contacts': ALL unread private Non-Contacts + unread/unreplied campaign leads
          (100% excludes personal saved Contacts unless they are campaign leads!).
        - filter_mode='campaign_only': ONLY verified campaign_logs/lead_conversations leads.
        """
        if not user_client or db_conn is None:
            return []

        from app.sales_copilot.dispatch_queue import is_method_floodwait_active, record_method_floodwait
        fw_act, fw_rem = is_method_floodwait_active(redis_conn, "get_dialogs")
        if fw_act:
            raise TelegramTemporaryError(
                f"تهدئة مؤقتة لـ GetDialogs ({fw_rem} ث) — جرّب بعد قليل."
            )

        by_id, by_user, excluded_ids = self.load_eligible_leads_map(db_conn)
        if filter_mode == "campaign_only" and not by_id and not by_user:
            return []

        # Use iter_dialogs(archived=False) when available (real Telethon paginates ALL dialogs!).
        # Fallback to get_dialogs() for simple unit test fakes.
        # Guard against transient Telethon ValueError('Request was unsuccessful N time(s)') / FloodWaitError.
        dialogs: List[Any] = []
        last_tg_err: Optional[Exception] = None
        for attempt in range(2):
            dialogs = []
            try:
                if hasattr(user_client, "iter_dialogs"):
                    try:
                        async for dlg in user_client.iter_dialogs(limit=limit_dialogs, archived=False):
                            dialogs.append(dlg)
                    except TypeError:
                        dialogs = []
                        async for dlg in user_client.iter_dialogs(limit=limit_dialogs):
                            dialogs.append(dlg)
                else:
                    dialogs = await user_client.get_dialogs(limit=limit_dialogs or 500)
                last_tg_err = None
                break
            except Exception as exc:
                if exc.__class__.__name__ == "FloodWaitError" or hasattr(exc, "seconds"):
                    record_method_floodwait(redis_conn, "get_dialogs", int(getattr(exc, "seconds", 60) or 60))
                    raise TelegramTemporaryError(
                        f"تيليجرام فرض تهدئة على GetDialogs ({getattr(exc, 'seconds', 60)} ث)."
                    ) from exc
                if not is_transient_telegram_error(exc):
                    raise
                last_tg_err = exc
                logger.warning(
                    f"UnreadLeadScanner: transient Telegram error on GetDialogs "
                    f"(attempt {attempt + 1}/2): {type(exc).__name__}: {exc}"
                )
                if attempt == 0:
                    await asyncio.sleep(2.0)
        if last_tg_err is not None:
            raise TelegramTemporaryError(
                "تيليجرام يواجه بطئاً مؤقتاً الآن (GetDialogsRequest). جرّب إعادة الفحص بعد ثوانٍ."
            ) from last_tg_err

        results: List[Dict[str, Any]] = []
        seen_ids: Set[int] = set()
        skipped_waiting = 0

        for dlg in dialogs or []:
            if not getattr(dlg, "is_user", False):
                continue
            entity = getattr(dlg, "entity", None)
            if not entity:
                continue
            if getattr(entity, "bot", False) or getattr(entity, "is_self", False) or getattr(entity, "deleted", False):
                continue

            tg_id = int(getattr(entity, "id", 0) or 0)
            if not tg_id or tg_id == 777000 or tg_id in seen_ids or tg_id in excluded_ids:
                continue

            uname = str(getattr(entity, "username", "") or "").strip().lstrip("@").lower()
            meta = by_id.get(tg_id) or (by_user.get(uname) if uname else None)
            is_campaign_lead = meta is not None
            is_saved_contact = bool(getattr(entity, "contact", False))

            unread_cnt = int(getattr(dlg, "unread_count", 0) or 0)
            top_msg = getattr(dlg, "message", None)
            is_last_outbound = bool(top_msg is not None and getattr(top_msg, "out", False))
            is_incoming_last = top_msg is not None and not is_last_outbound
            dt = getattr(top_msg, "date", None)
            f_cnt = int(meta.get("followup_count") or 0) if meta else 0
            turn_mode, hours_since = classify_dialog_turn_mode(is_last_outbound, dt, followup_count=f_cnt)

            # Never double-text someone whose outbound offer was sent <24h ago or already nudged twice
            if is_last_outbound and turn_mode in ("waiting_client_reply", "followup_capped"):
                if turn_mode == "waiting_client_reply" and (unread_cnt > 0 or is_campaign_lead):
                    skipped_waiting += 1
                continue

            if filter_mode == "campaign_only":
                if not is_campaign_lead:
                    continue
                if unread_cnt <= 0 and not is_incoming_last and turn_mode != "outbound_followup_nudge":
                    continue
            else:
                # non_contacts default: NEVER touch saved personal Contacts unless they are a campaign lead!
                if is_saved_contact and not is_campaign_lead:
                    continue
                # Include ALL truly unread Non-Contacts OR campaign leads waiting for reply OR >=24h follow-up nudge
                if unread_cnt <= 0 and not (is_campaign_lead and (is_incoming_last or turn_mode == "outbound_followup_nudge")):
                    continue

            preview = str(getattr(top_msg, "message", "") or "").strip().replace("\n", " ")[:90]
            if not preview and getattr(top_msg, "voice", None):
                preview = "🎙️ رسالة صوتية"
            elif not preview and getattr(top_msg, "photo", None):
                preview = "📷 صورة"

            ts_iso = dt.isoformat() if dt is not None and hasattr(dt, "isoformat") else ""
            ts_epoch = float(dt.timestamp()) if dt is not None and hasattr(dt, "timestamp") else 0.0

            display_name = " ".join(
                p for p in [getattr(entity, "first_name", "") or "", getattr(entity, "last_name", "") or ""] if p
            ).strip()

            seen_ids.add(tg_id)
            prio = str(meta.get("outreach_priority") or "").upper() if meta else ""
            tier = str(meta.get("tier") or "") if meta else ""
            m_cnt = int(meta.get("member_count") or 0) if meta else 0
            v_rank = compute_lead_value_rank(prio, tier, has_lead_record=meta is not None)
            goal = compute_closing_goal(prio, tier, m_cnt)
            results.append({
                "telegram_user_id": tg_id,
                "username": getattr(entity, "username", "") or (meta.get("contact_username") if meta else "") or "",
                "display_name": display_name or (meta.get("contact_username") if meta else "") or str(tg_id),
                "unread_count": unread_cnt,
                "last_msg_preview": preview or "(رسالة غير نصية)",
                "last_msg_ts": ts_iso,
                "last_msg_epoch": ts_epoch,
                "source_tag": "campaign" if (meta and meta.get("is_campaign", True)) else "non_contact",
                "lead_id": str(meta.get("lead_id")) if meta and meta.get("lead_id") else None,
                "campaign_log_id": str(meta.get("campaign_log_id")) if meta and meta.get("campaign_log_id") else None,
                "channel_username": (meta.get("channel_username") if meta else "") or "",
                "priority": prio or "UNK",
                "tier": tier or "Unknown",
                "member_count": m_cnt,
                "value_rank": v_rank,
                "focus_tags": _focus_label_from_meta(meta),
                "closing_goal": goal,
                "lead_badge": build_lead_intel_badge(meta),
                "turn_mode": turn_mode,
                "hours_since_last_outbound": hours_since,
                "last_msg_sender": "outbound" if is_last_outbound else "inbound",
            })

        # Sort strictly by Lead Value First (P0/Tier_A -> P1/Tier_B -> P2/Tier_C -> Unknown -> Tier_D),
        # then unread status, then newest message within each bucket!
        results.sort(
            key=lambda r: (
                int(r.get("value_rank", 3)),
                0 if int(r.get("unread_count") or 0) > 0 else 1,
                -float(r.get("last_msg_epoch") or 0.0),
            )
        )
        self.last_scan_skipped_waiting = skipped_waiting
        return results

    async def fetch_single_lead_context(
        self,
        user_client,
        telegram_user_id: int,
        username: str = "",
        transcriber=None,
        redis_conn=None,
    ) -> Dict[str, Any]:
        """Lazily fetch full recent context (up to 60 msgs + pinned) for ONE lead, preferring user_id over username."""
        from app.sales_copilot.dispatch_queue import is_method_floodwait_active, record_method_floodwait
        peer = None
        if telegram_user_id:
            try:
                peer = await user_client.get_input_entity(int(telegram_user_id))
            except Exception:
                peer = None
        if peer is None and username:
            fw_act, _ = is_method_floodwait_active(redis_conn, "resolve_username")
            if not fw_act:
                try:
                    peer = await user_client.get_input_entity(username.strip().lstrip("@"))
                except Exception as exc:
                    if exc.__class__.__name__ == "FloodWaitError" or hasattr(exc, "seconds"):
                        record_method_floodwait(redis_conn, "resolve_username", int(getattr(exc, "seconds", 60) or 60))
                    peer = None
        if peer is None:
            raise ValueError("تعذر الوصول لحساب العميل في تيليجرام (قد تكون تهدئة ResolveUsername نشطة).")

        pinned_id = None
        pinned_text = None
        try:
            from telethon.tl.types import InputMessagesFilterPinned

            pmsgs = await user_client.get_messages(peer, limit=1, filter=InputMessagesFilterPinned)
            if pmsgs:
                pinned_id = getattr(pmsgs[0], "id", None)
                pinned_text = (getattr(pmsgs[0], "message", "") or "").strip()[:400] or None
        except Exception:
            pass

        hist = await user_client.get_messages(peer, limit=60)
        raw_msgs: List[Dict[str, Any]] = []
        latest_lead_text = ""
        latest_msg_type = "text"

        for m in reversed(list(hist or [])):
            is_out = bool(getattr(m, "out", False))
            actor = "Tamer" if is_out else "Client"
            txt = (getattr(m, "message", "") or "").strip()
            mtype = "text"
            if getattr(m, "voice", None):
                mtype = "voice"
                if not is_out and transcriber is not None:
                    try:
                        t_val, _ = await transcriber.transcribe(user_client, m)
                        txt = f"[{actor} sent a voice note: {t_val}]" if t_val else f"[{actor} sent a voice note]"
                    except Exception:
                        txt = f"[{actor} sent a voice note]"
                else:
                    txt = f"[{actor} sent a voice note: {txt}]" if txt else f"[{actor} sent a voice note]"
            elif getattr(m, "photo", None):
                mtype = "photo"
                txt = f"[{actor} sent an image/screenshot]" + (f" {txt}" if txt else "")
            elif getattr(m, "sticker", None):
                mtype = "sticker"
                txt = f"[{actor} sent a sticker]"
            elif getattr(m, "media", None) and not txt:
                mtype = "media"
                txt = f"[{actor} sent a media file]"

            if not txt:
                continue
            raw_msgs.append({
                "sender_role": "tamer_human" if is_out else "lead",
                "content_text": txt,
                "message_type": mtype,
                "telegram_msg_id": getattr(m, "id", None),
                "created_at": getattr(m, "date", None),
            })
            if not is_out:
                latest_lead_text = txt
                latest_msg_type = mtype

        # Turn-based memory: merge consecutive bursts into up to 50 unified turns (preserving full context)
        turns: List[Dict[str, Any]] = []
        for rm in raw_msgs:
            norm = "lead" if rm["sender_role"] == "lead" else "tamer"
            if turns and turns[-1]["_norm"] == norm:
                turns[-1]["content_text"] += "\n" + rm["content_text"]
                turns[-1]["bubble_count"] += 1
            else:
                turns.append({
                    "_norm": norm,
                    "sender_role": rm["sender_role"],
                    "content_text": rm["content_text"],
                    "message_type": rm["message_type"],
                    "created_at": rm.get("created_at"),
                    "bubble_count": 1,
                })
        msgs = [{k: v for k, v in t.items() if k != "_norm"} for t in turns[-50:]]
        true_last = raw_msgs[-1] if raw_msgs else None
        is_last_out = bool(true_last and true_last.get("sender_role") != "lead")
        t_mode, hrs_since = classify_dialog_turn_mode(
            is_last_out,
            true_last.get("created_at") if true_last else None,
        )

        return {
            "peer": peer,
            "pinned_id": pinned_id,
            "pinned_text": pinned_text,
            "raw_messages": raw_msgs,
            "messages": msgs,
            "latest_lead_text": latest_lead_text or (msgs[-1]["content_text"] if msgs else ""),
            "latest_msg_type": latest_msg_type,
            "last_msg_sender_role": (true_last.get("sender_role") if true_last else "lead"),
            "last_msg_text": (true_last.get("content_text") if true_last else ""),
            "last_msg_created_at": (true_last.get("created_at") if true_last else None),
            "turn_mode": t_mode,
            "hours_since_last_outbound": hrs_since,
        }
