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
    "STRONG_FREE_MONTH_ELIGIBLE": "🟢 قوية (مؤهّلة لشهر مجاني تبادل)",
    "MEDIUM_WEEK_TRIAL_ONLY": "🟡 متوسطة (تجربة أسبوع أو مقدم)",
    "WEAK_PREPAID_ONLY": "🔴 ضعيفة/صغيرة (دفع مقدم فقط)",
}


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


def format_anonymized_card(audit: Dict[str, Any]) -> str:
    """Strictly anonymized 1-line summary (NO @username, NO URL, NO channel title!)."""
    tier = audit.get("channel_tier", "WEAK_PREPAID_ONLY")
    subs = int(audit.get("subscribers", 0) or 0)
    views = round(float(audit.get("avg_views_last_10", 0.0) or 0.0), 1)
    err = round(float(audit.get("err_percent", 0.0) or 0.0), 1)
    days = audit.get("days_since_last_post")
    days_str = str(days) if days is not None else "unknown"
    return (
        f"[CHANNEL_AUDIT_CARD] tier={tier} | subs={subs} | "
        f"avg_views={views} | err={err}% | last_post_days={days_str}"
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

    def _lookup_db_fallback(self, db_conn, norm_target: str) -> Optional[Dict[str, Any]]:
        if db_conn is None or not norm_target or norm_target.startswith("+"):
            return None
        try:
            with db_conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT member_count, tier
                    FROM leads
                    WHERE LOWER(REPLACE(COALESCE(channel_username, ''), '@', '')) = %s
                    LIMIT 1;
                    """,
                    (norm_target,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                subs = int(row.get("member_count") or 0)
                if subs <= 0:
                    return None
                est_views = round(subs * 0.14, 1)
                err = 14.0 if str(row.get("tier") or "").upper() == "TIER_A" else 9.0
                ch_tier = classify_channel_tier(subs, est_views, err, None)
                audit = {
                    "subscribers": subs,
                    "avg_views_last_10": est_views,
                    "err_percent": err,
                    "days_since_last_post": None,
                    "channel_tier": ch_tier,
                    "source": "db_fallback",
                }
                audit["audit_card"] = format_anonymized_card(audit)
                return audit
        except Exception:
            return None

    async def _fetch_telethon_metrics(self, user_client, username: str) -> Optional[Dict[str, Any]]:
        if user_client is None or not username or username.startswith("+"):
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
            logger.warning(f"ChannelAutoAuditor: FloodWait {fw.seconds}s on {username}; skipping live audit.")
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

            live = await self._fetch_telethon_metrics(user_client, tgt)
            if live is not None:
                self._set_cached(redis_conn, norm, live)
                return live

            db_fb = self._lookup_db_fallback(db_conn, norm)
            if db_fb is not None:
                self._set_cached(redis_conn, norm, db_fb)
                return db_fb

        return None
