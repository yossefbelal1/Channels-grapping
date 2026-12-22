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

import logging
from typing import Any, Dict, List, Optional, Set, Tuple
from psycopg2.extras import RealDictCursor

logger = logging.getLogger(__name__)


def _col(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (TypeError, KeyError, IndexError):
        return default


class UnreadLeadScanner:
    def load_eligible_leads_map(
        self,
        db_conn,
    ) -> Tuple[Dict[int, Dict[str, Any]], Dict[str, Dict[str, Any]], Set[int]]:
        """
        Return (by_tg_id, by_username_lower, excluded_ids).
        Excludes CLOSED_WON, DECLINED, and chats with already-queued scheduled sends.
        """
        by_id: Dict[int, Dict[str, Any]] = {}
        by_user: Dict[str, Dict[str, Any]] = {}
        excluded_ids: Set[int] = set()
        if db_conn is None:
            return by_id, by_user, excluded_ids

        with db_conn.cursor(cursor_factory=RealDictCursor) as cur:
            # 1. Verified post-Message #2 campaign leads
            cur.execute(
                """
                SELECT cl.id AS campaign_log_id, cl.lead_id, cl.telegram_user_id,
                       l.contact_username, l.channel_username
                FROM campaign_logs cl
                JOIN leads l ON cl.lead_id = l.id
                WHERE cl.status = 'sent'
                  AND cl.auto_reply_sent = TRUE;
                """
            )
            for r in cur.fetchall():
                d = dict(r)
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
                       lc.contact_username, lc.stage, lc.mode, l.channel_username
                FROM lead_conversations lc
                LEFT JOIN leads l ON l.id = lc.lead_id;
                """
            )
            for r in cur.fetchall():
                d = dict(r)
                tg_id = _col(d, "telegram_user_id")
                uname = str(_col(d, "contact_username") or "").strip().lstrip("@").lower()
                stage = str(_col(d, "stage") or "").upper()
                if stage in ("CLOSED_WON", "DECLINED"):
                    if tg_id:
                        excluded_ids.add(int(tg_id))
                    if uname:
                        by_user.pop(uname, None)
                    continue
                if tg_id:
                    by_id.setdefault(int(tg_id), d)
                if uname:
                    by_user.setdefault(uname, d)

            # 3. Skip leads that already have a queued outgoing message
            try:
                cur.execute(
                    """
                    SELECT telegram_user_id, LOWER(contact_username) AS uname
                    FROM copilot_scheduled_sends
                    WHERE status = 'queued';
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
    ) -> List[Dict[str, Any]]:
        """
        Scan non-archived dialogs read-only (0 LLM tokens).
        - filter_mode='non_contacts': ALL unread private Non-Contacts + unread/unreplied campaign leads
          (100% excludes personal saved Contacts unless they are campaign leads!).
        - filter_mode='campaign_only': ONLY verified campaign_logs/lead_conversations leads.
        """
        if not user_client or db_conn is None:
            return []

        by_id, by_user, excluded_ids = self.load_eligible_leads_map(db_conn)
        if filter_mode == "campaign_only" and not by_id and not by_user:
            return []

        # Use iter_dialogs(archived=False) when available (real Telethon paginates ALL dialogs!).
        # Fallback to get_dialogs() for simple unit test fakes.
        dialogs: List[Any] = []
        if hasattr(user_client, "iter_dialogs"):
            try:
                async for dlg in user_client.iter_dialogs(limit=limit_dialogs, archived=False):
                    dialogs.append(dlg)
            except TypeError:
                async for dlg in user_client.iter_dialogs(limit=limit_dialogs):
                    dialogs.append(dlg)
        else:
            dialogs = await user_client.get_dialogs(limit=limit_dialogs or 500)

        results: List[Dict[str, Any]] = []
        seen_ids: Set[int] = set()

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
            is_incoming_last = top_msg is not None and not getattr(top_msg, "out", False)

            if filter_mode == "campaign_only":
                if not is_campaign_lead:
                    continue
                if unread_cnt <= 0 and not is_incoming_last:
                    continue
            else:
                # non_contacts default: NEVER touch saved personal Contacts unless they are a campaign lead!
                if is_saved_contact and not is_campaign_lead:
                    continue
                # Include ALL truly unread Non-Contacts OR campaign leads waiting for reply
                if unread_cnt <= 0 and not (is_campaign_lead and is_incoming_last):
                    continue

            preview = str(getattr(top_msg, "message", "") or "").strip().replace("\n", " ")[:90]
            if not preview and getattr(top_msg, "voice", None):
                preview = "🎙️ رسالة صوتية"
            elif not preview and getattr(top_msg, "photo", None):
                preview = "📷 صورة"

            dt = getattr(top_msg, "date", None)
            ts_iso = dt.isoformat() if dt is not None and hasattr(dt, "isoformat") else ""
            ts_epoch = float(dt.timestamp()) if dt is not None and hasattr(dt, "timestamp") else 0.0

            display_name = " ".join(
                p for p in [getattr(entity, "first_name", "") or "", getattr(entity, "last_name", "") or ""] if p
            ).strip()

            seen_ids.add(tg_id)
            results.append({
                "telegram_user_id": tg_id,
                "username": getattr(entity, "username", "") or (meta.get("contact_username") if meta else "") or "",
                "display_name": display_name or (meta.get("contact_username") if meta else "") or str(tg_id),
                "unread_count": unread_cnt,
                "last_msg_preview": preview or "(رسالة غير نصية)",
                "last_msg_ts": ts_iso,
                "last_msg_epoch": ts_epoch,
                "source_tag": "campaign" if is_campaign_lead else "non_contact",
                "lead_id": str(meta.get("lead_id")) if meta and meta.get("lead_id") else None,
                "campaign_log_id": str(meta.get("campaign_log_id")) if meta and meta.get("campaign_log_id") else None,
                "channel_username": (meta.get("channel_username") if meta else "") or "",
            })

        # Sort newest truly-unread chats first!
        results.sort(key=lambda r: (1 if int(r.get("unread_count") or 0) > 0 else 0, float(r.get("last_msg_epoch") or 0.0)), reverse=True)
        return results

    async def fetch_single_lead_context(
        self,
        user_client,
        telegram_user_id: int,
        username: str = "",
        transcriber=None,
    ) -> Dict[str, Any]:
        """Lazily fetch strictly last 5 messages + pinned message for ONE lead (read-only)."""
        peer = None
        if telegram_user_id:
            try:
                peer = await user_client.get_input_entity(int(telegram_user_id))
            except Exception:
                peer = None
        if peer is None and username:
            peer = await user_client.get_input_entity(username.strip().lstrip("@"))
        if peer is None:
            raise ValueError("تعذر الوصول لحساب العميل في تيليجرام.")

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

        hist = await user_client.get_messages(peer, limit=20)
        raw_msgs: List[Dict[str, Any]] = []
        latest_lead_text = ""
        latest_msg_type = "text"

        for m in reversed(list(hist or [])):
            is_out = bool(getattr(m, "out", False))
            txt = (getattr(m, "message", "") or "").strip()
            mtype = "text"
            if getattr(m, "voice", None):
                mtype = "voice"
                if not is_out and transcriber is not None:
                    try:
                        txt, _ = await transcriber.transcribe(user_client, m)
                    except Exception:
                        txt = "[رسالة صوتية]"
                elif not txt:
                    txt = "[رسالة صوتية]"
            elif getattr(m, "photo", None):
                mtype = "photo"
                if not txt:
                    txt = "[صورة/إيصال]"

            if not txt:
                continue
            raw_msgs.append({
                "sender_role": "tamer_human" if is_out else "lead",
                "content_text": txt,
                "message_type": mtype,
                "telegram_msg_id": getattr(m, "id", None),
            })
            if not is_out:
                latest_lead_text = txt
                latest_msg_type = mtype

        # Turn-based memory: merge consecutive bursts into last 5 unified turns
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
                    "bubble_count": 1,
                })
        msgs = [{k: v for k, v in t.items() if k != "_norm"} for t in turns[-5:]]

        return {
            "peer": peer,
            "pinned_id": pinned_id,
            "pinned_text": pinned_text,
            "messages": msgs,
            "latest_lead_text": latest_lead_text or (msgs[-1]["content_text"] if msgs else ""),
            "latest_msg_type": latest_msg_type,
        }
