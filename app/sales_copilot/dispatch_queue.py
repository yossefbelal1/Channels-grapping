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
OUTBOX_QUEUED_GAUGE_KEY = "copilot:outbox:queued_count"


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
        try:
            raw_fw = redis_conn.get(FLOODWAIT_UNTIL_KEY)
            if raw_fw is not None:
                val = raw_fw.decode() if isinstance(raw_fw, bytes) else str(raw_fw)
                if float(val.strip()) > time.time():
                    return True, "floodwait_cooldown_60m"
        except Exception:
            pass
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
