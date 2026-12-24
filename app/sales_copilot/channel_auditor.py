"""
app/sales_copilot/channel_auditor.py
AI Sales Copilot V2 — Zero-Token Read-Only Telethon Channel Auto-Auditor.
Extracts channel links/usernames BEFORE PIIScrubber runs, fetches subscribers,
last-10 avg views, ERR%, and posting recency (24h Redis cache, FloodWait guard),
and outputs ONLY a strictly anonymized [CHANNEL_AUDIT_CARD] for Gemini.
"""

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from psycopg2.extras import RealDictCursor

logger = logging.getLogger(__name__)

_CACHE_PREFIX = "copilot:channel_audit:"
_CACHE_TTL_SEC = 86400

_TME_LINK_RE = re.compile(r"(?:https?://)?t\.me/(?:joinchat/)?(\+?[A-Za-z0-9_]{4,40})", re.IGNORECASE)
_AT_HANDLE_RE = re.compile(r"@([A-Za-z][A-Za-z0-9_]{3,32})")
_IGNORED_HANDLES = {
    "tamerads1",
    "tamerchatmang_ads_bot",
    "botfather",
    "telegram",
    "username",
    "share",
    "addlist",
    "proxy",
    "socks",
    "joinchat",
    "c",
}

TIER_LABELS_AR = {
    "STRONG_FREE_MONTH_ELIGIBLE": "🟢 قوية (مؤهلة للباقات المدفوعة)",
    "MEDIUM_WEEK_TRIAL_ONLY": "🟡 متوسطة (باقات مدفوعة / تبادل)",
    "WEAK_PREPAID_ONLY": "🔴 صغيرة (دفع مقدم فقط)",
}

# Clean natural Arabic prose maps (NEVER pass UPPER_SNAKE_CASE enums to Gemini!)
NICHE_ARABIC_MAP = {
    "VIP_SIGNALS": "توصيات VIP",
    "ACCOUNT_MGMT": "إدارة الحسابات",
    "COPY_TRADING": "نسخ الصفقات",
    "FUNDED_ACCOUNTS": "حسابات التمويل",
    "GOLD_XAU": "توصيات الذهب",
    "CRYPTO": "الكريبتو",
    "FOREX": "الفوركس والتداول",
}

TIER_PROSE_AR = {
    "STRONG_FREE_MONTH_ELIGIBLE": "قناة قوية جداً ونشطة",
    "MEDIUM_WEEK_TRIAL_ONLY": "قناة متوسطة النشاط",
    "WEAK_PREPAID_ONLY": "قناة صغيرة (دفع مقدم فقط)",
}


def translate_niche_tags_ar(tags: Optional[List[str]]) -> str:
    clean = [NICHE_ARABIC_MAP.get(str(t).upper().strip(), str(t)) for t in (tags or []) if t]
    return "، ".join(dict.fromkeys(clean)) or "الفوركس والتداول"


def sanitize_intel_card_for_llm(card: str) -> str:
    """Replace any internal UPPER_SNAKE_CASE enums inside an audit card with natural Arabic."""
    out = str(card or "")
    for k, v in TIER_PROSE_AR.items():
        out = out.replace(k, v)
    for k, v in NICHE_ARABIC_MAP.items():
        out = out.replace(k, v)
    out = re.sub(r"\bprio=P[0-4]\b\s*\|?\s*", "", out)
    out = re.sub(r"\bTIER_[A-D]\b", "", out)
    out = re.sub(r"\b[A-Z]{2,}_[A-Z0-9_]{2,}\b", "", out)
    return " ".join(out.split()).strip()


def extract_channel_targets(text: str, fallback_channel: Optional[str] = None) -> List[str]:
    """Extract unique public channel usernames or invite tokens, ignoring bots & self."""
    targets: List[str] = []
    seen = set()

    def _add(raw: str) -> None:
        val = (raw or "").strip().lstrip("@").rstrip("/.,;:!?")
        if not val:
            return
        low = val.lower()
        if low in _IGNORED_HANDLES:
            return
        if not val.startswith("+") and low.endswith("bot"):
            return
        if low not in seen:
            seen.add(low)
            targets.append(val)

    for m in _TME_LINK_RE.finditer(text or ""):
        _add(m.group(1))
    for m in _AT_HANDLE_RE.finditer(text or ""):
        _add(m.group(1))
    if not targets and fallback_channel:
        _add(fallback_channel)
    return targets[:3]


def classify_channel_tier(
    subscribers: int,
    avg_views_last_10: float,
    err_percent: float,
    days_since_last_post: Optional[int],
) -> str:
    subs = max(0, int(subscribers or 0))
    views = max(0.0, float(avg_views_last_10 or 0.0))
    err = max(0.0, float(err_percent or 0.0))
    recent_5 = days_since_last_post is None or days_since_last_post <= 5
    recent_7 = days_since_last_post is None or days_since_last_post <= 7
    recent_10 = days_since_last_post is None or days_since_last_post <= 10

    if (subs >= 2000 and err >= 12.0 and recent_5) or (subs >= 5000 and views >= 400.0 and recent_7):
        return "STRONG_FREE_MONTH_ELIGIBLE"
    if subs >= 500 and views >= 80.0 and recent_10:
        return "MEDIUM_WEEK_TRIAL_ONLY"
    return "WEAK_PREPAID_ONLY"


def extract_niche_tags(
    lead_row: Optional[Dict[str, Any]] = None,
    keywords: Optional[List[str]] = None,
) -> List[str]:
    """Return compact anonymized niche tags (NO usernames, NO links, NO titles)."""
    tags: List[str] = []
    row = lead_row or {}
    if row.get("vip"):
        tags.append("VIP_SIGNALS")
    if row.get("account_management"):
        tags.append("ACCOUNT_MGMT")
    if row.get("copy_trading"):
        tags.append("COPY_TRADING")
    if row.get("funded_accounts"):
        tags.append("FUNDED_ACCOUNTS")
    if row.get("gold_score") and int(row.get("gold_score") or 0) >= 40:
        tags.append("GOLD_XAU")

    kw_blob = " ".join(str(k or "").lower() for k in (keywords or []))
    cat = str(row.get("forex_category") or "").lower()
    combined = f"{kw_blob} {cat}"
    if ("gold" in combined or "xau" in combined or "ذهب" in combined) and "GOLD_XAU" not in tags:
        tags.append("GOLD_XAU")
    if ("vip" in combined or "خاص" in combined) and "VIP_SIGNALS" not in tags:
        tags.append("VIP_SIGNALS")
    if ("crypto" in combined or "btc" in combined or "كريبتو" in combined) and "CRYPTO" not in tags:
        tags.append("CRYPTO")
    if ("إدارة" in combined or "ادارة" in combined or "mgmt" in combined) and "ACCOUNT_MGMT" not in tags:
        tags.append("ACCOUNT_MGMT")
    if not tags:
        tags.append("FOREX")
    return tags[:4]


def format_anonymized_card(audit: Dict[str, Any]) -> str:
    """Strictly anonymized clean Arabic [CHANNEL_INTEL_CARD] (NO @username, NO URL, NO internal enums!)."""
    tier = audit.get("channel_tier", "WEAK_PREPAID_ONLY")
    tier_ar = TIER_PROSE_AR.get(tier, "قناة تداول")
    subs = int(audit.get("subscribers", 0) or 0)
    views = round(float(audit.get("avg_views_last_10", 0.0) or 0.0), 1)
    err = round(float(audit.get("err_percent", 0.0) or 0.0), 1)
    days = audit.get("days_since_last_post")
    days_str = f"آخر بوست منذ {days} يوم" if days is not None else "نشاط حديث"
    niche_ar = translate_niche_tags_ar(audit.get("niche_tags") or ["FOREX"])
    return (
        f"[ملخص فحص القناة المسبق — لا تطلب رابط القناة مرة أخرى] "
        f"{tier_ar} | {subs:,} مشترك | متوسط المشاهدات {views} | تفاعل {err}% | {days_str} | مجال القناة: {niche_ar}"
    )


def format_audit_badge_ar(audit: Optional[Dict[str, Any]]) -> str:
    if not audit:
        return ""
    tier = audit.get("channel_tier", "WEAK_PREPAID_ONLY")
    label = TIER_LABELS_AR.get(tier, tier)
    subs = int(audit.get("subscribers", 0) or 0)
    err = round(float(audit.get("err_percent", 0.0) or 0.0), 1)
    return f"{label} · {subs:,} عضو · {err}% ERR"


class ChannelAutoAuditor:
    def _get_cached(self, redis_conn, norm_target: str) -> Optional[Dict[str, Any]]:
        if redis_conn is None:
            return None
        try:
            raw = redis_conn.get(f"{_CACHE_PREFIX}{norm_target}")
            if not raw:
                return None
            s = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            data = json.loads(s)
            if isinstance(data, dict) and "channel_tier" in data:
                return data
        except Exception:
            pass
        return None

    def _set_cached(self, redis_conn, norm_target: str, payload: Dict[str, Any]) -> None:
        if redis_conn is None:
            return
        try:
            redis_conn.set(
                f"{_CACHE_PREFIX}{norm_target}",
                json.dumps(payload, ensure_ascii=False),
                ex=_CACHE_TTL_SEC,
            )
        except Exception:
            pass

    def _fetch_lead_enrichment(self, db_conn, norm_target: str) -> Optional[Dict[str, Any]]:
        if db_conn is None or not norm_target or norm_target.startswith("+"):
            return None
        try:
            with db_conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT id, member_count, tier, outreach_priority, vip,
                           account_management, copy_trading, funded_accounts,
                           gold_score, forex_category
                    FROM leads
                    WHERE LOWER(REPLACE(COALESCE(channel_username, ''), '@', '')) = %s
                    LIMIT 1;
                    """,
                    (norm_target,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                lead = dict(row)
                keywords: List[str] = []
                if lead.get("id"):
                    try:
                        cur.execute(
                            """
                            SELECT keyword
                            FROM channel_keywords
                            WHERE channel_id = %s
                            ORDER BY frequency DESC
                            LIMIT 5;
                            """,
                            (lead["id"],),
                        )
                        keywords = [str(k.get("keyword") or "") for k in cur.fetchall() if k.get("keyword")]
                    except Exception:
                        keywords = []
                lead["niche_tags"] = extract_niche_tags(lead, keywords)
                return lead
        except Exception:
            return None

    def _lookup_db_fallback(self, db_conn, norm_target: str) -> Optional[Dict[str, Any]]:
        lead = self._fetch_lead_enrichment(db_conn, norm_target)
        if not lead:
            return None
        subs = int(lead.get("member_count") or 0)
        if subs <= 0:
            return None
        est_views = round(subs * 0.14, 1)
        err = 14.0 if str(lead.get("tier") or "").upper() == "TIER_A" else 9.0
        ch_tier = classify_channel_tier(subs, est_views, err, None)
        audit = {
            "subscribers": subs,
            "avg_views_last_10": est_views,
            "err_percent": err,
            "days_since_last_post": None,
            "channel_tier": ch_tier,
            "priority": str(lead.get("outreach_priority") or "UNK").upper(),
            "niche_tags": lead.get("niche_tags") or ["FOREX"],
            "source": "db_fallback",
        }
        audit["audit_card"] = format_anonymized_card(audit)
        return audit

    async def _fetch_telethon_metrics(self, user_client, username: str, redis_conn=None) -> Optional[Dict[str, Any]]:
        if user_client is None or not username or username.startswith("+"):
            return None
        from app.sales_copilot.dispatch_queue import is_method_floodwait_active, record_method_floodwait
        fw_active, fw_rem = is_method_floodwait_active(redis_conn, "resolve_username")
        if fw_active:
            logger.info(f"ChannelAutoAuditor: resolve_username cooldown active ({fw_rem}s); using DB fallback for {username}.")
            return None
        try:
            from telethon import errors
            from telethon.tl.functions.channels import GetFullChannelRequest
            from telethon.tl.types import Channel
        except Exception:
            return None

        try:
            entity = await user_client.get_entity(username)
            if not isinstance(entity, Channel) or not getattr(entity, "broadcast", False):
                return None
            full = await user_client(GetFullChannelRequest(channel=entity))
            subscribers = int(getattr(full.full_chat, "participants_count", 0) or 0)
            msgs = await user_client.get_messages(entity, limit=10)
            view_counts: List[int] = []
            newest_dt: Optional[datetime] = None
            for m in msgs or []:
                v = getattr(m, "views", None)
                if v is not None:
                    view_counts.append(int(v))
                dt = getattr(m, "date", None)
                if dt is not None and (newest_dt is None or dt > newest_dt):
                    newest_dt = dt
            avg_views = (sum(view_counts) / len(view_counts)) if view_counts else 0.0
            err_pct = (avg_views / subscribers * 100.0) if subscribers > 0 else 0.0
            days_ago: Optional[int] = None
            if newest_dt is not None:
                dt_utc = newest_dt if newest_dt.tzinfo else newest_dt.replace(tzinfo=timezone.utc)
                days_ago = max(0, (datetime.now(timezone.utc) - dt_utc).days)

            ch_tier = classify_channel_tier(subscribers, avg_views, err_pct, days_ago)
            audit = {
                "subscribers": subscribers,
                "avg_views_last_10": round(avg_views, 1),
                "err_percent": round(err_pct, 1),
                "days_since_last_post": days_ago,
                "channel_tier": ch_tier,
                "source": "telethon_live",
            }
            audit["audit_card"] = format_anonymized_card(audit)
            return audit
        except errors.FloodWaitError as fw:
            record_method_floodwait(redis_conn, "resolve_username", int(getattr(fw, "seconds", 0) or 0))
            logger.warning(f"ChannelAutoAuditor: FloodWait {fw.seconds}s on {username}; cooldown recorded, skipping live audit.")
            return None
        except Exception as exc:
            logger.debug(f"ChannelAutoAuditor: live audit skipped for {username}: {type(exc).__name__}")
            return None

    async def audit_from_message(
        self,
        user_client,
        text: str,
        redis_conn=None,
        db_conn=None,
        fallback_channel: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Read-only zero-token audit invoked BEFORE PIIScrubber."""
        targets = extract_channel_targets(text, fallback_channel=fallback_channel)
        if not targets:
            return None

        for tgt in targets:
            norm = tgt.lstrip("@").lower()
            cached = self._get_cached(redis_conn, norm)
            if cached is not None:
                return cached

            live = await self._fetch_telethon_metrics(user_client, tgt, redis_conn=redis_conn)
            if live is not None:
                enrich = self._fetch_lead_enrichment(db_conn, norm)
                if enrich:
                    live["priority"] = str(enrich.get("outreach_priority") or "UNK").upper()
                    live["niche_tags"] = enrich.get("niche_tags") or ["FOREX"]
                    live["audit_card"] = format_anonymized_card(live)
                self._set_cached(redis_conn, norm, live)
                return live

            db_fb = self._lookup_db_fallback(db_conn, norm)
            if db_fb is not None:
                self._set_cached(redis_conn, norm, db_fb)
                return db_fb

        return None
