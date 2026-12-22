"""
app/sales_copilot/scheduled_outbox.py
Persistent staggered outgoing queue for human-approved AI Sales Copilot replies.
- RealDictCursor-safe (never indexes DB rows with bare [0]).
- Guarantees anti-ban staggered pacing (1–3 min between chats by default).
- Configurable Human Grace Window (60..300s, default 60s = 1 min) via Redis or .env.
- Auto-cancels queued sends if Tamer replies manually before the scheduled time.
"""

import asyncio
import datetime
import logging
import os
import random
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from psycopg2.extras import RealDictCursor

from app.outreach.emergency import is_kill_switch_active
from app.sales_copilot.dispatch_queue import is_copilot_dry_run

logger = logging.getLogger(__name__)


def _col(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (TypeError, KeyError, IndexError):
        try:
            return row[0]
        except Exception:
            return default


def get_grace_window_sec(redis_conn=None) -> int:
    """Return configured Human Grace Window in seconds (clamped 60..300, default 60)."""
    raw = None
    if redis_conn is not None:
        try:
            ov = redis_conn.get("copilot:grace_sec")
            if ov is not None:
                raw = ov.decode() if isinstance(ov, bytes) else str(ov)
        except Exception:
            pass
    if raw is None:
        raw = os.getenv("COPILOT_GRACE_SEC", "60")
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        val = 60
    return max(60, min(300, val))


def get_send_gap_range_sec(redis_conn=None) -> Tuple[int, int]:
    """Return staggered outbox gap range in seconds (default 60..180 = 1–3 min)."""
    lo_raw, hi_raw = os.getenv("COPILOT_SEND_GAP_MIN_SEC", "60"), os.getenv("COPILOT_SEND_GAP_MAX_SEC", "180")
    if redis_conn is not None:
        try:
            ov_lo = redis_conn.get("copilot:send_gap_min_sec")
            ov_hi = redis_conn.get("copilot:send_gap_max_sec")
            if ov_lo is not None:
                lo_raw = ov_lo.decode() if isinstance(ov_lo, bytes) else str(ov_lo)
            if ov_hi is not None:
                hi_raw = ov_hi.decode() if isinstance(ov_hi, bytes) else str(ov_hi)
        except Exception:
            pass
    try:
        lo = max(15, int(str(lo_raw).strip()))
        hi = max(lo, int(str(hi_raw).strip()))
    except (TypeError, ValueError):
        lo, hi = 60, 180
    return lo, hi


class ScheduledOutboxManager:
    def __init__(self, db_helper=None, db_conn=None, redis_conn=None):
        self.db_helper = db_helper
        self._conn = db_conn
        self.redis_conn = redis_conn

    def _get_conn(self):
        if self.db_helper is not None:
            self.db_helper.check_connection()
            return self.db_helper.conn
        return self._conn

    def _sync_queued_gauge(self) -> None:
        if self.redis_conn is None:
            return
        try:
            # Keep background governor gauge strictly on LIVE queued sends so staged DRY_RUN items never block outreach.
            self.redis_conn.set("copilot:outbox:queued_count", str(self.count_live_queued()), ex=3600)
        except Exception:
            pass

    def enqueue(
        self,
        conversation_id: int,
        feedback_id: Optional[int],
        telegram_user_id: Optional[int],
        contact_username: Optional[str],
        message_text: str,
        secondary_bubble: Optional[str] = None,
        should_pin: bool = False,
        opt_action: str = "NONE",
        was_edited: bool = False,
        initial_delay_range: Tuple[int, int] = (45, 75),
        idempotency_key: Optional[str] = None,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Enqueue a reply: stages safely as 'staged_dry_run' in DRY_RUN, or staggered 'queued' in LIVE."""
        conn = self._get_conn()
        now = datetime.datetime.utcnow()
        gap_min, gap_max = get_send_gap_range_sec(self.redis_conn)
        if idempotency_key is None and feedback_id is not None:
            idempotency_key = f"fb:{int(feedback_id)}"
        target_status = status or ("staged_dry_run" if is_copilot_dry_run(self.redis_conn) else "queued")
        is_staged = target_status == "staged_dry_run"

        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS cnt, MAX(scheduled_for) AS max_ts
                FROM copilot_scheduled_sends
                WHERE status IN ('queued', 'staged_dry_run');
                """
            )
            agg = cur.fetchone() or {}
            cnt = int(_col(agg, "cnt", 0) or 0)
            max_ts = _col(agg, "max_ts", None)

            if is_staged:
                scheduled_for = now
                pos = cnt + 1
            elif cnt == 0 or max_ts is None:
                lo, hi = initial_delay_range
                delay = random.uniform(lo, hi)
                scheduled_for = now + datetime.timedelta(seconds=delay)
                pos = 1
            else:
                base = max(now, max_ts)
                delay = random.uniform(gap_min, gap_max)
                scheduled_for = base + datetime.timedelta(seconds=delay)
                pos = cnt + 1

            if idempotency_key:
                cur.execute(
                    """
                    INSERT INTO copilot_scheduled_sends (
                        conversation_id, feedback_id, telegram_user_id, contact_username,
                        message_text, secondary_bubble, should_pin, opt_action, was_edited,
                        scheduled_for, status, idempotency_key
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
                    RETURNING id;
                    """,
                    (
                        conversation_id,
                        feedback_id,
                        telegram_user_id,
                        contact_username,
                        message_text,
                        secondary_bubble,
                        bool(should_pin),
                        str(opt_action or "NONE").upper(),
                        bool(was_edited),
                        scheduled_for,
                        target_status,
                        str(idempotency_key)[:128],
                    ),
                )
                ins_row = cur.fetchone()
                if ins_row is None:
                    cur.execute(
                        "SELECT id, scheduled_for, status FROM copilot_scheduled_sends WHERE idempotency_key = %s LIMIT 1;",
                        (str(idempotency_key)[:128],),
                    )
                    existing = cur.fetchone() or {}
                    conn.commit()
                    ex_ts = _col(existing, "scheduled_for", scheduled_for)
                    ex_st = str(_col(existing, "status", target_status) or target_status)
                    eta_ex = 0 if ex_st == "staged_dry_run" else (
                        max(0, int((ex_ts - now).total_seconds())) if isinstance(ex_ts, datetime.datetime) else 0
                    )
                    return {
                        "id": int(_col(existing, "id", 0) or 0),
                        "scheduled_for": ex_ts,
                        "queue_position": pos,
                        "eta_seconds": eta_ex,
                        "duplicate": True,
                        "status": ex_st,
                        "staged": ex_st == "staged_dry_run",
                    }
                item_id = int(_col(ins_row, "id"))
            else:
                cur.execute(
                    """
                    INSERT INTO copilot_scheduled_sends (
                        conversation_id, feedback_id, telegram_user_id, contact_username,
                        message_text, secondary_bubble, should_pin, opt_action, was_edited,
                        scheduled_for, status
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id;
                    """,
                    (
                        conversation_id,
                        feedback_id,
                        telegram_user_id,
                        contact_username,
                        message_text,
                        secondary_bubble,
                        bool(should_pin),
                        str(opt_action or "NONE").upper(),
                        bool(was_edited),
                        scheduled_for,
                        target_status,
                    ),
                )
                item_id = int(_col(cur.fetchone(), "id"))
            conn.commit()
        self._sync_queued_gauge()

        eta_sec = 0 if is_staged else max(0, int((scheduled_for - now).total_seconds()))
        return {
            "id": item_id,
            "scheduled_for": scheduled_for,
            "queue_position": pos,
            "eta_seconds": eta_sec,
            "duplicate": False,
            "status": target_status,
            "staged": is_staged,
        }

    def list_queued(self, limit: int = 15, include_staged: bool = True) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return []
        now = datetime.datetime.utcnow()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if include_staged:
                cur.execute(
                    """
                    SELECT id, conversation_id, feedback_id, telegram_user_id, contact_username,
                           message_text, should_pin, opt_action, was_edited, scheduled_for, status
                    FROM copilot_scheduled_sends
                    WHERE status IN ('queued', 'staged_dry_run')
                    ORDER BY (CASE WHEN status = 'queued' THEN 0 ELSE 1 END), scheduled_for ASC, id ASC
                    LIMIT %s;
                    """,
                    (int(limit),),
                )
            else:
                cur.execute(
                    """
                    SELECT id, conversation_id, feedback_id, telegram_user_id, contact_username,
                           message_text, should_pin, opt_action, was_edited, scheduled_for, status
                    FROM copilot_scheduled_sends
                    WHERE status = 'queued'
                    ORDER BY scheduled_for ASC, id ASC
                    LIMIT %s;
                    """,
                    (int(limit),),
                )
            rows = [dict(r) for r in cur.fetchall()]
        for r in rows:
            sf = r.get("scheduled_for")
            if r.get("status") == "staged_dry_run":
                r["eta_seconds"] = 0
            elif isinstance(sf, datetime.datetime):
                r["eta_seconds"] = max(0, int((sf - now).total_seconds()))
            else:
                r["eta_seconds"] = 0
        return rows

    def count_queued(self) -> int:
        conn = self._get_conn()
        if conn is None:
            return 0
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM copilot_scheduled_sends WHERE status IN ('queued', 'staged_dry_run');")
            return int(_col(cur.fetchone(), "cnt", 0) or 0)

    def count_live_queued(self) -> int:
        conn = self._get_conn()
        if conn is None:
            return 0
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM copilot_scheduled_sends WHERE status = 'queued';")
            return int(_col(cur.fetchone(), "cnt", 0) or 0)

    def count_staged(self) -> int:
        conn = self._get_conn()
        if conn is None:
            return 0
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM copilot_scheduled_sends WHERE status = 'staged_dry_run';")
            return int(_col(cur.fetchone(), "cnt", 0) or 0)

    def cancel_item(self, item_id: int, reason: str = "cancelled_by_owner") -> bool:
        conn = self._get_conn()
        if conn is None:
            return False
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE copilot_scheduled_sends
                SET status = 'cancelled', error_message = %s
                WHERE id = %s AND status IN ('queued', 'staged_dry_run')
                RETURNING id;
                """,
                (reason, int(item_id)),
            )
            row = cur.fetchone()
            conn.commit()
        self._sync_queued_gauge()
        return row is not None

    def cancel_for_conversation(self, conversation_id: int, reason: str = "tamer_replied_manually") -> int:
        conn = self._get_conn()
        if conn is None:
            return 0
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE copilot_scheduled_sends
                SET status = 'cancelled', error_message = %s
                WHERE conversation_id = %s AND status IN ('queued', 'staged_dry_run')
                RETURNING id;
                """,
                (reason, int(conversation_id)),
            )
            rows = cur.fetchall()
            conn.commit()
        self._sync_queued_gauge()
        return len(rows)

    def cancel_all(self, reason: str = "cleared_by_owner") -> int:
        conn = self._get_conn()
        if conn is None:
            return 0
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE copilot_scheduled_sends
                SET status = 'cancelled', error_message = %s
                WHERE status IN ('queued', 'staged_dry_run')
                RETURNING id;
                """,
                (reason,),
            )
            rows = cur.fetchall()
            conn.commit()
        self._sync_queued_gauge()
        return len(rows)

    def cancel_staged(self, reason: str = "cleared_staged_on_live") -> int:
        conn = self._get_conn()
        if conn is None:
            return 0
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE copilot_scheduled_sends
                SET status = 'cancelled', error_message = %s
                WHERE status = 'staged_dry_run'
                RETURNING id;
                """,
                (reason,),
            )
            rows = cur.fetchall()
            conn.commit()
        self._sync_queued_gauge()
        return len(rows)

    def activate_staged_queue(self, initial_delay_range: Tuple[int, int] = (45, 75)) -> Dict[str, int]:
        """
        Safely convert staged_dry_run rows to staggered 'queued' rows on DRY_RUN -> LIVE activation.
        Auto-cancels any row whose conversation became paused/terminal or received a newer inbound reply.
        """
        conn = self._get_conn()
        if conn is None:
            return {"activated": 0, "cancelled_stale": 0}
        now = datetime.datetime.utcnow()
        gap_min, gap_max = get_send_gap_range_sec(self.redis_conn)
        activated = 0
        cancelled_stale = 0
        next_ts: Optional[datetime.datetime] = None

        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT q.id, q.conversation_id, q.created_at,
                       lc.mode, lc.stage, lc.last_inbound_at
                FROM copilot_scheduled_sends q
                LEFT JOIN lead_conversations lc ON lc.id = q.conversation_id
                WHERE q.status = 'staged_dry_run'
                ORDER BY q.id ASC;
                """
            )
            rows = [dict(r) for r in cur.fetchall()]
            for r in rows:
                qid = int(r["id"])
                mode = str(r.get("mode") or "copilot").lower()
                stage = str(r.get("stage") or "").upper()
                created_at = r.get("created_at")
                last_in = r.get("last_inbound_at")
                if isinstance(created_at, datetime.datetime) and created_at.tzinfo is not None:
                    created_at = created_at.astimezone(datetime.timezone.utc).replace(tzinfo=None)
                if isinstance(last_in, datetime.datetime) and last_in.tzinfo is not None:
                    last_in = last_in.astimezone(datetime.timezone.utc).replace(tzinfo=None)

                is_stale = (
                    mode == "paused_human"
                    or stage in ("CLOSED_WON", "DECLINED", "DO_NOT_CONTACT")
                    or (last_in is not None and created_at is not None and last_in > created_at)
                )
                if is_stale:
                    cur.execute(
                        "UPDATE copilot_scheduled_sends SET status = 'cancelled', error_message = 'stale_client_replied_before_live' WHERE id = %s AND status = 'staged_dry_run';",
                        (qid,),
                    )
                    cancelled_stale += 1
                    continue

                if next_ts is None:
                    lo, hi = initial_delay_range
                    next_ts = now + datetime.timedelta(seconds=random.uniform(lo, hi))
                else:
                    next_ts = next_ts + datetime.timedelta(seconds=random.uniform(gap_min, gap_max))
                cur.execute(
                    "UPDATE copilot_scheduled_sends SET status = 'queued', scheduled_for = %s WHERE id = %s AND status = 'staged_dry_run';",
                    (next_ts, qid),
                )
                activated += 1
            conn.commit()
        self._sync_queued_gauge()
        return {"activated": activated, "cancelled_stale": cancelled_stale}

    def bump_to_now(self, item_id: int) -> bool:
        conn = self._get_conn()
        if conn is None:
            return False
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE copilot_scheduled_sends
                SET scheduled_for = NOW()
                WHERE id = %s AND status = 'queued'
                RETURNING id;
                """,
                (int(item_id),),
            )
            row = cur.fetchone()
            conn.commit()
        return row is not None

    def pop_next_due(self) -> Optional[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return None
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE copilot_scheduled_sends
                SET status = 'sending'
                WHERE id = (
                    SELECT id FROM copilot_scheduled_sends
                    WHERE status = 'queued' AND scheduled_for <= NOW()
                    ORDER BY scheduled_for ASC, id ASC
                    LIMIT 1
                )
                RETURNING *;
                """
            )
            row = cur.fetchone()
            conn.commit()
        return dict(row) if row else None

    def mark_sent(self, item_id: int) -> None:
        conn = self._get_conn()
        if conn is None:
            return
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE copilot_scheduled_sends SET status = 'sent', sent_at = NOW(), error_message = NULL WHERE id = %s;",
                (int(item_id),),
            )
            conn.commit()
        self._sync_queued_gauge()

    def mark_failed(self, item_id: int, error: str) -> None:
        conn = self._get_conn()
        if conn is None:
            return
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE copilot_scheduled_sends SET status = 'failed', error_message = %s WHERE id = %s;",
                (str(error)[:500], int(item_id)),
            )
            conn.commit()
        self._sync_queued_gauge()

    def requeue_item(self, item_id: int, delay_sec: int = 60) -> None:
        conn = self._get_conn()
        if conn is None:
            return
        target = datetime.datetime.utcnow() + datetime.timedelta(seconds=max(10, int(delay_sec)))
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE copilot_scheduled_sends SET status = 'queued', scheduled_for = %s WHERE id = %s;",
                (target, int(item_id)),
            )
            conn.commit()

    async def run_worker_loop(
        self,
        shutdown_event: asyncio.Event,
        process_item_fn: Callable[[Dict[str, Any]], Awaitable[None]],
        poll_interval_sec: float = 5.0,
    ) -> None:
        logger.info("ScheduledOutboxManager: Persistent staggered send loop started.")
        while not shutdown_event.is_set():
            try:
                blocked, _ = is_kill_switch_active(self.redis_conn)
                if not blocked and not is_copilot_dry_run(self.redis_conn):
                    item = self.pop_next_due()
                    if item:
                        await process_item_fn(item)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"ScheduledOutboxManager loop error: {exc}", exc_info=True)
            await asyncio.sleep(poll_interval_sec)
