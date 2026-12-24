"""
app/sales_copilot/dispatch_queue.py
Global Single-Lane Serialized Account Outbox Mutex shared across:
  - campaign_dispatcher_loop
  - followup_dispatcher_loop
  - AutoReplyEngine
  - SalesCopilotEngine

Guarantees strictly ONE chat action at a time on `user_session`, decoupled
COPILOT_ENABLED/COPILOT_DRY_RUN flags, shared hard emergency kill switches,
realistic human read/typing pacing, inter-chat cooldowns, and silent auto-pinning.
"""

import asyncio
import logging
import os
import random
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

from app.outreach.emergency import emergency_stop, is_kill_switch_active

logger = logging.getLogger(__name__)

SELF_SENT_REDIS_KEY = "copilot:self_sent_ids"
OUTBOX_LOCK_KEY = "account_outbox_lock:user_session"
FLOODWAIT_UNTIL_KEY = "account_governor:floodwait_until:user_session"
FW_METHOD_PREFIX = "account_governor:fw_method:"
FW_GLOBAL_METHODS = frozenset({"resolve_username", "channel_scan"})
OUTBOX_QUEUED_GAUGE_KEY = "copilot:outbox:queued_count"

AUTOPILOT_UNTIL_KEY = "copilot:autopilot_until"
AUTOPILOT_DAILY_CAP_KEY = "copilot:autopilot_daily_cap"
AUTOPILOT_DAILY_SENT_PREFIX = "copilot:autopilot_sent:"
AUTOPILOT_DEFAULT_DAILY_CAP = int(os.getenv("COPILOT_AUTOPILOT_DAILY_CAP", "20"))
AUTOPILOT_MAX_TURNS_PER_LEAD = 6

AUTOPILOT_ALLOWED_INTENTS = frozenset({
    "GREETING",
    "NETWORK_CHANNELS_ASK",
    "ASK_WORK_METHOD",
    "HOW_IT_WORKS",
    "RATE_CARD_ASK",
})
AUTOPILOT_FORBIDDEN_INTENTS = frozenset({
    "SEND_BINANCE_PAYMENT",
    "PAYMENT_VERIFY",
    "ALERT_TAMER_PAYMENT",
    "STOP_SERVICE",
    "OWNER_REFERRAL",
    "DECLINED",
    "DO_NOT_CONTACT",
    "TRUST_OBJECTION",
    "PRICE_OBJECTION",
})
AUTOPILOT_FORBIDDEN_ACTIONS = frozenset({
    "SEND_BINANCE_PAYMENT",
    "REQUEST_ADMIN_EXTERNAL",
    "REQUEST_ADMIN_EXCHANGE",
    "REQUEST_ADMIN",
    "ALERT_TAMER_PAYMENT",
    "MARK_DECLINED",
})
AUTOPILOT_BLOCKED_STAGES = frozenset({
    "PAYMENT_PENDING",
    "PAYMENT_VERIFY",
    "ADMIN_PENDING",
    "ADMIN_GRANTED",
    "REFERRED_TO_OWNER",
    "CLOSED_WON",
    "DECLINED",
    "DO_NOT_CONTACT",
    "HUMAN_HANDOFF",
})


def _autopilot_today_key(now_ts: Optional[float] = None) -> str:
    import datetime as _dt
    ts = time.time() if now_ts is None else float(now_ts)
    return AUTOPILOT_DAILY_SENT_PREFIX + _dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc).strftime("%Y-%m-%d")


def is_floodwait_active(redis_conn) -> Tuple[bool, int]:
    """Return (is_active, remaining_seconds) for account_governor FloodWait cooldown."""
    if redis_conn is None:
        return False, 0
    try:
        raw_fw = redis_conn.get(FLOODWAIT_UNTIL_KEY)
        if raw_fw is not None:
            val = raw_fw.decode() if isinstance(raw_fw, bytes) else str(raw_fw)
            rem = int(float(val.strip()) - time.time())
            if rem > 0:
                return True, rem
    except Exception:
        pass
    return False, 0


def record_method_floodwait(
    redis_conn,
    method: str,
    seconds: int,
    jitter_sec: int = 30,
    max_cooldown_sec: int = 90000,
) -> int:
    """Record a bounded per-method FloodWait cooldown + small jitter (NO unbounded retry loops)."""
    if redis_conn is None:
        return 0
    m_key = str(method or "generic").strip().lower()
    base = max(60, int(seconds or 0))
    jit = random.randint(0, max(0, int(jitter_sec))) if jitter_sec > 0 else 0
    dur = min(int(max_cooldown_sec), base + jit)
    until_ts = int(time.time()) + dur
    try:
        redis_conn.set(f"{FW_METHOD_PREFIX}{m_key}:user_session", str(until_ts), ex=dur)
    except Exception:
        pass
    if m_key in FW_GLOBAL_METHODS and int(seconds or 0) >= 300:
        record_account_floodwait(redis_conn, seconds=dur, cooldown_minutes=60)
    return dur


def is_method_floodwait_active(redis_conn, method: str) -> Tuple[bool, int]:
    """
    Check per-method Redis FloodWait cooldown.
    - 'resolve_username' / 'channel_scan' also honor global account FloodWait.
    - 'get_dialogs' stays isolated so unread dialog reads can still run using user_id fallback.
    """
    if redis_conn is None:
        return False, 0
    m_key = str(method or "generic").strip().lower()
    rem_max = 0
    try:
        raw = redis_conn.get(f"{FW_METHOD_PREFIX}{m_key}:user_session")
        if raw is not None:
            val = raw.decode() if isinstance(raw, bytes) else str(raw)
            rem = int(float(val.strip()) - time.time())
            if rem > 0:
                rem_max = max(rem_max, rem)
    except Exception:
        pass
    if m_key in FW_GLOBAL_METHODS:
        g_act, g_rem = is_floodwait_active(redis_conn)
        if g_act:
            rem_max = max(rem_max, g_rem)
    return (rem_max > 0, rem_max)


def get_autopilot_status(redis_conn, now_ts: Optional[float] = None) -> dict:
    """Return live 7-day Autopilot trial state (fail-closed: inactive if Redis unavailable)."""
    now = time.time() if now_ts is None else float(now_ts)
    status = {
        "active": False,
        "until_ts": 0.0,
        "remaining_sec": 0,
        "daily_cap": AUTOPILOT_DEFAULT_DAILY_CAP,
        "sent_today": 0,
    }
    if redis_conn is None:
        return status
    try:
        raw_until = redis_conn.get(AUTOPILOT_UNTIL_KEY)
        if raw_until is not None:
            u_str = raw_until.decode() if isinstance(raw_until, bytes) else str(raw_until)
            until_ts = float(u_str.strip())
            rem = int(until_ts - now)
            if rem > 0:
                status["active"] = True
                status["until_ts"] = until_ts
                status["remaining_sec"] = rem
        raw_cap = redis_conn.get(AUTOPILOT_DAILY_CAP_KEY)
        if raw_cap is not None:
            c_str = raw_cap.decode() if isinstance(raw_cap, bytes) else str(raw_cap)
            status["daily_cap"] = max(1, int(float(c_str.strip())))
        raw_sent = redis_conn.get(_autopilot_today_key(now))
        if raw_sent is not None:
            s_str = raw_sent.decode() if isinstance(raw_sent, bytes) else str(raw_sent)
            status["sent_today"] = max(0, int(float(s_str.strip())))
    except Exception:
        return {**status, "active": False, "remaining_sec": 0}
    return status


def enable_autopilot(redis_conn, days: int = 7, daily_cap: int = AUTOPILOT_DEFAULT_DAILY_CAP) -> float:
    """Activate auto-expiring Autopilot trial for `days` days. Returns target epoch timestamp."""
    dur_sec = max(3600, int(days) * 86400)
    until_ts = time.time() + dur_sec
    if redis_conn is not None:
        redis_conn.set(AUTOPILOT_UNTIL_KEY, str(int(until_ts)), ex=dur_sec)
        redis_conn.set(AUTOPILOT_DAILY_CAP_KEY, str(max(1, int(daily_cap))), ex=dur_sec)
    return until_ts


def disable_autopilot(redis_conn) -> None:
    """Immediately disarm Autopilot kill switch."""
    if redis_conn is not None:
        try:
            redis_conn.delete(AUTOPILOT_UNTIL_KEY)
        except Exception:
            pass


def increment_autopilot_daily_sent(redis_conn, now_ts: Optional[float] = None) -> int:
    """Atomically increment UTC daily autopilot counter with 48h TTL."""
    if redis_conn is None:
        return 0
    key = _autopilot_today_key(now_ts)
    try:
        cnt = int(redis_conn.incr(key))
        if hasattr(redis_conn, "expire"):
            redis_conn.expire(key, 48 * 3600)
        return cnt
    except Exception:
        return 0


def evaluate_autopilot_eligibility(
    redis_conn,
    router_intent: str,
    detected_intent: str,
    suggested_stage: str,
    option: Optional[dict],
    is_safe_for_autopilot: bool,
    warnings: Optional[list] = None,
    ai_turn_count: int = 0,
    has_photo: bool = False,
    route_mode: str = "",
    model_used: str = "",
    leak_reason: Optional[str] = None,
    now_ts: Optional[float] = None,
    context_verified: bool = True,
    deal_facts: Optional[dict] = None,
    force_manual_approval: bool = False,
) -> Tuple[bool, str]:
    """
    Fail-closed gate deciding whether a generated Copilot draft may be auto-queued without owner tap.
    Returns (True, 'eligible') or (False, short_arabic_reason).
    """
    ap = get_autopilot_status(redis_conn, now_ts=now_ts)
    if not ap["active"]:
        return False, "الأوتوبيلوت متوقف"
    blocked, _ = is_kill_switch_active(redis_conn)
    if blocked:
        return False, "إيقاف طوارئ مفعّل"
    if not is_copilot_enabled(redis_conn):
        return False, "المساعد متوقف"
    if is_copilot_dry_run(redis_conn):
        return False, "وضع DRY_RUN"
    if not context_verified:
        return False, "لم يكتمل تحميل السياق الكامل"
    if force_manual_approval:
        return False, "اتفاق/نشر خارجي يتطلب مراجعة يدوية"
    df = deal_facts if isinstance(deal_facts, dict) else {}
    ag_status = str(df.get("agreement_status") or "").lower()
    d_type = str(df.get("deal_type") or "").lower()
    a_terms = str(df.get("agreed_terms") or "").lower()
    pay_st = str(df.get("payment_status") or "none").lower()
    if ag_status == "accepted" and (d_type == "external" or "خارجي" in a_terms) and pay_st != "verified_by_human":
        return False, "نشر خارجي — يتطلب تأكيد الدفع المقدم يدوياً"
    if has_photo:
        return False, "رسالة تحتوي صورة/إيصال"
    if int(ai_turn_count or 0) >= AUTOPILOT_MAX_TURNS_PER_LEAD:
        return False, f"تجاوز حد الردود التلقائية للعميل ({AUTOPILOT_MAX_TURNS_PER_LEAD})"

    r_int = str(router_intent or "").upper().strip()
    d_int = str(detected_intent or "").upper().strip()
    if r_int in AUTOPILOT_FORBIDDEN_INTENTS or d_int in AUTOPILOT_FORBIDDEN_INTENTS:
        return False, f"نية حساسة ({d_int or r_int})"
    if d_int not in AUTOPILOT_ALLOWED_INTENTS:
        return False, f"نية خارج النطاق التلقائي ({d_int or 'UNKNOWN'})"

    stg = str(suggested_stage or "").upper().strip()
    if stg in AUTOPILOT_BLOCKED_STAGES:
        return False, f"مرحلة حساسة ({stg})"

    if not option or not str(option.get("text") or "").strip():
        return False, "مسودة فارغة"
    opt_act = str(option.get("action_tag") or "NONE").upper().strip()
    if opt_act in AUTOPILOT_FORBIDDEN_ACTIONS:
        return False, f"إجراء حساس ({opt_act})"

    rm = str(route_mode or "").lower()
    mu = str(model_used or "").lower()
    if "fallback" in rm or "fallback" in mu or "human_review" in mu:
        return False, "نموذج احتياطي/مراجعة بشرية"

    if not is_safe_for_autopilot or (warnings and len(warnings) > 0):
        return False, "تحذير Guardrail"
    if leak_reason:
        return False, "احتمال تسريب توجيه داخلي"

    if ap["sent_today"] >= ap["daily_cap"]:
        return False, f"وصل السقف اليومي ({ap['sent_today']}/{ap['daily_cap']})"

    return True, "eligible"


def record_account_floodwait(redis_conn, seconds: int = 0, cooldown_minutes: int = 60) -> None:
    """Record a 60m (or longer) Anti-Ban cooldown pausing background outreach & scraping."""
    if redis_conn is None:
        return
    try:
        dur = max(int(seconds or 0), int(cooldown_minutes) * 60)
        until_ts = int(time.time()) + dur
        redis_conn.set(FLOODWAIT_UNTIL_KEY, str(until_ts), ex=dur)
    except Exception:
        pass


def get_host_ram_usage_pct() -> float:
    """Read Linux /proc/meminfo RAM usage % safely (returns 0.0 on non-Linux hosts)."""
    try:
        mem_total = 0
        mem_avail = 0
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    mem_total = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    mem_avail = int(line.split()[1])
        if mem_total > 0 and mem_avail >= 0:
            return round(((mem_total - mem_avail) / float(mem_total)) * 100.0, 1)
    except Exception:
        pass
    return 0.0


def should_pause_background_work(
    redis_conn,
    db_conn=None,
    max_ram_pct: Optional[float] = None,
) -> Tuple[bool, str]:
    """
    Strict priority preemption & VPS load governor on @tamerads1:
    Pause Campaign Dispatcher & Validation/Rescan whenever:
      1) A FloodWait occurred within the last 60 minutes,
      2) copilot_scheduled_sends has pending queued replies, OR
      3) Host/container RAM usage exceeds 80% (VPS_RAM_PAUSE_PCT).
    """
    ram_limit = float(max_ram_pct if max_ram_pct is not None else os.getenv("VPS_RAM_PAUSE_PCT", "80"))
    ram_pct = get_host_ram_usage_pct()
    if ram_pct > ram_limit:
        return True, f"ram_high_{ram_pct:.1f}pct"

    if redis_conn is not None:
        fw_active, _ = is_floodwait_active(redis_conn)
        if fw_active:
            return True, "floodwait_cooldown_60m"
        try:
            raw_q = redis_conn.get(OUTBOX_QUEUED_GAUGE_KEY)
            if raw_q is not None:
                qval = raw_q.decode() if isinstance(raw_q, bytes) else str(raw_q)
                if int(float(qval.strip())) > 0:
                    return True, "copilot_replies_pending"
                return False, ""
        except Exception:
            pass

    if db_conn is not None:
        try:
            with db_conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM copilot_scheduled_sends WHERE status = 'queued';")
                row = cur.fetchone()
                cnt = int(next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else 0
                if cnt > 0:
                    return True, "copilot_replies_pending"
        except Exception:
            pass
    return False, ""


def verify_dispatch_safety(redis_conn, require_session_lock: bool = False) -> Tuple[bool, str]:
    """
    Fail-closed safety check before dispatching any live Telegram message.
    If Redis is unreachable or a required session lock cannot be verified,
    refuse to dispatch rather than risking AUTH_KEY_DUPLICATED or duplicate sends.
    """
    if redis_conn is None:
        return False, "redis_unavailable_fail_closed"
    try:
        if hasattr(redis_conn, "ping"):
            pong = redis_conn.ping()
            if pong is False:
                return False, "redis_ping_failed_fail_closed"
        if require_session_lock:
            lock_val = redis_conn.get("lock:session:user_session")
            if not lock_val:
                return False, "session_lock_missing_fail_closed"
        blocked, reason = is_kill_switch_active(redis_conn)
        if blocked:
            return False, f"kill_switch:{reason}"
    except Exception as exc:
        return False, f"redis_error_fail_closed:{type(exc).__name__}"
    return True, "ok"


def is_copilot_enabled(redis_conn=None) -> bool:
    if redis_conn is not None:
        try:
            ov = redis_conn.get("copilot:enabled")
            if ov is not None:
                val = ov.decode() if isinstance(ov, bytes) else str(ov)
                return val.strip().lower() in ("1", "true", "yes", "on")
        except Exception:
            pass
    return os.getenv("COPILOT_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")


def is_copilot_dry_run(redis_conn=None) -> bool:
    if redis_conn is not None:
        try:
            ov = redis_conn.get("copilot:dry_run")
            if ov is not None:
                val = ov.decode() if isinstance(ov, bytes) else str(ov)
                return val.strip().lower() in ("1", "true", "yes", "on")
        except Exception:
            pass
    return os.getenv("COPILOT_DRY_RUN", "true").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class SendResult:
    ok: bool
    dry_run: bool = False
    primary_msg_id: Optional[int] = None
    secondary_msg_id: Optional[int] = None
    pinned: bool = False
    error: Optional[str] = None


class AccountDispatchQueue:
    def __init__(
        self,
        redis_conn=None,
        min_inter_chat_sec: float = 20.0,
        max_inter_chat_sec: float = 45.0,
        min_read_delay_sec: float = 2.0,
        max_read_delay_sec: float = 5.0,
        min_typing_sec: float = 3.0,
        max_typing_sec: float = 8.0,
        on_emergency_alert: Optional[Callable[[str], None]] = None,
    ):
        self.redis_conn = redis_conn
        self.min_inter_chat_sec = min_inter_chat_sec
        self.max_inter_chat_sec = max_inter_chat_sec
        self.min_read_delay_sec = min_read_delay_sec
        self.max_read_delay_sec = max_read_delay_sec
        self.min_typing_sec = min_typing_sec
        self.max_typing_sec = max_typing_sec
        self.on_emergency_alert = on_emergency_alert

        self._lock = asyncio.Lock()
        self._last_chat_id: Optional[int] = None
        self._last_send_ts: float = 0.0

    def is_hard_blocked(self):
        return is_kill_switch_active(self.redis_conn)

    def _record_self_sent(self, msg_id: Optional[int]) -> None:
        if not msg_id or self.redis_conn is None:
            return
        try:
            self.redis_conn.sadd(SELF_SENT_REDIS_KEY, str(msg_id))
            self.redis_conn.expire(SELF_SENT_REDIS_KEY, 86400)
        except Exception:
            pass

    def is_self_sent(self, msg_id: Optional[int]) -> bool:
        if not msg_id or self.redis_conn is None:
            return False
        try:
            return bool(self.redis_conn.sismember(SELF_SENT_REDIS_KEY, str(msg_id)))
        except Exception:
            return False

    @asynccontextmanager
    async def chat_slot(self, source: str = "generic", chat_id: Optional[int] = None):
        """Async mutex ensuring strictly ONE chat sends/types on user_session at a time."""
        async with self._lock:
            token = f"{source}:{chat_id}:{time.time()}"
            if self.redis_conn is not None:
                try:
                    self.redis_conn.set(OUTBOX_LOCK_KEY, token, ex=90)
                except Exception:
                    pass
            try:
                yield
            finally:
                self._last_chat_id = chat_id
                self._last_send_ts = time.monotonic()
                if self.redis_conn is not None:
                    try:
                        self.redis_conn.delete(OUTBOX_LOCK_KEY)
                    except Exception:
                        pass

    async def send_copilot_reply(
        self,
        user_client,
        peer,
        chat_id: int,
        text: str,
        secondary_bubble: Optional[str] = None,
        should_pin: bool = False,
    ) -> SendResult:
        """Send a human-approved Copilot reply safely through the global single-lane queue."""
        safe_ok, safe_reason = verify_dispatch_safety(self.redis_conn, require_session_lock=False)
        if not safe_ok:
            logger.warning(f"AccountDispatchQueue: Copilot send blocked fail-closed ({safe_reason}).")
            return SendResult(ok=False, error=safe_reason)

        if is_copilot_dry_run(self.redis_conn):
            logger.info(
                f"[COPILOT DRY_RUN] Would send to chat_id={chat_id} "
                f"(pin={should_pin}, has_bubble2={bool(secondary_bubble)}): {text[:80]!r}"
            )
            return SendResult(ok=True, dry_run=True, pinned=should_pin)

        if user_client is None:
            return SendResult(ok=False, error="user_client_unavailable")

        async with self.chat_slot(source="copilot", chat_id=chat_id):
            # Inter-chat cooldown when switching chats
            if (
                self._last_send_ts > 0
                and self._last_chat_id is not None
                and self._last_chat_id != chat_id
                and self.max_inter_chat_sec > 0
            ):
                elapsed = time.monotonic() - self._last_send_ts
                target_gap = random.uniform(self.min_inter_chat_sec, self.max_inter_chat_sec)
                if elapsed < target_gap:
                    await asyncio.sleep(target_gap - elapsed)

            try:
                # 1. Mark read
                try:
                    await user_client.send_read_acknowledge(peer)
                except Exception:
                    pass

                # 2. Human read delay
                if self.max_read_delay_sec > 0:
                    await asyncio.sleep(random.uniform(self.min_read_delay_sec, self.max_read_delay_sec))

                # 3. Proportional typing indicator
                typing_dur = min(
                    self.max_typing_sec,
                    max(self.min_typing_sec, len(text or "") * 0.04),
                )
                if typing_dur > 0:
                    try:
                        async with user_client.action(peer, "typing"):
                            await asyncio.sleep(typing_dur)
                    except Exception:
                        await asyncio.sleep(typing_dur)

                # 4. Primary send
                sent_primary = await user_client.send_message(peer, text)
                primary_id = getattr(sent_primary, "id", None)
                self._record_self_sent(primary_id)

                # 5. Optional 2nd locked template bubble (Binance / Admin)
                secondary_id = None
                if secondary_bubble:
                    if self.max_typing_sec > 0:
                        b2_delay = min(3.0, self.max_typing_sec)
                        try:
                            async with user_client.action(peer, "typing"):
                                await asyncio.sleep(b2_delay)
                        except Exception:
                            await asyncio.sleep(b2_delay)
                    sent_secondary = await user_client.send_message(peer, secondary_bubble)
                    secondary_id = getattr(sent_secondary, "id", None)
                    self._record_self_sent(secondary_id)

                # 6. Optional one-sided silent auto-pin for low-token future memory (never pins on client side!)
                pinned_ok = False
                if should_pin and primary_id:
                    try:
                        await user_client.pin_message(peer, primary_id, notify=False, pm_oneside=True)
                        pinned_ok = True
                    except Exception as pin_err:
                        logger.warning(f"AccountDispatchQueue: Silent pin failed for chat {chat_id}: {pin_err}")

                return SendResult(
                    ok=True,
                    dry_run=False,
                    primary_msg_id=primary_id,
                    secondary_msg_id=secondary_id,
                    pinned=pinned_ok,
                )

            except Exception as exc:
                cls_name = exc.__class__.__name__
                if cls_name == "FloodWaitError":
                    record_account_floodwait(self.redis_conn, seconds=int(getattr(exc, "seconds", 0)))
                if cls_name == "PeerFloodError" or (
                    cls_name == "FloodWaitError" and int(getattr(exc, "seconds", 0)) > 30
                ):
                    emergency_stop(self.redis_conn)
                    msg = f"🚨 تم تفعيل emergency_stop لحماية الحساب بسبب {cls_name}: {exc}"
                    logger.error(msg)
                    if self.on_emergency_alert:
                        try:
                            self.on_emergency_alert(msg)
                        except Exception:
                            pass
                return SendResult(ok=False, error=str(exc))
