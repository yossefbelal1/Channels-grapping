"""
app/sales_copilot/feedback_learner.py
Self-learning persistence ledger (`ai_reply_feedback`), correction selector,
metrics calculator, and `/distill` Markdown reporter.
"""

import json
import logging
from typing import Any, Dict, List, Optional
from psycopg2.extras import RealDictCursor

logger = logging.getLogger(__name__)


def _col(row: Any, key: str, default: Any = None) -> Any:
    """Safely read a column from either RealDictRow/dict OR tuple/list."""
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


class FeedbackLearner:
    def __init__(self, db_helper=None, db_conn=None):
        self.db_helper = db_helper
        self._conn = db_conn

    def _get_conn(self):
        if self.db_helper is not None:
            self.db_helper.check_connection()
            return self.db_helper.conn
        return self._conn

    def supersede_pending_cards(self, conversation_id: int) -> List[int]:
        """Mark older unresolved cards as superseded; returns their control_bot_msg_id list."""
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE ai_reply_feedback
                SET decision = 'superseded', resolved_at = NOW()
                WHERE conversation_id = %s AND decision = 'pending'
                RETURNING control_bot_msg_id;
                """,
                (conversation_id,),
            )
            rows = cur.fetchall()
            conn.commit()
        out: List[int] = []
        for r in rows:
            val = _col(r, "control_bot_msg_id")
            if val is not None:
                out.append(int(val))
        return out

    def create_pending_card(
        self,
        conversation_id: int,
        trigger_message_text: str,
        detected_intent: str,
        stage: str,
        route_mode: str,
        coach_tip: str,
        options: List[Dict[str, Any]],
        guardrail_warning: str = "",
        model_used: str = "",
        thinking_level: str = "",
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
        referral_payload: Optional[Dict[str, Any]] = None,
    ) -> int:
        conn = self._get_conn()
        opt = lambda i: options[i] if i < len(options) else {"text": "", "action_tag": "NONE", "should_pin": False}
        o1, o2, o3 = opt(0), opt(1), opt(2)
        ref_json = json.dumps(referral_payload, ensure_ascii=False) if referral_payload is not None else None

        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO ai_reply_feedback (
                    conversation_id, trigger_message_text, detected_intent, stage, route_mode,
                    coach_tip,
                    option_1, option_1_action, option_1_pin,
                    option_2, option_2_action, option_2_pin,
                    option_3, option_3_action, option_3_pin,
                    guardrail_warning, decision,
                    model_used, thinking_level, input_tokens, cached_tokens, output_tokens, estimated_cost_usd,
                    referral_payload
                )
                VALUES (
                    %s, %s, %s, %s, %s,
                    %s,
                    %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s,
                    %s, 'pending',
                    %s, %s, %s, %s, %s, %s,
                    %s
                )
                RETURNING id;
                """,
                (
                    conversation_id, trigger_message_text, detected_intent, stage, route_mode,
                    coach_tip,
                    o1.get("text", ""), o1.get("action_tag", "NONE"), bool(o1.get("should_pin", False)),
                    o2.get("text", ""), o2.get("action_tag", "NONE"), bool(o2.get("should_pin", False)),
                    o3.get("text", ""), o3.get("action_tag", "NONE"), bool(o3.get("should_pin", False)),
                    guardrail_warning or None,
                    model_used, thinking_level,
                    int(input_tokens), int(cached_tokens), int(output_tokens), float(estimated_cost_usd),
                    ref_json,
                ),
            )
            fid = int(_col(cur.fetchone(), "id"))
            conn.commit()
        return fid

    def set_control_bot_msg_id(self, feedback_id: int, msg_id: int) -> None:
        conn = self._get_conn()
        if conn is None:
            return
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ai_reply_feedback SET control_bot_msg_id = %s WHERE id = %s;",
                (int(msg_id), int(feedback_id)),
            )
            conn.commit()

    def get_card(self, feedback_id: int) -> Optional[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return None
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM ai_reply_feedback WHERE id = %s;", (int(feedback_id),))
            row = cur.fetchone()
            return dict(row) if row else None

    def resolve_card(
        self,
        feedback_id: int,
        decision: str,
        final_sent_text: Optional[str] = None,
        was_edited: bool = False,
        did_pin: bool = False,
        rejection_reason: Optional[str] = None,
    ) -> None:
        conn = self._get_conn()
        if conn is None:
            return
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE ai_reply_feedback
                SET decision = %s,
                    final_sent_text = %s,
                    was_edited = %s,
                    did_pin = %s,
                    rejection_reason = %s,
                    resolved_at = NOW()
                WHERE id = %s;
                """,
                (decision, final_sent_text, bool(was_edited), bool(did_pin), rejection_reason, int(feedback_id)),
            )
            conn.commit()

    def claim_card_atomic(
        self,
        feedback_id: int,
        decision: str,
        final_sent_text: Optional[str] = None,
        was_edited: bool = False,
        did_pin: bool = False,
    ) -> bool:
        """Atomic double-click guard: transitions pending -> decision exactly once."""
        conn = self._get_conn()
        if conn is None:
            return False
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE ai_reply_feedback
                SET decision = %s,
                    final_sent_text = %s,
                    was_edited = %s,
                    did_pin = %s,
                    resolved_at = NOW()
                WHERE id = %s AND decision = 'pending'
                RETURNING id;
                """,
                (decision, final_sent_text, bool(was_edited), bool(did_pin), int(feedback_id)),
            )
            row = cur.fetchone()
            conn.commit()
        return row is not None

    def get_recent_corrections(self, intent: str, limit: int = 3) -> List[Dict[str, Any]]:
        """Prioritize matching intent edits, then newest global edits."""
        conn = self._get_conn()
        if conn is None or limit <= 0:
            return []
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, detected_intent, trigger_message_text, final_sent_text, resolved_at
                FROM ai_reply_feedback
                WHERE was_edited = TRUE AND final_sent_text IS NOT NULL AND final_sent_text != ''
                ORDER BY (CASE WHEN LOWER(detected_intent) = LOWER(%s) THEN 0 ELSE 1 END),
                         resolved_at DESC NULLS LAST, id DESC
                LIMIT %s;
                """,
                (intent or "", int(limit)),
            )
            return [dict(r) for r in cur.fetchall()]

    def get_stats(self) -> Dict[str, Any]:
        conn = self._get_conn()
        if conn is None:
            return {}
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT
                    COUNT(*) AS total_cards,
                    COUNT(*) FILTER (WHERE decision IN ('sent_opt_1','sent_opt_2','sent_opt_3')) AS unedited_sent,
                    COUNT(*) FILTER (WHERE decision = 'edited') AS edited_sent,
                    COUNT(*) FILTER (WHERE decision = 'taught_manual') AS taught_manual_count,
                    COUNT(*) FILTER (WHERE decision = 'gemini_instruction') AS instruction_count,
                    COUNT(*) FILTER (WHERE decision = 'rejected') AS rejected,
                    COUNT(*) FILTER (WHERE decision = 'pending') AS pending,
                    COUNT(*) FILTER (WHERE route_mode = 'zero_token') AS zero_token_cards,
                    COALESCE(SUM(input_tokens), 0) AS total_input_tokens,
                    COALESCE(SUM(cached_tokens), 0) AS total_cached_tokens,
                    COALESCE(SUM(output_tokens), 0) AS total_output_tokens,
                    COALESCE(SUM(estimated_cost_usd), 0) AS total_cost_usd
                FROM ai_reply_feedback;
                """
            )
            row = dict(cur.fetchone() or {})
            cur.execute(
                """
                SELECT stage, mode, COUNT(*) AS cnt
                FROM lead_conversations
                GROUP BY stage, mode;
                """
            )
            conv_rows = [dict(r) for r in cur.fetchall()]

        unedited = int(row.get("unedited_sent", 0) or 0)
        edited = int(row.get("edited_sent", 0) or 0)
        taught = int(row.get("taught_manual_count", 0) or 0)
        inst_cnt = int(row.get("instruction_count", 0) or 0)
        rejected = int(row.get("rejected", 0) or 0)
        resolved = unedited + edited + rejected
        acceptance_rate = round((unedited / resolved) * 100, 1) if resolved > 0 else 0.0
        row["resolved_cards"] = resolved
        row["acceptance_rate_pct"] = acceptance_rate
        row["total_learned"] = edited + taught + inst_cnt
        row["total_cost_usd"] = float(row.get("total_cost_usd") or 0.0)
        row["conversations_breakdown"] = conv_rows

        # Admin & Revenue Funnel KPIs
        stage_counts: Dict[str, int] = {}
        for cr in conv_rows:
            st = str(cr.get("stage") or "").upper()
            stage_counts[st] = stage_counts.get(st, 0) + int(cr.get("cnt") or 0)
        qualified_replies = sum(stage_counts.values())
        trial_agreed = sum(
            stage_counts.get(s, 0) for s in ("AGREED_TO_TRIAL", "AWAITING_ADMIN", "ADMIN_PENDING", "ADMIN_GRANTED", "CLOSED_WON")
        )
        admin_granted = stage_counts.get("ADMIN_GRANTED", 0) + stage_counts.get("CLOSED_WON", 0)
        paid_closed = stage_counts.get("CLOSED_WON", 0)
        rejected_dnc = stage_counts.get("DECLINED", 0) + stage_counts.get("DO_NOT_CONTACT", 0)
        ai_cost_per_admin = round(row["total_cost_usd"] / admin_granted, 4) if admin_granted > 0 else row["total_cost_usd"]
        row["funnel"] = {
            "qualified_replies": qualified_replies,
            "trial_agreed": trial_agreed,
            "admin_granted": admin_granted,
            "paid_closed": paid_closed,
            "rejected_dnc": rejected_dnc,
            "ai_cost_per_admin": ai_cost_per_admin,
        }
        return row

    def generate_distillation_report(self, limit: int = 30) -> str:
        conn = self._get_conn()
        if conn is None:
            return "لا يوجد اتصال بقاعدة البيانات."
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT detected_intent, trigger_message_text, final_sent_text, resolved_at
                FROM ai_reply_feedback
                WHERE was_edited = TRUE AND final_sent_text IS NOT NULL
                ORDER BY resolved_at DESC NULLS LAST, id DESC
                LIMIT %s;
                """,
                (int(limit),),
            )
            edits = [dict(r) for r in cur.fetchall()]

        if not edits:
            return "لا توجد تصحيحات يدوية كافية بعد لتحديث أسلوب تامر."

        lines = [f"📊 تقرير /distill — آخر {len(edits)} تصحيح يدوي:"]
        for i, e in enumerate(edits[:15], start=1):
            intent = e.get("detected_intent") or "GENERAL"
            trig = str(e.get("trigger_message_text") or "").replace("\n", " ")[:60]
            ans = str(e.get("final_sent_text") or "").replace("\n", " ")[:120]
            lines.append(f"{i}. [{intent}] العميل: {trig} ⇐ تامر: {ans}")
        return "\n".join(lines)

    def get_pending_cards(self, limit: int = 8) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT af.id, af.conversation_id, af.trigger_message_text, af.detected_intent,
                       af.stage, af.route_mode, af.created_at,
                       lc.contact_username, lc.telegram_user_id
                FROM ai_reply_feedback af
                LEFT JOIN lead_conversations lc ON lc.id = af.conversation_id
                WHERE af.decision = 'pending'
                ORDER BY af.created_at DESC, af.id DESC
                LIMIT %s;
                """,
                (int(limit),),
            )
            return [dict(r) for r in cur.fetchall()]

    def get_recent_edits_full(self, limit: int = 10) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, detected_intent, trigger_message_text, final_sent_text, decision, resolved_at
                FROM ai_reply_feedback
                WHERE was_edited = TRUE AND final_sent_text IS NOT NULL AND final_sent_text != ''
                ORDER BY resolved_at DESC NULLS LAST, id DESC
                LIMIT %s;
                """,
                (int(limit),),
            )
            return [dict(r) for r in cur.fetchall()]

    def add_taught_example(
        self,
        trigger_text: str,
        ideal_reply: str,
        intent: str = "GENERAL_NEGOTIATION",
    ) -> int:
        conn = self._get_conn()
        if conn is None:
            return 0
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO ai_reply_feedback (
                    conversation_id, trigger_message_text, detected_intent, stage, route_mode,
                    decision, final_sent_text, was_edited, resolved_at
                )
                VALUES (NULL, %s, %s, 'LEARNED', 'manual_teach', 'taught_manual', %s, TRUE, NOW())
                RETURNING id;
                """,
                (trigger_text.strip(), (intent or "GENERAL_NEGOTIATION").upper(), ideal_reply.strip()),
            )
            fid = int(_col(cur.fetchone(), "id"))
            conn.commit()
        return fid

    def add_gemini_instruction(
        self,
        instruction_text: str,
        trigger_context: str = "",
        intent: str = "GLOBAL_RULE",
        instruction_scope: str = "global_policy",
        expires_at: Optional[Any] = None,
    ) -> int:
        """Persist a scoped natural-language instruction for Gemini to obey on future turns."""
        conn = self._get_conn()
        if conn is None:
            return 0
        allowed_scopes = {"global_policy", "style_rule", "customer_only", "temporary_with_expiry"}
        scope = instruction_scope if instruction_scope in allowed_scopes else "global_policy"
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO ai_reply_feedback (
                    conversation_id, trigger_message_text, detected_intent, stage, route_mode,
                    decision, final_sent_text, was_edited, resolved_at, instruction_scope, expires_at
                )
                VALUES (NULL, %s, %s, 'INSTRUCTION', 'gemini_instruction', 'gemini_instruction', %s, TRUE, NOW(), %s, %s)
                RETURNING id;
                """,
                (
                    (trigger_context or "توجيه دائم لـ Gemini").strip()[:300],
                    (intent or "GLOBAL_RULE").upper(),
                    instruction_text.strip(),
                    scope,
                    expires_at,
                ),
            )
            fid = int(_col(cur.fetchone(), "id"))
            conn.commit()
        return fid

    def get_active_instructions(self, limit: int = 8, scope: Optional[str] = None) -> List[str]:
        """Return newest non-expired permanent Instructions for Gemini as plain strings."""
        conn = self._get_conn()
        if conn is None or limit <= 0:
            return []
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if scope:
                cur.execute(
                    """
                    SELECT final_sent_text
                    FROM ai_reply_feedback
                    WHERE decision = 'gemini_instruction'
                      AND was_edited = TRUE
                      AND final_sent_text IS NOT NULL
                      AND final_sent_text != ''
                      AND COALESCE(instruction_scope, 'global_policy') = %s
                      AND (expires_at IS NULL OR expires_at > NOW())
                    ORDER BY resolved_at DESC NULLS LAST, id DESC
                    LIMIT %s;
                    """,
                    (scope, int(limit)),
                )
            else:
                cur.execute(
                    """
                    SELECT final_sent_text
                    FROM ai_reply_feedback
                    WHERE decision = 'gemini_instruction'
                      AND was_edited = TRUE
                      AND final_sent_text IS NOT NULL
                      AND final_sent_text != ''
                      AND (expires_at IS NULL OR expires_at > NOW())
                    ORDER BY resolved_at DESC NULLS LAST, id DESC
                    LIMIT %s;
                    """,
                    (int(limit),),
                )
            return [str(_col(r, "final_sent_text", "")).strip() for r in cur.fetchall() if _col(r, "final_sent_text")]

    def get_active_instructions_detailed(self, limit: int = 30, scope: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return active permanent instructions WITH IDs and metadata for Coach conflict resolution."""
        conn = self._get_conn()
        if conn is None or limit <= 0:
            return []
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if scope:
                cur.execute(
                    """
                    SELECT id, detected_intent, instruction_scope, trigger_message_text, final_sent_text, resolved_at
                    FROM ai_reply_feedback
                    WHERE decision = 'gemini_instruction'
                      AND was_edited = TRUE
                      AND final_sent_text IS NOT NULL
                      AND final_sent_text != ''
                      AND COALESCE(instruction_scope, 'global_policy') = %s
                      AND (expires_at IS NULL OR expires_at > NOW())
                    ORDER BY id ASC
                    LIMIT %s;
                    """,
                    (scope, int(limit)),
                )
            else:
                cur.execute(
                    """
                    SELECT id, detected_intent, instruction_scope, trigger_message_text, final_sent_text, resolved_at
                    FROM ai_reply_feedback
                    WHERE decision = 'gemini_instruction'
                      AND was_edited = TRUE
                      AND final_sent_text IS NOT NULL
                      AND final_sent_text != ''
                      AND (expires_at IS NULL OR expires_at > NOW())
                    ORDER BY id ASC
                    LIMIT %s;
                    """,
                    (int(limit),),
                )
            rows = cur.fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                txt = str(_col(r, "final_sent_text", "")).strip()
                if not txt:
                    continue
                out.append({
                    "id": int(_col(r, "id", 0)),
                    "intent": str(_col(r, "detected_intent", "GLOBAL_RULE") or "GLOBAL_RULE"),
                    "scope": str(_col(r, "instruction_scope", "global_policy") or "global_policy"),
                    "trigger": str(_col(r, "trigger_message_text", "") or ""),
                    "text": txt,
                })
            return out

    def deactivate_instructions(self, rule_ids: List[int], reason: str = "superseded") -> List[int]:
        """Soft-deactivate conflicting/superseded instructions cleanly (reversible via reactivate_instructions)."""
        conn = self._get_conn()
        clean_ids = sorted({int(x) for x in (rule_ids or []) if str(x).isdigit() and int(x) > 0})
        if conn is None or not clean_ids:
            return []
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE ai_reply_feedback
                SET decision = 'gemini_instruction_disabled',
                    was_edited = FALSE,
                    rejection_reason = %s,
                    resolved_at = NOW()
                WHERE id = ANY(%s) AND decision = 'gemini_instruction'
                RETURNING id;
                """,
                (str(reason)[:240], clean_ids),
            )
            deactivated = [int(_col(r, "id")) for r in cur.fetchall()]
            conn.commit()
        return deactivated

    def reactivate_instructions(self, rule_ids: List[int]) -> List[int]:
        """Re-enable previously soft-deactivated instructions (for Undo)."""
        conn = self._get_conn()
        clean_ids = sorted({int(x) for x in (rule_ids or []) if str(x).isdigit() and int(x) > 0})
        if conn is None or not clean_ids:
            return []
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE ai_reply_feedback
                SET decision = 'gemini_instruction',
                    was_edited = TRUE,
                    rejection_reason = NULL,
                    resolved_at = NOW()
                WHERE id = ANY(%s) AND decision = 'gemini_instruction_disabled'
                RETURNING id;
                """,
                (clean_ids,),
            )
            restored = [int(_col(r, "id")) for r in cur.fetchall()]
            conn.commit()
        return restored

    def delete_correction(self, feedback_id: int) -> bool:
        conn = self._get_conn()
        if conn is None:
            return False
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT decision FROM ai_reply_feedback WHERE id = %s;",
                (int(feedback_id),),
            )
            row = cur.fetchone()
            if not row:
                return False
            if _col(row, "decision") in ("taught_manual", "gemini_instruction"):
                cur.execute("DELETE FROM ai_reply_feedback WHERE id = %s;", (int(feedback_id),))
            else:
                cur.execute(
                    "UPDATE ai_reply_feedback SET was_edited = FALSE, decision = 'deleted' WHERE id = %s;",
                    (int(feedback_id),),
                )
            conn.commit()
        return True

    def list_conversations(self, limit: int = 12) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT lc.*, l.channel_username
                FROM lead_conversations lc
                LEFT JOIN leads l ON l.id = COALESCE(lc.lead_id, lc.inherited_lead_id)
                ORDER BY lc.updated_at DESC, lc.id DESC
                LIMIT %s;
                """,
                (int(limit),),
            )
            return [dict(r) for r in cur.fetchall()]
