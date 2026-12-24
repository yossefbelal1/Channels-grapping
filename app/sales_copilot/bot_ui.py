"""
app/sales_copilot/bot_ui.py
Operate-Mode Telegram App UI (clean HTML, zero Markdown parse crashes).
Provides structured Arabic screens, persistent bottom app bar, BotFather commands,
synchronized suggestion cards, Learning Center, Live Simulator, and 2-step Live safety gates.
"""

import html
import re
from typing import Any, Dict, List, Optional

STAGE_LABELS: Dict[str, str] = {
    "POST_OFFER": "📩 بعد العرض",
    "PITCH_SENT": "📨 تم إرسال العرض",
    "INQUIRY": "💬 استفسار",
    "TRIAL_SETUP": "🧪 تجهيز تجربة",
    "AGREED_TO_TRIAL": "🤝 موافق على التجربة",
    "AWAITING_ADMIN": "⏳ بانتظار رفع الأدمن",
    "PRICE_NEGOTIATION": "💰 تفاوض أسعار",
    "PAYMENT_PENDING": "⏳ بانتظار الدفع",
    "PAYMENT_VERIFY": "🔎 مراجعة إيصال",
    "ADMIN_PENDING": "🔑 بانتظار الأدمن",
    "ADMIN_GRANTED": "👑 تم رفعك أدمن!",
    "REFERRED_TO_OWNER": "🤝 تم التحويل للمالك",
    "CLOSED_WON": "🏆 عميل حالي",
    "DECLINED": "🚫 غير مهتم",
    "DO_NOT_CONTACT": "⛔ عدم تواصل (DNC)",
    "HUMAN_HANDOFF": "✋ استلام يدوي",
}

ACTION_BADGES: Dict[str, str] = {
    "SEND_BINANCE_PAYMENT": "💰 دفع",
    "REQUEST_ADMIN": "🔑 أدمن",
    "REQUEST_ADMIN_EXCHANGE": "🔑 أدمن تبادل",
    "REQUEST_ADMIN_EXTERNAL": "🔑 أدمن خارجي",
    "SEND_NETWORK_FOLDER": "📂 مجلد",
    "ALERT_TAMER_PAYMENT": "🔎 مراجعة دفع",
    "MARK_DECLINED": "🚫 إغلاق",
    "REFERRAL_SUPPORT_THANKS": "🙏 شكر الدعم",
    "REFERRAL_OWNER_OPENER": "📩 افتتاحية المالك",
}

OPTION_TITLES = (
    "1️⃣ مباشر وسريع",
    "2️⃣ ثقة ومصلحة مشتركة",
    "3️⃣ تفاوض وإغلاق",
)

# Persistent Bottom App Bar labels -> internal action keys (current + legacy!)
MENU_BUTTON_MAP: Dict[str, str] = {
    "📬 غير المقروءة": "unread",
    "📥 الوارد المعلّق": "inbox",
    "🗓️ الطابور المجدول": "queue",
    "💬 المحادثات": "chats",
    "🎓 مركز التعلّم": "learn",
    "📊 الإحصائيات": "stats",
    "🧪 اختبار الذكاء": "test",
    "⚙️ الإعدادات": "settings",
}

_STRIP_EMOJI_MODS_RE = re.compile(r"[\ufe0e\ufe0f\u200d\u200c\u200b\u2060]+")


def normalize_button_text(text: str) -> str:
    """Strip iOS/Android variation selectors (\ufe0f, ZWJ) and collapse spaces."""
    s = _STRIP_EMOJI_MODS_RE.sub("", str(text or ""))
    return " ".join(s.split()).strip()


_NORMALIZED_MENU_MAP: Dict[str, str] = {
    normalize_button_text(k): v for k, v in MENU_BUTTON_MAP.items()
}


def resolve_menu_action(text: str) -> Optional[str]:
    """
    Robust menu action resolver immune to iOS Telegram emoji stripping
    and legacy cached bottom keyboards on older client sessions.
    """
    norm = normalize_button_text(text)
    if not norm:
        return None
    if norm in _NORMALIZED_MENU_MAP:
        return _NORMALIZED_MENU_MAP[norm]

    # Keyword fallback (Arabic hamza/tashkeel-tolerant)
    plain = norm.replace("إ", "ا").replace("أ", "ا").replace("آ", "ا").replace("ّ", "").replace("َ", "").replace("ً", "")
    if "غير المقرو" in plain:
        return "unread"
    if "الوارد المعلق" in plain or "المعلق" in plain:
        return "inbox"
    if "الطابور المجدول" in plain or "الطابور" in plain:
        return "queue"
    if "المحادثات" in plain:
        return "chats"
    if "مركز التعلم" in plain or "التعلم" in plain:
        return "learn"
    if "الاحصائيات" in plain:
        return "stats"
    if "اختبار الذكاء" in plain:
        return "test"
    if "الاعدادات" in plain:
        return "settings"
    return None

BOT_COMMANDS: List[Dict[str, str]] = [
    {"command": "start", "description": "الصفحة الرئيسية للنظام"},
    {"command": "unread", "description": "فحص ومراجعة رسائل العملاء غير المقروءة بالـ AI"},
    {"command": "inbox", "description": "البطاقات والردود المعلّقة"},
    {"command": "queue", "description": "الطابور المجدول للإرسال الآمن"},
    {"command": "chats", "description": "إدارة المحادثات النشطة"},
    {"command": "learn", "description": "مركز التعلّم وتدريب الذكاء"},
    {"command": "test", "description": "محاكي اختبار ردود الذكاء"},
    {"command": "stats", "description": "إحصائيات القبول والتكلفة"},
    {"command": "settings", "description": "إعدادات الأمان والتشغيل"},
]


def esc(value: Any, limit: Optional[int] = None) -> str:
    s = str(value if value is not None else "")
    if limit is not None and len(s) > limit:
        s = s[: max(0, limit - 1)] + "…"
    return html.escape(s, quote=False)


def stage_label(stage: str) -> str:
    return STAGE_LABELS.get((stage or "").upper(), esc(stage or "POST_OFFER"))


def progress_bar(pct: float, width: int = 10) -> str:
    clamped = max(0.0, min(100.0, float(pct or 0.0)))
    filled = int(round((clamped / 100.0) * width))
    return "█" * filled + "░" * (width - filled)


def build_main_reply_keyboard() -> Dict[str, Any]:
    return {
        "keyboard": [
            [{"text": "📬 غير المقروءة"}, {"text": "📥 الوارد المعلّق"}, {"text": "🗓️ الطابور المجدول"}],
            [{"text": "💬 المحادثات"}, {"text": "🎓 مركز التعلّم"}, {"text": "⚙️ الإعدادات"}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def build_home_keyboard() -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "📬 غير المقروءة (AI)", "callback_data": "sc:nav:unread"},
                {"text": "📥 الوارد المعلّق", "callback_data": "sc:nav:inbox"},
            ],
            [
                {"text": "🗓️ الطابور المجدول", "callback_data": "sc:nav:queue"},
                {"text": "💬 المحادثات", "callback_data": "sc:nav:chats"},
            ],
            [
                {"text": "🎓 مركز التعلّم", "callback_data": "sc:nav:learn"},
                {"text": "🧪 اختبار الذكاء", "callback_data": "sc:nav:test"},
            ],
            [
                {"text": "📊 الإحصائيات", "callback_data": "sc:nav:stats"},
                {"text": "⚙️ الإعدادات", "callback_data": "sc:nav:settings"},
            ],
        ]
    }


def format_eta(seconds: int) -> str:
    sec = max(0, int(seconds or 0))
    if sec < 60:
        return f"{sec} ث"
    mins, rem = divmod(sec, 60)
    return f"{mins} د {rem} ث" if rem else f"{mins} د"


def format_remaining_ar(seconds: int) -> str:
    sec = max(0, int(seconds or 0))
    if sec <= 0:
        return "منتهي"
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days} ي {hours} س"
    if hours > 0:
        return f"{hours} س {mins} د"
    return f"{max(1, mins)} د"


def render_home_screen(
    enabled: bool,
    dry_run: bool,
    model: str,
    owner_count: int,
    stats: Dict[str, Any],
    active_chats: int = 0,
    kill_switch: bool = False,
    queued_count: int = 0,
    grace_sec: int = 60,
    autopilot_status: Optional[Dict[str, Any]] = None,
) -> str:
    ap = autopilot_status or {}
    if kill_switch:
        mode_line = "🔴 إيقاف طوارئ مفعّل (Kill Switch)"
    elif not enabled:
        mode_line = "⚪ المساعد متوقف (Paused)"
    elif dry_run:
        mode_line = "🟡 تجريبي آمن (DRY_RUN — لا يرسل فعلياً)"
    elif ap.get("active"):
        mode_line = (
            f"🤖 أوتوبيلوت آمن نشط (متبقي <b>{format_remaining_ar(int(ap.get('remaining_sec', 0)))}</b>"
            f" · اليوم {int(ap.get('sent_today', 0))}/{int(ap.get('daily_cap', 20))})"
        )
    else:
        mode_line = "🟢 تشغيل مباشر (LIVE — بموافقتك)"

    pending = int(stats.get("pending", 0) or 0)
    acc = float(stats.get("acceptance_rate_pct", 0.0) or 0.0)
    zero_tok = int(stats.get("zero_token_cards", 0) or 0)
    total_cards = int(stats.get("total_cards", 0) or 0)
    edits = int(stats.get("total_learned", stats.get("edited_sent", 0)) or 0)

    return (
        "<b>🤖 Tamer Sales Copilot</b>\n"
        f"<i>نظام إدارة ومبيعات تيليجرام الذكي</i>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"• <b>الحالة:</b> {mode_line}\n"
        f"• <b>فترة انتظارك قبل AI:</b> <b>{max(1, grace_sec // 60)} د</b> | <b>الحسابات:</b> {owner_count}\n"
        f"• <b>الموديل:</b> <code>{esc(model)}</code>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📥 معلّق: <b>{pending}</b>  |  🗓️ مجدول: <b>{queued_count}</b>  |  💬 محادثات: <b>{active_chats}</b>\n"
        f"🎓 متعلَّم: <b>{edits}</b>  |  🧠 وضع الرد: <b>100% AI</b> ({total_cards} بطاقة)\n"
        f"🎯 نسبة القبول: <code>{progress_bar(acc)}</code> <b>{acc:.1f}%</b>\n"
        "\nاختار القسم من القائمة تحت أو من الأزرار:"
    )


def render_suggestion_card(
    lead_label: str,
    stage: str,
    route_mode: str,
    incoming_text: str,
    coach_tip: str,
    options: List[Dict[str, Any]],
    guardrail_warning: str = "",
    pinned_text: Optional[str] = None,
    channel_username: Optional[str] = None,
    dry_run: bool = True,
    message_type: str = "text",
    ai_understanding: Optional[str] = None,
    progress_label: Optional[str] = None,
    history_preview: Optional[List[Dict[str, Any]]] = None,
    model_used: Optional[str] = None,
    channel_audit_badge: Optional[str] = None,
    lead_intel_badge: Optional[str] = None,
    last_msg_sender: str = "inbound",
    hours_since_last_outbound: Optional[float] = None,
) -> str:
    if route_mode == "zero_token":
        mode_badge = "⚡ 0 توكنز"
    elif model_used and model_used != "zero_token_playbook":
        mode_badge = f"⚡ {esc(model_used)}"
    else:
        mode_badge = "🧠 Gemini"
    dry_tag = " · 🟡 تجريبي" if dry_run else " · 🟢 LIVE"
    prog_part = f" [{esc(progress_label)}]" if progress_label else ""
    ch_part = f" (<code>@{esc(channel_username.lstrip('@'))}</code>)" if channel_username else ""
    if last_msg_sender == "outbound":
        hrs_lbl = f" — منذ {hours_since_last_outbound:.0f} ساعة" if hours_since_last_outbound is not None else ""
        msg_icon = f"📤 آخر رسالة: أنت (تامر){hrs_lbl} (🔄 متابعة بعد العرض)"
    elif message_type == "voice":
        msg_icon = "🎙️ رسالة صوتية مفرّغة"
    elif message_type == "photo":
        msg_icon = "📷 صورة/إيصال"
    else:
        msg_icon = "📩 آخر رسالة من العميل"

    lines = [
        f"<b>🎯 {esc(lead_label)}{prog_part}</b>{ch_part}",
        f"{stage_label(stage)}  |  {mode_badge}{dry_tag}",
        "━━━━━━━━━━━━━━━━━━",
    ]
    if lead_intel_badge:
        lines.append(f"💎 <b>{esc(lead_intel_badge, 220)}</b>")
    if ai_understanding:
        lines.append(f"🧠 <b>فهم الـ AI للمحادثة:</b> <i>{esc(ai_understanding, 240)}</i>")
    if channel_audit_badge:
        lines.append(f"📊 <b>فحص القناة (تلقائي):</b> {esc(channel_audit_badge, 160)}")
    if history_preview:
        lines.append("<b>📜 سياق المحادثة:</b>")
        for m in history_preview[-5:]:
            r = "👤" if m.get("sender_role") == "lead" else "🧑‍💼"
            lines.append(f"  {r} {esc(m.get('content_text', ''), 95)}")
        lines.append("")
    lines.append(f"<b>{msg_icon}:</b>\n<blockquote>{esc(incoming_text, 400)}</blockquote>")
    if pinned_text:
        lines.append(f"📌 <b>المثبّت:</b> <i>{esc(pinned_text, 140)}</i>")
    if guardrail_warning:
        lines.append(f"<b>{esc(guardrail_warning)}</b>")
    if coach_tip:
        lines.append(f"💡 <b>نصيحة البيع:</b> {esc(coach_tip, 220)}")

    lines.append("")
    valid_opts = [o for o in (options or []) if str(o.get("text", "")).strip()]
    if len(valid_opts) == 1:
        opt = valid_opts[0]
        badges: List[str] = []
        act = str(opt.get("action_tag", "NONE") or "NONE").upper()
        if act in ACTION_BADGES:
            badges.append(ACTION_BADGES[act])
        if opt.get("should_pin"):
            badges.append("📌 تثبيت")
        suffix = f" · <code>{' + '.join(badges)}</code>" if badges else ""
        lines.append(f"<b>✅ الرد المقترح</b>{suffix}\n<blockquote>{esc(opt.get('text', ''), 400)}</blockquote>")
    else:
        for idx, opt in enumerate(valid_opts[:3]):
            title = OPTION_TITLES[idx]
            badges = []
            act = str(opt.get("action_tag", "NONE") or "NONE").upper()
            if act in ACTION_BADGES:
                badges.append(ACTION_BADGES[act])
            if opt.get("should_pin"):
                badges.append("📌 تثبيت")
            suffix = f" · <code>{' + '.join(badges)}</code>" if badges else ""
            lines.append(f"<b>{title}</b>{suffix}\n<blockquote>{esc(opt.get('text', ''), 340)}</blockquote>")

    if dry_run:
        lines.append("\n<i>🟡 وضع تجريبي (DRY_RUN): الضغط يحفظ الرد في الطابور المجهّز لـ LIVE (لن يُرسل أو يُحذف حتى تفعّل LIVE وتؤكد البدء).</i>")
    else:
        lines.append("\n<i>🗓️ عند اختيار رد سيُجدوَل في الطابور الآمن (1–3 دقائق بين كل عميل).</i>")

    return "\n".join(lines)


def build_suggestion_keyboard(
    feedback_id: int,
    stage: str,
    pin_override: bool = False,
    dry_run: bool = False,
    unread_next_idx: Optional[int] = None,
    option_count: int = 1,
) -> Dict[str, Any]:
    pin_label = "📌 تثبيت: ✅" if pin_override else "📌 تثبيت: ❌"
    if option_count <= 1:
        send_lbl = "📥 حفظ في الطابور (تجهيز لـ LIVE)" if dry_run else "🗓️ جدولة الرد"
        top_row = [
            {"text": send_lbl, "callback_data": f"sc:send:{feedback_id}:1"},
            {"text": "🔄 اقتراح بديل", "callback_data": f"sc:alt:{feedback_id}"},
        ]
        rows = [top_row]
    else:
        lbl = "📥 تجهيز" if dry_run else "🗓️ جدولة"
        rows = [
            [
                {"text": f"{lbl} 1", "callback_data": f"sc:send:{feedback_id}:1"},
                {"text": f"{lbl} 2", "callback_data": f"sc:send:{feedback_id}:2"},
                {"text": f"{lbl} 3", "callback_data": f"sc:send:{feedback_id}:3"},
            ],
            [
                {"text": "🔄 اقتراح بديل", "callback_data": f"sc:alt:{feedback_id}"},
            ],
        ]
    rows.extend([
        [
            {"text": pin_label, "callback_data": f"sc:togglepin:{feedback_id}"},
            {"text": "✏️ تصحيح وتعليم", "callback_data": f"sc:edit:{feedback_id}"},
        ],
        [
            {"text": "❌ رفض", "callback_data": f"sc:reject:{feedback_id}"},
            {"text": "✋ يدوي", "callback_data": f"sc:takeover:{feedback_id}"},
            {"text": "📜 سياق المحادثة", "callback_data": f"sc:hist:{feedback_id}"},
        ],
    ])
    if stage in ("PAYMENT_PENDING", "PAYMENT_VERIFY", "ADMIN_PENDING"):
        rows.append([
            {"text": "💰 تأكيد استلام الدفع", "callback_data": f"sc:payok:{feedback_id}"},
            {"text": "🏁 إغلاق كعميل حالي", "callback_data": f"sc:closewon:{feedback_id}"},
        ])
    if unread_next_idx is not None:
        rows.append([
            {"text": "⏭️ تخطي للعميل التالي", "callback_data": f"sc:unread:skip:{unread_next_idx - 1}"},
        ])
    return {"inline_keyboard": rows}


def render_referral_handoff_card(
    lead_label: str,
    referred_handle: str,
    status_badge_ar: str,
    can_message_owner: bool,
    incoming_text: str,
    support_reply: str,
    referred_owner_opener: str,
    coach_tip: str = "",
    guardrail_warning: str = "",
    channel_username: Optional[str] = None,
    channel_audit_badge: Optional[str] = None,
    lead_intel_badge: Optional[str] = None,
    progress_label: Optional[str] = None,
    model_used: Optional[str] = None,
    dry_run: bool = True,
) -> str:
    mode_badge = f"⚡ {esc(model_used)}" if model_used else "🧠 Gemini"
    dry_tag = " · 🟡 تجريبي" if dry_run else " · 🟢 LIVE"
    prog_part = f" [{esc(progress_label)}]" if progress_label else ""
    ch_part = f" (<code>@{esc(channel_username.lstrip('@'))}</code>)" if channel_username else ""
    clean_ref = esc(str(referred_handle or "").strip().lstrip("@"))

    lines = [
        f"<b>🤝 إحالة لمالك/مدير القناة — {esc(lead_label)}{prog_part}</b>{ch_part}",
        f"{stage_label('REFERRED_TO_OWNER')}  |  {mode_badge}{dry_tag}",
        "━━━━━━━━━━━━━━━━━━",
    ]
    if lead_intel_badge:
        lines.append(f"💎 <b>{esc(lead_intel_badge, 220)}</b>")
    if channel_audit_badge:
        lines.append(f"📊 <b>فحص القناة (موروث للمالك):</b> {esc(channel_audit_badge, 160)}")
    lines.append(f"👤 <b>الحساب المحوَّل إليه:</b> <code>@{clean_ref}</code> — {esc(status_badge_ar, 120)}")
    lines.append(f"<b>📩 رسالة الدعم:</b>\n<blockquote>{esc(incoming_text, 280)}</blockquote>")
    if guardrail_warning:
        lines.append(f"<b>{esc(guardrail_warning)}</b>")
    if coach_tip:
        lines.append(f"💡 <b>نصيحة البيع:</b> {esc(coach_tip, 220)}")
    lines.append("")
    lines.append(f"<b>1️⃣ شكر الدعم (يُرسل للدعم):</b>\n<blockquote>{esc(support_reply, 260)}</blockquote>")
    if can_message_owner:
        lines.append(f"<b>2️⃣ أول رسالة لـ @{clean_ref} (يُرسل للمالك):</b>\n<blockquote>{esc(referred_owner_opener, 420)}</blockquote>")
    else:
        lines.append(f"<b>2️⃣ مراسلة @{clean_ref}:</b> <i>⛔ محجوبة تلقائياً — {esc(status_badge_ar, 120)}</i>")

    if dry_run:
        lines.append("\n<i>🟡 وضع تجريبي (DRY_RUN): الاعتماد يحفظ الرسائل في الطابور المجهّز لـ LIVE بدون إرسال أو حذف.</i>")
    else:
        lines.append("\n<i>🗓️ عند الاعتماد تُجدوَل الرسائل في الطابور الآمن (1–3 دقائق بين كل محادثة).</i>")
    return "\n".join(lines)


def build_referral_handoff_keyboard(
    feedback_id: int,
    can_message_owner: bool = True,
    dry_run: bool = True,
    unread_next_idx: Optional[int] = None,
) -> Dict[str, Any]:
    rows: List[List[Dict[str, str]]] = []
    if can_message_owner:
        lbl = "📥 تجهيز (شكر الدعم + مراسلة المالك)" if dry_run else "🚀 اعتماد (شكر الدعم + مراسلة المالك)"
        rows.append([{"text": lbl, "callback_data": f"sc:ref_both:{feedback_id}"}])
        rows.append([{"text": "📩 مراسلة المالك فقط", "callback_data": f"sc:ref_owner:{feedback_id}"}])
    else:
        rows.append([{"text": "🙏 شكر الدعم فقط (بدون مراسلة الهدف)", "callback_data": f"sc:ref_sup_only:{feedback_id}"}])
    rows.append([
        {"text": "🔄 اقتراح بديل", "callback_data": f"sc:alt:{feedback_id}"},
        {"text": "✏️ تعديل", "callback_data": f"sc:edit:{feedback_id}"},
        {"text": "❌ رفض", "callback_data": f"sc:reject:{feedback_id}"},
    ])
    if unread_next_idx is not None:
        rows.append([
            {"text": "⏭️ تخطي للعميل التالي", "callback_data": f"sc:unread:skip:{unread_next_idx - 1}"},
        ])
    return {"inline_keyboard": rows}


def render_unread_overview_screen(
    items: List[Dict[str, Any]],
    filter_mode: str = "non_contacts",
    page: int = 0,
    page_size: int = 6,
    skipped_waiting_count: int = 0,
) -> tuple:
    is_nc = filter_mode == "non_contacts"
    is_cp = filter_mode == "campaign_only"
    is_fu = filter_mode == "followup_24h"
    toggle_row = [
        {
            "text": f"{'✅ ' if is_nc else ''}غير المسجّلين",
            "callback_data": "sc:unread:mode:non_contacts",
        },
        {
            "text": f"{'✅ ' if is_cp else ''}عملاء الحملات",
            "callback_data": "sc:unread:mode:campaign_only",
        },
    ]
    fu_row = [
        {
            "text": f"{'✅ ' if is_fu else ''}🔄 متابعة 24س+ (من القاعدة)",
            "callback_data": "sc:unread:mode:followup_24h",
        },
    ]
    skip_note = (
        f"\n⏳ تم استبعاد <b>{int(skipped_waiting_count)}</b> محادثة بانتظار رد العميل (&lt; 24س)."
        if skipped_waiting_count and int(skipped_waiting_count) > 0
        else ""
    )

    if not items:
        mode_lbl = (
            "متابعة 24س+ (من القاعدة)" if is_fu
            else ("عملاء الحملات فقط" if is_cp else "غير المسجّلين (Non-Contacts)")
        )
        return (
            f"<b>📬 رسائل العملاء غير المقروءة</b>\n"
            f"🔎 الفلتر الحالي: <b>{mode_lbl}</b>{skip_note}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "✅ مفيش محادثات مطابقة للفلتر ده حالياً.\n"
            "<i>(جرّب التبديل للفلتر التاني أو اضغط «إعادة فحص الآن» — 0 توكنز)</i>",
            {"inline_keyboard": [
                toggle_row,
                fu_row,
                [{"text": "🔄 إعادة فحص الآن", "callback_data": "sc:unread:rescan"}],
                [{"text": "🔙 الرئيسية", "callback_data": "sc:nav:home"}],
            ]},
        )

    total = len(items)
    total_pages = max(1, (total + page_size - 1) // page_size)
    cur_page = max(0, min(int(page), total_pages - 1))
    start = cur_page * page_size
    end = min(total, start + page_size)

    mode_lbl = (
        "متابعة 24س+ (من القاعدة)" if is_fu
        else ("عملاء الحملات فقط" if is_cp else "غير المسجّلين (Non-Contacts)")
    )
    lines = [
        f"<b>📬 رسائل غير مقروءة / متابعات ({total})</b>",
        f"🔎 الفلتر: <b>{mode_lbl}</b> | صفحة <b>{cur_page + 1}/{total_pages}</b>{skip_note}",
        "<i>يستبعد أصحابك وجهات الاتصال الشخصية 100% — الفحص يتم بـ 0 توكنز</i>",
        "━━━━━━━━━━━━━━━━━━",
    ]
    rows = [
        toggle_row,
        fu_row,
        [{"text": f"▶️ ابدأ المراجعة واحد واحد ({start + 1}/{total})", "callback_data": f"sc:unread:open:{start}"}],
    ]
    for idx in range(start, end):
        it = items[idx]
        name = it.get("display_name") or it.get("username") or str(it.get("telegram_user_id"))
        uname = it.get("username") or ""
        v_rank = int(it.get("value_rank", 3))
        prio_lbl = it.get("priority") or "UNK"
        src_badge = (
            f"🔥 {prio_lbl}" if v_rank == 0 else
            (f"⭐ {prio_lbl}" if v_rank == 1 else
             (f"🔹 {prio_lbl}" if v_rank == 2 else
              ("🎯 حملة" if it.get("source_tag") == "campaign" else "📩")))
        )
        u_cnt = int(it.get("unread_count") or 0)
        if it.get("turn_mode") == "outbound_followup_nudge":
            hrs = int(round(float(it.get("hours_since_last_outbound") or 0)))
            badge = f"(🔄 متابعة بعد العرض — {hrs}س)"
        else:
            badge = f"({u_cnt} غير مقروء)" if u_cnt > 0 else "(ينتظر ردك)"
        prev = esc(it.get("last_msg_preview", ""), 42)
        goal_txt = f" · <i>{esc(it.get('closing_goal', ''), 26)}</i>" if it.get("closing_goal") else ""
        u_str = f" @{esc(uname)}" if uname else ""
        lines.append(f"<b>{idx + 1}.</b> {src_badge} <b>{esc(name, 24)}</b>{u_str} <i>{badge}</i>{goal_txt}\n   ↳ {prev}")
        btn_label = f"{'🔥' if v_rank == 0 else ('⭐' if v_rank == 1 else '🧠')} {idx + 1}: {name[:18]}" + (f" ({u_cnt})" if u_cnt > 0 else "")
        rows.append([{"text": btn_label, "callback_data": f"sc:unread:open:{idx}"}])

    nav_row = []
    if cur_page > 0:
        nav_row.append({"text": "⬅️ السابق", "callback_data": f"sc:unread:page:{cur_page - 1}"})
    if cur_page + 1 < total_pages:
        nav_row.append({"text": "التالي ➡️", "callback_data": f"sc:unread:page:{cur_page + 1}"})
    if nav_row:
        rows.append(nav_row)

    rows.append([
        {"text": "🔄 إعادة فحص", "callback_data": "sc:unread:rescan"},
        {"text": "🔙 الرئيسية", "callback_data": "sc:nav:home"},
    ])
    return "\n".join(lines), {"inline_keyboard": rows}


def render_queue_screen(items: List[Dict[str, Any]], dry_run: bool = True) -> tuple:
    mode_txt = "🟡 تجريبي (DRY_RUN — مجهّز لـ LIVE)" if dry_run else "🟢 إرسال فعلي مجدول (LIVE)"
    if not items:
        return (
            f"<b>🗓️ الطابور المجدول</b> · {mode_txt}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "✅ الطابور فارغ حالياً.\n"
            "<i>عندما تختار رداً من غير المقروءة أو الوارد المعلّق، سيُحفظ هنا بأمان حتى ترسله.</i>",
            {"inline_keyboard": [
                [{"text": "📥 فتح الوارد المعلّق", "callback_data": "sc:nav:inbox"}],
                [{"text": "🔄 تحديث", "callback_data": "sc:nav:queue"}, {"text": "🔙 الرئيسية", "callback_data": "sc:nav:home"}],
            ]},
        )

    staged_cnt = sum(1 for it in items if it.get("status") == "staged_dry_run")
    live_cnt = sum(1 for it in items if it.get("status") == "queued")
    lines = [
        f"<b>🗓️ الطابور المجدول ({len(items)})</b> · {mode_txt}",
        f"<i>🟡 مجهّز لـ LIVE: <b>{staged_cnt}</b>  |  🟢 مجدول فعلي: <b>{live_cnt}</b> (فواصل 1–3 دقائق)</i>",
        "━━━━━━━━━━━━━━━━━━",
    ]
    rows = []
    for idx, it in enumerate(items[:10], start=1):
        qid = it["id"]
        handle = it.get("contact_username") or str(it.get("telegram_user_id") or "lead")
        is_staged = it.get("status") == "staged_dry_run"
        pin_mark = " 📌" if it.get("should_pin") else ""
        preview = esc(it.get("message_text", ""), 50)
        if is_staged:
            lines.append(f"<b>#{idx}</b> · <b>@{esc(handle)}</b>{pin_mark} — <i>🟡 مجهّز لـ LIVE</i>\n  ↳ {preview}")
            rows.append([{"text": f"❌ حذف #{qid} (@{handle[:14]})", "callback_data": f"sc:q:cancel:{qid}"}])
        else:
            eta = format_eta(int(it.get("eta_seconds", 0) or 0))
            lines.append(f"<b>#{idx}</b> · <b>@{esc(handle)}</b>{pin_mark} — <i>🟢 خلال {eta}</i>\n  ↳ {preview}")
            rows.append([
                {"text": f"⚡ إرسال الآن #{qid}", "callback_data": f"sc:q:now:{qid}"},
                {"text": f"❌ إلغاء #{qid}", "callback_data": f"sc:q:cancel:{qid}"},
            ])

    if staged_cnt > 0:
        if dry_run:
            rows.append([{"text": "🟢 تفعيل LIVE وإطلاق الطابور", "callback_data": "sc:set:live_ask"}])
        else:
            rows.append([{"text": f"🚀 بدء إرسال المجهّز ({staged_cnt}) بفاصل 1–3 د", "callback_data": "sc:q:activate_staged"}])
    rows.append([{"text": "🧹 إلغاء كل الطابور", "callback_data": "sc:q:clear"}])
    rows.append([{"text": "🔄 تحديث", "callback_data": "sc:nav:queue"}, {"text": "🔙 الرئيسية", "callback_data": "sc:nav:home"}])
    return "\n".join(lines), {"inline_keyboard": rows}


def render_inbox_screen(pending_cards: List[Dict[str, Any]]) -> tuple:
    if not pending_cards:
        text = (
            "<b>📥 الوارد المعلّق</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "✅ مفيش أي بطاقات معلّقة حالياً. أول ما عميل يرد هتوصللك هنا فوراً."
        )
        kb = {"inline_keyboard": [
            [{"text": "🔄 تحديث", "callback_data": "sc:nav:inbox"}, {"text": "🔙 الرئيسية", "callback_data": "sc:nav:home"}]
        ]}
        return text, kb

    lines = [f"<b>📥 الوارد المعلّق ({len(pending_cards)})</b>", "━━━━━━━━━━━━━━━━━━"]
    rows = []
    for c in pending_cards:
        fid = c["id"]
        handle = c.get("contact_username") or str(c.get("telegram_user_id") or "lead")
        stg = stage_label(c.get("stage", "POST_OFFER"))
        preview = esc(c.get("trigger_message_text", ""), 48)
        lines.append(f"• <b>@{esc(handle)}</b> ({stg})\n  <i>{preview}</i>")
        rows.append([{"text": f"📂 فتح @{handle[:18]} (#{fid})", "callback_data": f"sc:open:{fid}"}])

    rows.append([{"text": "⏭️ فتح العميل التالي", "callback_data": "sc:inbox:next"}])
    rows.append([{"text": "🔄 تحديث", "callback_data": "sc:nav:inbox"}, {"text": "🔙 الرئيسية", "callback_data": "sc:nav:home"}])
    return "\n".join(lines), {"inline_keyboard": rows}


def render_chats_screen(conversations: List[Dict[str, Any]]) -> tuple:
    if not conversations:
        text = (
            "<b>💬 المحادثات المتابَعة</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "لا توجد محادثات مسجّلة بعد. يمكنك إضافة عميل يدوياً بالزر بالأسفل."
        )
        kb = {"inline_keyboard": [
            [{"text": "➕ إضافة عميل (@user)", "callback_data": "sc:enroll:start"}],
            [{"text": "🔄 تحديث", "callback_data": "sc:nav:chats"}, {"text": "🔙 الرئيسية", "callback_data": "sc:nav:home"}],
        ]}
        return text, kb

    lines = [f"<b>💬 المحادثات النشطة ({len(conversations)})</b>", "━━━━━━━━━━━━━━━━━━"]
    rows = []
    for conv in conversations:
        cid = conv["id"]
        handle = conv.get("contact_username") or str(conv.get("telegram_user_id") or f"id_{cid}")
        mode_icon = "⏸️" if conv.get("mode") == "paused_human" else "🤖"
        lines.append(f"{mode_icon} <b>@{esc(handle)}</b> — {stage_label(conv.get('stage', 'POST_OFFER'))}")
        rows.append([{"text": f"{mode_icon} @{handle[:20]}", "callback_data": f"sc:chat:{cid}"}])

    rows.append([{"text": "➕ إضافة عميل (@user)", "callback_data": "sc:enroll:start"}])
    rows.append([{"text": "🔄 تحديث", "callback_data": "sc:nav:chats"}, {"text": "🔙 الرئيسية", "callback_data": "sc:nav:home"}])
    return "\n".join(lines), {"inline_keyboard": rows}


def render_chat_detail_screen(conv: Dict[str, Any], last_5_msgs: List[Dict[str, Any]]) -> tuple:
    cid = conv["id"]
    handle = conv.get("contact_username") or str(conv.get("telegram_user_id") or f"id_{cid}")
    is_paused = conv.get("mode") == "paused_human"
    mode_txt = "⏸️ يدوي (متوقف مؤقتاً)" if is_paused else "🤖 المساعد نشط"

    lines = [
        f"<b>💬 @{esc(handle)}</b>",
        f"{stage_label(conv.get('stage', 'POST_OFFER'))} | {mode_txt}",
        f"🔢 ردود المساعد: <b>{int(conv.get('ai_turn_count') or 0)}</b>",
        "━━━━━━━━━━━━━━━━━━",
    ]
    if conv.get("pinned_message_text"):
        lines.append(f"📌 <b>المثبّت:</b> <i>{esc(conv['pinned_message_text'], 220)}</i>")
    if conv.get("summary_notes"):
        lines.append(f"📝 <b>الملخص:</b> {esc(conv['summary_notes'], 220)}")

    lines.append("\n<b>📜 سياق المحادثة:</b>")
    if last_5_msgs:
        for m in last_5_msgs:
            role = "👤 العميل" if m.get("sender_role") == "lead" else "🧑‍💼 تامر"
            lines.append(f"• <b>{role}:</b> {esc(m.get('content_text', ''), 120)}")
    else:
        lines.append("<i>لا توجد رسائل محفوظة بعد.</i>")

    toggle_btn = (
        {"text": "▶️ إعادة تفعيل المساعد", "callback_data": f"sc:chat_resume:{cid}"}
        if is_paused
        else {"text": "⏸️ إيقاف مؤقت (يدوي)", "callback_data": f"sc:chat_pause:{cid}"}
    )
    kb = {"inline_keyboard": [
        [toggle_btn, {"text": "📌 تحديث ملاحظة مثبتة", "callback_data": f"sc:chat_pin:{cid}"}],
        [{"text": "🎓 تعلّم من ردي اليدوي", "callback_data": f"sc:study_conv:{cid}"}],
        [{"text": "🏁 إغلاق كعميل حالي", "callback_data": f"sc:chat_close:{cid}"}],
        [{"text": "🔙 المحادثات", "callback_data": "sc:nav:chats"}, {"text": "🏠 الرئيسية", "callback_data": "sc:nav:home"}],
    ]}
    return "\n".join(lines), kb


def render_learning_center_screen(stats: Dict[str, Any], recent_edits: List[Dict[str, Any]]) -> tuple:
    acc = float(stats.get("acceptance_rate_pct", 0.0) or 0.0)
    total_edits_db = int(stats.get("total_learned", stats.get("edited_sent", 0)) or 0)
    zero_tok = int(stats.get("zero_token_cards", 0) or 0)
    total_cards = int(stats.get("total_cards", 0) or 0)
    ready = "✅ جاهز للـ Autopilot" if acc >= 90.0 and total_cards >= 20 else "⏳ قيد التدريب (الهدف 90%+)"

    lines = [
        "<b>🎓 مركز التعلّم وتدريب الذكاء</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"🎯 <b>دقة أسلوبك:</b> <code>{progress_bar(acc)}</code> <b>{acc:.1f}%</b>",
        f"📌 <b>الحالة:</b> {ready}",
        f"📚 <b>إجمالي التصحيحات والأمثلة المتعلَّمة:</b> {total_edits_db}",
        f"🧠 <b>وضع التوليد:</b> <b>100% AI عبر Skill MD</b> ({total_cards} بطاقة)",
    ]
    if recent_edits:
        lines.append("\n<b>آخر ما تعلّمه منك:</b>")
        for e in recent_edits[:3]:
            trig = esc(e.get("trigger_message_text", ""), 42)
            ans = esc(e.get("final_sent_text", ""), 60)
            lines.append(f"• <i>{trig}</i>\n  ↳ <b>{ans}</b>")

    kb = {"inline_keyboard": [
        [
            {"text": "🎓 دراسة شات يدوي", "callback_data": "sc:learn:study_prompt"},
        ],
        [
            {"text": "🧠 توجيه جديد للذكاء", "callback_data": "sc:learn:inst_add"},
            {"text": "➕ علّمني مثال رد", "callback_data": "sc:learn:teach"},
        ],
        [
            {"text": f"📚 التوجيهات والتصحيحات ({total_edits_db})", "callback_data": "sc:learn:edits"},
            {"text": "📄 ملف مهارة الـ AI", "callback_data": "sc:learn:templates"},
        ],
        [
            {"text": "🧠 تقرير التحليل", "callback_data": "sc:learn:distill"},
            {"text": "🔄 تحديث الملفات", "callback_data": "sc:learn:reload"},
        ],
        [
            {"text": "🔙 الرئيسية", "callback_data": "sc:nav:home"},
        ],
    ]}
    return "\n".join(lines), kb


def render_recent_manual_picker(
    items: List[Dict[str, Any]],
    temp_error: bool = False,
) -> tuple:
    """Mobile-first inline picker showing the last 5 private chats Tamer personally replied to."""
    action_row = [
        {"text": "🔄 تحديث القائمة", "callback_data": "sc:study_picker:refresh"},
        {"text": "🔍 كتابة يوزر آخر", "callback_data": "sc:learn:study_manual_input"},
        {"text": "↩️ رجوع", "callback_data": "sc:nav:learn"},
    ]
    if temp_error:
        return (
            "<b>⏳ تيليجرام يواجه بطئاً مؤقتاً الآن</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "تعذر جلب آخر 5 محادثات يدوية حالياً بسبب ضغط مؤقت.\n"
            "جرّب «🔄 تحديث القائمة» بعد ثوانٍ أو اكتب يوزرنيم العميل مباشرة.",
            {"inline_keyboard": [action_row]},
        )

    if not items:
        return (
            "<b>🎓 دراسة شات يدوي — آخر 5 محادثات</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "مفيش محادثات يدوية حديثة مسجّلة حالياً.\n"
            "اضغط «🔄 تحديث القائمة» أو «🔍 كتابة يوزر آخر» لإدخال اليوزر/ID مباشرة.",
            {"inline_keyboard": [action_row]},
        )

    lines = [
        "<b>🎓 دراسة شات يدوي — آخر 5 محادثات</b>",
        "<i>اختر عميلاً رديت عليه بنفسك لأقرأ الشات وأحلّل ليه رديت كده (لن أحفظ أي شيء بدون موافقتك):</i>",
        "━━━━━━━━━━━━━━━━━━",
    ]
    rows: List[List[Dict[str, str]]] = []
    for idx, it in enumerate(items[:5], start=1):
        uid = int(it["user_id"])
        uname = str(it.get("username") or "").strip().lstrip("@")
        disp = str(it.get("display_name") or "").strip()
        label = f"@{uname}" if uname else (disp or str(uid))
        rel = str(it.get("rel_time_ar") or "الآن").strip()
        btn_label = f"{idx}. {label[:24]} · {rel}"
        lines.append(f"<b>{idx}.</b> {esc(label, 28)} <i>· {esc(rel)}</i>")
        rows.append([{"text": btn_label, "callback_data": f"sc:study_uid:{uid}"}])
    rows.append(action_row)
    return "\n".join(lines), {"inline_keyboard": rows}


def render_manual_study_card(study_key: str, study: Dict[str, Any], target_label: str) -> tuple:
    """Render the Human-in-the-Loop Apprenticeship Approval Card before persisting ANY learning."""
    model_used = esc(study.get("model_used") or "coach")
    cost = float(study.get("estimated_cost_usd") or 0.0)
    lines = [
        f"<b>🎓 تحليل ردك اليدوي — {esc(target_label)}</b>",
        f"⚡ <code>{model_used}</code>  |  💰 <code>${cost:.5f}</code>",
        "━━━━━━━━━━━━━━━━━━",
    ]
    policy_warn = study.get("policy_conflict_warning_ar")
    if policy_warn:
        lines.append(f"⚠️ <b>تعارض مع سياستك الحالية:</b> {esc(policy_warn, 360)}\n")
    warn = study.get("pii_or_oneoff_warning")
    if warn:
        lines.append(f"⚠️ <b>تحذير:</b> {esc(warn, 240)}\n")

    if study.get("chat_summary_ar"):
        lines.append(f"📌 <b>ملخص الشات:</b>\n{esc(study['chat_summary_ar'], 320)}\n")
    if study.get("why_owner_replied_ar"):
        lines.append(f"🧠 <b>ليه رديت كده (تحليل التكتيك):</b>\n{esc(study['why_owner_replied_ar'], 620)}\n")
    if study.get("style_signals_ar"):
        lines.append(f"🎨 <b>بصمة الأسلوب:</b>\n{esc(study['style_signals_ar'], 400)}\n")

    examples = study.get("golden_examples") or []
    lines.append(f"✨ <b>الأمثلة الذهبية للحفظ ({len(examples)}):</b>")
    if examples:
        for i, ex in enumerate(examples[:3], start=1):
            ct = esc(ex.get("client_turn", ""), 180)
            rep = esc(ex.get("owner_reply", ""), 260)
            intent = esc(ex.get("intent", "GENERAL"))
            note = esc(ex.get("scenario_note", ""), 120)
            note_ln = f"\n   <i>💡 {note}</i>" if note else ""
            lines.append(f"{i}) <code>{intent}</code>\n   👤 <i>{ct}</i>\n   🧑‍💼 <b>{rep}</b>{note_ln}")
    else:
        lines.append("<i>لم تُستخرج أمثلة بيعية صالحة للحفظ.</i>")

    prop_rule = study.get("proposed_rule")
    deact_ids = study.get("deactivate_rule_ids") or []
    lines.append("")
    if prop_rule:
        lines.append(f"📏 <b>القاعدة العامة المقترحة:</b>\n<blockquote>{esc(prop_rule, 280)}</blockquote>")
        if deact_ids:
            lines.append(f"🧹 <b>ستوقف قواعد متعارضة:</b> {'، '.join(f'#{int(x)}' for x in deact_ids)}")
    else:
        lines.append("📏 <b>القاعدة العامة:</b> <i>لا توجد قاعدة جديدة — أمثلة أسلوب فقط.</i>")

    rows: List[List[Dict[str, str]]] = []
    if not study.get("used_fallback") and (examples or prop_rule):
        rows.append([{"text": "✅ بالظبط كده — احفظ واتعلم", "callback_data": f"sc:study_ok:{study_key}"}])
        if prop_rule and examples:
            rows.append([{"text": "💾 احفظ الأسلوب بس (بدون قاعدة عامة)", "callback_data": f"sc:study_style:{study_key}"}])
    rows.append([
        {"text": "✏️ صحّح فهمي", "callback_data": f"sc:study_fix:{study_key}"},
        {"text": "❌ تجاهل", "callback_data": f"sc:study_skip:{study_key}"},
    ])
    return "\n".join(lines), {"inline_keyboard": rows}


def render_edits_list_screen(edits: List[Dict[str, Any]]) -> tuple:
    if not edits:
        return (
            "<b>📚 سجل التصحيحات والأمثلة المتعلَّمة</b>\n━━━━━━━━━━━━━━━━━━\n"
            "لا توجد تصحيحات بعد. اضغط «➕ علّمني مثال جديد» لتدريب المساعد فوراً.",
            {"inline_keyboard": [
                [{"text": "➕ علّمني مثال جديد", "callback_data": "sc:learn:teach"}],
                [{"text": "🔙 مركز التعلّم", "callback_data": "sc:nav:learn"}],
            ]},
        )

    lines = [f"<b>📚 آخر {len(edits)} تصحيح ومثال متعلَّم</b>", "━━━━━━━━━━━━━━━━━━"]
    rows = []
    for e in edits[:8]:
        eid = e["id"]
        intent = esc(e.get("detected_intent") or "GENERAL")
        trig = esc(e.get("trigger_message_text", ""), 45)
        ans = esc(e.get("final_sent_text", ""), 80)
        dec = e.get("decision")
        tag = "🧠 توجيه AI" if dec == "gemini_instruction" else ("✍️ مثال يدوي" if dec == "taught_manual" else "✏️ تصحيح")
        lines.append(f"<b>#{eid}</b> [{tag} · {intent}]\n• السياق: <i>{trig}</i>\n• المطلوب/الرد: <blockquote>{ans}</blockquote>")
        rows.append([{"text": f"🗑️ حذف مثال #{eid}", "callback_data": f"sc:learn:del:{eid}"}])

    rows.append([{"text": "➕ علّمني مثال جديد", "callback_data": "sc:learn:teach"}, {"text": "🔙 مركز التعلّم", "callback_data": "sc:nav:learn"}])
    return "\n".join(lines), {"inline_keyboard": rows}


def render_templates_screen(config_store) -> tuple:
    skill_md = (getattr(config_store, "skill_md", "") or "") if config_store else ""
    matrix_md = (getattr(config_store, "decision_matrix_md", "") or "") if config_store else ""
    fp_md = (getattr(config_store, "style_fingerprint_md", "") or "") if config_store else ""
    anti_md = (getattr(config_store, "anti_patterns_md", "") or "") if config_store else ""
    lines = [
        "<b>📄 ملفات مهارة الـ AI (V2 Style-RAG)</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"• <code>tamer_sales_skill.md</code>: <b>{len(skill_md)}</b> حرف",
        f"• <code>decision_matrix.md</code>: <b>{len(matrix_md)}</b> حرف",
        f"• <code>style_fingerprint.md</code>: <b>{len(fp_md)}</b> حرف",
        f"• <code>anti_patterns.md</code>: <b>{len(anti_md)}</b> حرف",
        "",
        f"<blockquote>{esc(skill_md, 2800)}</blockquote>",
    ]
    kb = {"inline_keyboard": [
        [{"text": "🔄 إعادة تحميل ملفات المهارة", "callback_data": "sc:learn:reload"}],
        [{"text": "🔙 مركز التعلّم", "callback_data": "sc:nav:learn"}, {"text": "🏠 الرئيسية", "callback_data": "sc:nav:home"}],
    ]}
    return "\n".join(lines), kb


def render_stats_screen(stats: Dict[str, Any]) -> tuple:
    total = int(stats.get("total_cards", 0) or 0)
    resolved = int(stats.get("resolved_cards", 0) or 0)
    unedited = int(stats.get("unedited_sent", 0) or 0)
    edited = int(stats.get("edited_sent", 0) or 0)
    rejected = int(stats.get("rejected", 0) or 0)
    pending = int(stats.get("pending", 0) or 0)
    zero_tok = int(stats.get("zero_token_cards", 0) or 0)
    acc = float(stats.get("acceptance_rate_pct", 0.0) or 0.0)
    in_t = int(stats.get("total_input_tokens", 0) or 0)
    cache_t = int(stats.get("total_cached_tokens", 0) or 0)
    out_t = int(stats.get("total_output_tokens", 0) or 0)
    cost = float(stats.get("total_cost_usd", 0.0) or 0.0)
    funnel = stats.get("funnel") or {}
    f_q = int(funnel.get("qualified_replies", 0) or 0)
    f_tr = int(funnel.get("trial_agreed", 0) or 0)
    f_adm = int(funnel.get("admin_granted", 0) or 0)
    f_paid = int(funnel.get("paid_closed", 0) or 0)
    f_dnc = int(funnel.get("rejected_dnc", 0) or 0)
    f_cpa = float(funnel.get("ai_cost_per_admin", 0.0) or 0.0)

    text = (
        "<b>📊 إحصائيات الأداء والتكلفة</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🎯 <b>نسبة القبول بدون تعديل:</b>\n<code>{progress_bar(acc, 14)}</code> <b>{acc:.1f}%</b>\n\n"
        f"• إجمالي البطاقات: <b>{total}</b> (معلّق: {pending} | محسوم: {resolved})\n"
        f"• إرسال مباشر: <b>{unedited}</b> | تصحيحات: <b>{edited}</b> | رفض: <b>{rejected}</b>\n"
        f"• ⚡ ردود 0-توكن: <b>{zero_tok}</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "<b>🏆 قمع التحويل (Admin & Revenue Funnel):</b>\n"
        f"• ردود مؤهلة: <b>{f_q}</b> | موافق تجربة: <b>{f_tr}</b>\n"
        f"• 👑 أدمن فعلي (My_Channels): <b>{f_adm}</b> | مدفوع: <b>{f_paid}</b>\n"
        f"• ⛔ مرفوض / DNC: <b>{f_dnc}</b> | تكلفة AI/أدمن: <code>${f_cpa:.4f}</code>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🔤 <b>التوكنز:</b> In <code>{in_t:,}</code> | Cache <code>{cache_t:,}</code> | Out <code>{out_t:,}</code>\n"
        f"💵 <b>التكلفة التقديرية:</b> <code>${cost:.4f}</code>"
    )
    kb = {"inline_keyboard": [
        [{"text": "🔄 تحديث", "callback_data": "sc:nav:stats"}, {"text": "🔙 الرئيسية", "callback_data": "sc:nav:home"}]
    ]}
    return text, kb


def render_settings_screen(
    enabled: bool,
    dry_run: bool,
    model: str,
    playbook_version: str,
    owner_ids: List[int],
    kill_switch: bool,
    grace_sec: int = 60,
    send_gap_min_sec: int = 60,
    send_gap_max_sec: int = 180,
    autopilot_status: Optional[Dict[str, Any]] = None,
) -> tuple:
    ap = autopilot_status or {}
    ap_active = bool(ap.get("active"))
    owners_txt = "\n".join(f"  • <code>{uid}</code>" for uid in owner_ids) or "  • (غير محدد)"
    en_btn = {"text": "⚪ إيقاف المساعد" if enabled else "🟢 تشغيل المساعد", "callback_data": "sc:set:toggle_en"}
    mode_btn = (
        {"text": "🟢 تفعيل الإرسال الفعلي (LIVE)", "callback_data": "sc:set:live_ask"}
        if dry_run
        else {"text": "🟡 العودة للوضع التجريبي (DRY_RUN)", "callback_data": "sc:set:dry_on"}
    )
    ap_btn = (
        {"text": "⏸️ إيقاف الأوتوبيلوت فوراً", "callback_data": "sc:autopilot:off"}
        if ap_active
        else {"text": "🤖 تفعيل أوتوبيلوت آمن (7 أيام)", "callback_data": "sc:autopilot:on7"}
    )
    ap_line = (
        f"• الأوتوبيلوت الآمن: <b>🤖 نشط (متبقي {format_remaining_ar(int(ap.get('remaining_sec', 0)))} · اليوم {int(ap.get('sent_today', 0))}/{int(ap.get('daily_cap', 20))})</b>\n"
        if ap_active
        else "• الأوتوبيلوت الآمن: <b>⚪ متوقف (موافقة يدوية)</b>\n"
    )
    grace_mins = max(1, int(grace_sec) // 60)
    grace_row = [
        {"text": f"{'✅ ' if grace_sec == s else '⏱️ '}{s // 60} د", "callback_data": f"sc:set:grace:{s}"}
        for s in (60, 120, 180, 300)
    ]
    model_row = [
        {"text": f"{'✅ ' if model == 'gemini-3.5-flash-lite' else '⚡ '}Flash-Lite (الأرخص)", "callback_data": "sc:set:model:gemini-3.5-flash-lite"},
        {"text": f"{'✅ ' if model == 'gemini-3.6-flash' else '🧠 '}3.6-Flash", "callback_data": "sc:set:model:gemini-3.6-flash"},
        {"text": f"{'✅ ' if model == 'gemini-3.8-flash' else '🚀 '}3.8-Flash", "callback_data": "sc:set:model:gemini-3.8-flash"},
    ]
    if model == "gemini-3.5-flash-lite":
        model_tier = "(الأرخص والأسرع · ~$0.0007/رد)"
    elif model == "gemini-3.6-flash":
        model_tier = "(متوازن · ~$0.0012/رد)"
    elif model == "gemini-3.8-flash":
        model_tier = "(احتياطي متقدم · ~$0.0016/رد)"
    elif model == "gemini-helium":
        model_tier = "(مكلف للبرمجة · ~$0.005/رد)"
    else:
        model_tier = ""
    text = (
        "<b>⚙️ إعدادات المساعد والأمان</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"• التشغيل: <b>{'🟢 مفعّل' if enabled else '⚪ متوقف'}</b>\n"
        f"• وضع الإرسال: <b>{'🟡 تجريبي آمن (DRY_RUN)' if dry_run else '🟢 إرسال فعلي مجدول (LIVE)'}</b>\n"
        f"{ap_line}"
        f"• فترة انتظارك قبل تدخّل AI: <b>{grace_mins} دقيقة</b>\n"
        f"• فاصل الطابور المجدول: <b>{send_gap_min_sec // 60}–{send_gap_max_sec // 60} دقائق بين كل عميل</b>\n"
        f"• إيقاف الطوارئ (Kill Switch): <b>{'🔴 نشط' if kill_switch else '🟢 سليم'}</b>\n"
        f"• الموديل: <code>{esc(model)}</code> <i>{model_tier}</i>\n"
        f"• ملف المهارة (Skill MD): <code>{esc(playbook_version)}</code>\n\n"
        f"<b>👥 الحسابات المصرّح لها بالتحكم ({len(owner_ids)}):</b>\n{owners_txt}\n"
        "<i>ملاحظة: لو الحساب الثاني لسه مستلمش إشعارات، افتح البوت منه واضغط /start مرة واحدة.</i>"
    )
    kb = {"inline_keyboard": [
        [en_btn],
        [mode_btn],
        [ap_btn],
        grace_row,
        model_row,
        [{"text": "🔄 تحديث ملف المهارة", "callback_data": "sc:learn:reload"}, {"text": "🔙 الرئيسية", "callback_data": "sc:nav:home"}],
    ]}
    return text, kb


def render_simulator_result(
    sample_msg: str,
    intent: str,
    route_mode: str,
    coach_tip: str,
    options: List[Dict[str, Any]],
    guardrail_warning: str = "",
    model_used: Optional[str] = None,
) -> tuple:
    if route_mode == "zero_token":
        badge = "⚡ 0 توكنز"
    elif model_used and model_used != "zero_token_playbook":
        badge = f"⚡ {esc(model_used)}"
    else:
        badge = "🧠 Gemini"
    lines = [
        f"<b>🧪 نتيجة محاكي الذكاء</b>  |  {badge}",
        f"🏷️ التصنيف: <code>{esc(intent)}</code>",
        "━━━━━━━━━━━━━━━━━━",
        f"<b>رسالة العميل التجريبية:</b>\n<blockquote>{esc(sample_msg, 300)}</blockquote>",
    ]
    if guardrail_warning:
        lines.append(f"<b>{esc(guardrail_warning)}</b>")
    if coach_tip:
        lines.append(f"💡 <b>نصيحة البيع:</b> {esc(coach_tip, 220)}")
    lines.append("")
    for idx, opt in enumerate(options[:3]):
        lines.append(f"<b>{OPTION_TITLES[idx]}</b>\n<blockquote>{esc(opt.get('text', ''), 320)}</blockquote>")
    lines.append("\n<i>(لم يتم إرسال أي رسالة لأي عميل حقيقي)</i>")
    kb = {"inline_keyboard": [
        [{"text": "✏️ علّمه رد أحسن", "callback_data": "sc:sim:teach"}, {"text": "🧪 جرّب رسالة تانية", "callback_data": "sc:nav:test"}],
        [{"text": "🔙 الرئيسية", "callback_data": "sc:nav:home"}],
    ]}
    return "\n".join(lines), kb
