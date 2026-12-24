"""
app/sales_copilot/action_hydrator.py
Deterministic Financial, Confidentiality & Price-Floor Guardrail Layer.
Validates options against:
  - USD price floor ($30 Exchange / $50 External)
  - Weekly EGP floor (520 EGP/week minimum)
  - Raw crypto wallet / Pay ID leaks
  - Deprecated offers (0.00$, first month free, 2-week trial, $30 external)
  - AutoTele confidentiality rule (never mention AutoTele / أوتوتيلي)
And deterministically hydrates locked .env payment/admin templates as 2nd bubbles.
"""

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from app.sales_copilot.config_store import PERMANENT_NETWORK_FOLDER_URL

_RAW_TRC20_RE = re.compile(r"\bT[1-9A-HJ-NP-Za-km-z]{33}\b")
_RAW_EVM_RE = re.compile(r"\b0x[a-fA-F0-9]{40}\b")
_RAW_PAY_ID_RE = re.compile(r"(?:pay\s*id|binance\s*id|بايننس\s*آي?\s*دي)\s*[:#]?\s*\d{6,12}", re.IGNORECASE)

# Explicit USD amounts ONLY (ignores member counts like "20-50 عضو" or "15 دقيقة" or "50%")
_USD_AMOUNT_RE = re.compile(r"(?:\$\s*(\d+(?:\.\d+)?))|(\d+(?:\.\d+)?)\s*(?:\$|usd|دولار)", re.IGNORECASE)

# Explicit EGP amounts (e.g. "400 جنيه", "350 EGP", "450 ج")
_EGP_AMOUNT_RE = re.compile(r"(\d{2,5})\s*(?:جنيه|جنية|egp|ج\.?م\.?|ج(?=\s|$|[.,!،]))", re.IGNORECASE)

_DEPRECATED_PATTERNS = (
    (re.compile(r"\b0\.00\s*\$|\$\s*0\.00\b", re.IGNORECASE), "عرض قديم ملغى: 0.00$"),
    (re.compile(r"(?:نشر\s*خارجي|خارجي).{0,20}(?:30\s*\$|\$\s*30|30\s*دولار)", re.IGNORECASE), "سعر خارجي قديم ملغى ($30)"),
)

_NO_ADMIN_RE = re.compile(
    r"(?:بدون\s*[أا]دمن|من\s*غير\s*(?:ما\s*ترفعني\s*)?[أا]دمن|مش\s*(?:محتاج|لازم)\s*[أا]دمن|"
    r"no\s+admin\s+needed|without\s+(?:making\s+me\s+)?admin)",
    re.IGNORECASE,
)

_VAGUE_EXTERNAL_ADMIN_RE = re.compile(
    r"(?:ابعتلي|هات|بعتلي)\s+الصلاحيات",
    re.IGNORECASE,
)

_EXTERNAL_POST_EXCEPTION_RE = re.compile(
    r"(?:ما\s*عدا\s*النشر|عدا\s*النشر|[إا]لا\s*النشر|لحد\s*النشر|except\s+posting)",
    re.IGNORECASE,
)

_PREMATURE_ACTIVATION_RE = re.compile(
    r"(?:تم\s*التفعيل|بدأنا\s*النشر|بدانا\s*النشر|شغلنا\s*ال[إا]علان|هنبد[أا]\s*النشر\s*حال|"
    r"جار[يٍ]?\s*التفعيل|campaign\s+is\s+live|activated\s+your\s+campaign|started\s+posting\s+now)",
    re.IGNORECASE,
)


def compute_post_agreement_handoff(
    deal_facts: Optional[dict],
    channel_known: bool = False,
    owner_in_channel: bool = False,
) -> dict:
    """
    Deterministic post-agreement handoff policy:
      - Not agreed yet -> requires_handoff=False.
      - Agreed & external paid posting & payment NOT verified_by_human:
          * ALWAYS requires_manual_approval=True (NEVER auto-send / NEVER auto-confirm activation!).
          * If owner not in channel & channel unknown -> REQUEST_CHANNEL_LINK (mention 0-permission admin + prepaid).
          * If owner not in channel & channel known -> REQUEST_ADMIN_EXTERNAL_PREPAID (0 permissions + prepaid gate).
          * If owner in channel -> AWAITING_PREPAID_VERIFICATION.
      - Agreed & exchange (تبادل):
          * If owner not in channel & channel unknown -> REQUEST_CHANNEL_LINK (post+delete admin + confirm schedule).
          * If owner not in channel & channel known -> REQUEST_ADMIN_EXCHANGE (post+delete admin + confirm schedule).
          * If owner in channel -> READY_TO_ACTIVATE (confirm schedule/terms).
    """
    df = deal_facts if isinstance(deal_facts, dict) else {}
    ag_status = str(df.get("agreement_status") or "negotiating").lower().strip()
    if ag_status != "accepted":
        return {
            "requires_handoff": False,
            "deal_type": str(df.get("deal_type") or ""),
            "requires_manual_approval": False,
            "handoff_action": "NONE",
            "prompt_directive_ar": "",
        }

    terms = str(df.get("agreed_terms") or "")
    raw_type = str(df.get("deal_type") or "").lower().strip()
    if raw_type in ("external", "paid_external") or "خارجي" in terms or "external" in terms.lower():
        deal_type = "external"
    elif raw_type == "exchange" or "تبادل" in terms or "exchange" in terms.lower():
        deal_type = "exchange"
    else:
        deal_type = raw_type

    pay_status = str(df.get("payment_status") or "none").lower().strip()
    ch_known = bool(channel_known or df.get("channel_shared") or df.get("public_channel_shared") or df.get("invite_link_shared"))
    in_ch = bool(owner_in_channel or df.get("owner_in_channel") or str(df.get("admin_status") or "").lower() == "granted")
    sched = str(df.get("agreed_schedule") or "").strip()

    if deal_type == "external":
        prepaid_ok = pay_status == "verified_by_human"
        if not prepaid_ok:
            if not in_ch and not ch_known:
                return {
                    "requires_handoff": True,
                    "deal_type": "external",
                    "requires_manual_approval": True,
                    "handoff_action": "REQUEST_CHANNEL_LINK",
                    "prompt_directive_ar": (
                        "تم الاتفاق على نشر خارجي مدفوع ولم يُؤكَّد الدفع المقدم بعد ولم نكن داخل القناة. "
                        "اطلب رابط/يوزر القناة وأبلغه برفعك أدمن مع قفل كل الصلاحيات 100% (صفر صلاحيات: بدون نشر أو حذف أو تعديل)، "
                        "ووضّح إن التفعيل يبدأ بعد تأكيد الدفع المقدم فقط (ممنوع تماماً قول تم التفعيل أو بدأنا النشر)."
                    ),
                }
            if not in_ch and ch_known:
                return {
                    "requires_handoff": True,
                    "deal_type": "external",
                    "requires_manual_approval": True,
                    "handoff_action": "REQUEST_ADMIN_EXTERNAL_PREPAID",
                    "prompt_directive_ar": (
                        "تم الاتفاق على نشر خارجي مدفوع، القناة معروفة لكن لسه مش أدمن فيها، ولم يُؤكَّد الدفع المقدم بعد. "
                        "اطلب رفعه أدمن مع قفل كل الصلاحيات 100% (صفر صلاحيات: لا نشر ولا حذف ولا تعديل)، "
                        "ووضّح إن التفعيل يبدأ فور تأكيد الدفع المقدم فقط (ممنوع تأكيد التفعيل قبل الدفع)."
                    ),
                }
            return {
                "requires_handoff": True,
                "deal_type": "external",
                "requires_manual_approval": True,
                "handoff_action": "AWAITING_PREPAID_VERIFICATION",
                "prompt_directive_ar": (
                    "نشر خارجي مدفوع — الدفع المقدم لم يُؤكَّد بشرياً بعد. "
                    "ممنوع تأكيد التفعيل أو بدء النشر قبل التحقق من الدفع المقدم."
                ),
            }
        return {
            "requires_handoff": True,
            "deal_type": "external",
            "requires_manual_approval": False,
            "handoff_action": "READY_TO_ACTIVATE",
            "prompt_directive_ar": "تم تأكيد الدفع المقدم للنشر الخارجي — أكّد بدء التنفيذ بهدوء.",
        }

    # Exchange (تبادل) or unspecified agreed deal
    sched_note = f" (الجدول المسجّل: {sched})" if sched else " واسأل لتثبيت الموعد/عدد الإعلانات اليومي"
    if not in_ch and not ch_known:
        return {
            "requires_handoff": True,
            "deal_type": deal_type or "exchange",
            "requires_manual_approval": False,
            "handoff_action": "REQUEST_CHANNEL_LINK",
            "prompt_directive_ar": (
                f"تم الاتفاق على التبادل ولسه مش موجود في قناة العميل. اطلب رابط/يوزر القناة "
                f"ورفعك أدمن بصلاحية النشر والحذف فقط (بدون صلاحيات إضافية){sched_note}."
            ),
        }
    if not in_ch and ch_known:
        return {
            "requires_handoff": True,
            "deal_type": deal_type or "exchange",
            "requires_manual_approval": False,
            "handoff_action": "REQUEST_ADMIN_EXCHANGE",
            "prompt_directive_ar": (
                f"تم الاتفاق على التبادل والقناة معروفة لكن لسه مش أدمن فيها. اطلب رفعك أدمن "
                f"بصلاحية النشر والحذف فقط{sched_note}."
            ),
        }
    return {
        "requires_handoff": True,
        "deal_type": deal_type or "exchange",
        "requires_manual_approval": False,
        "handoff_action": "READY_TO_ACTIVATE",
        "prompt_directive_ar": f"أنت بالفعل داخل القناة كأدمن — أكّد شروط التبادل والجدول{sched_note}.",
    }

_FREE_TRIAL_RE = re.compile(
    r"(?:فترة\s*تجريبية|تجربة\s*مجاني|شهر\s*مجان|أسبوع\s*مجان|free\s*trial)",
    re.IGNORECASE,
)

# Block ONLY explicit internal system/enum tokens (allows real trading symbols like XAU_USD, BTC_USDT, EUR_USD, USDT, TRC20, VIP)
_INTERNAL_ENUM_LEAK_RE = re.compile(
    r"\b(?:ACCOUNT_MGMT|VIP_SIGNALS|GOLD_XAU|COPY_TRADING|FUNDED_ACCOUNTS|"
    r"STRONG_FREE_MONTH_ELIGIBLE|MEDIUM_WEEK_TRIAL_ONLY|WEAK_PREPAID_ONLY|"
    r"TIER_[A-D]|P[0-4]|REQUEST_ADMIN_[A-Z_]+|SEND_BINANCE_[A-Z_]+|"
    r"ALERT_TAMER_[A-Z_]+|MARK_DECLINED|SEND_NETWORK_FOLDER)\b"
)

_UNAUTH_DISCOUNT_RE = re.compile(
    r"(?:نص\s*السعر|نصف\s*السعر|خصم\s*(?:[3-9]\d|100)\s*%|ادفع\s*بعد\s*النتيج|"
    r"الدفع\s*بعد\s*النتيج|pay\s*after\s*results|50%\s*off)",
    re.IGNORECASE,
)

_UNVERIFIED_GUARANTEE_RE = re.compile(
    r"(?:[أا]ضمن\s*لك|بنضمن(?:\s*لك)?|نضمن\s*لك|مضمون\s*100\s*%|guaranteed\s+\d+\s*(?:members?|subs?|subscribers?))",
    re.IGNORECASE,
)

_AWKWARD_ADMIN_PHRASE_RE = re.compile(r"ابعتلي\s+[أا]رفعني", re.IGNORECASE)

_BANNED_CHEESY_EMOJIS_RE = re.compile(r"[🤝❤️❤🔥🚀]+")

_MIXED_SCRIPT_GLITCH_RE = re.compile(
    r"[\u0621-\u063A\u0641-\u064A]+[a-z]{2,}|[a-z]{2,}[\u0621-\u063A\u0641-\u064A]+"
)

_META_COACHING_LEAK_RE = re.compile(
    r"(?:احسن\s+المره\s+دي|المره\s+دي\s+بس\s+بلاش|بلاش\s+\S+(?:\s+\S+){0,2}\s+دي\b|"
    r"قوله\s+كنت\s+موقف|ازاي\s+تكتب|دي\s+غباء|باين\s+اوي\s+انها\s+ai|"
    r"internal_coach_directive|توجيهك\s+ل?\s*gemini)",
    re.IGNORECASE,
)

_AR_STOP_WORDS = {
    "في", "من", "علي", "على", "الي", "الى", "إلى", "عن", "مع", "ده", "دي", "دا",
    "اللي", "ان", "إن", "لا", "مش", "بس", "او", "أو", "ولا", "يا", "و", "لو",
    "كل", "هو", "هي", "انا", "أنا", "انت", "إنت", "ده", "عشان", "لان", "لأن",
}


def _norm_ar_for_leak(text: str) -> str:
    t = (text or "").lower()
    t = re.sub(r"[أإآ]", "ا", t)
    t = t.replace("ة", "ه").replace("ى", "ي")
    t = re.sub(r"[\u064B-\u0652\u0640]", "", t)
    t = re.sub(r"[^\w\u0621-\u064A\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def detect_coaching_leak(reply_text: str, owner_raw_feedback: Optional[str] = None) -> Optional[str]:
    """
    Deterministically detect if a client-facing reply leaked/echoed the owner's raw coaching text
    or meta-feedback phrases. Returns a concise Arabic reason string if leaked, else None.
    """
    norm_reply = _norm_ar_for_leak(reply_text)
    if not norm_reply:
        return None

    m_meta = _META_COACHING_LEAK_RE.search(norm_reply)
    if m_meta:
        return f"عبارة توجيه داخلي ({m_meta.group(0)})"

    if owner_raw_feedback and str(owner_raw_feedback).strip():
        norm_owner = _norm_ar_for_leak(owner_raw_feedback)
        if len(norm_owner) >= 12 and norm_owner in norm_reply:
            return "تطابق مباشر مع نص توجيه المالك"
        o_tokens = norm_owner.split()
        r_tokens = norm_reply.split()
        if len(o_tokens) >= 3 and len(r_tokens) >= 3:
            r_trigrams = {tuple(r_tokens[i : i + 3]) for i in range(len(r_tokens) - 2)}
            for i in range(len(o_tokens) - 2):
                tri = tuple(o_tokens[i : i + 3])
                if tri in r_trigrams and any(len(w) >= 4 for w in tri):
                    return f"تكرار جزء من توجيه المالك ({' '.join(tri)})"
        o_content = {w for w in o_tokens if len(w) >= 3 and w not in _AR_STOP_WORDS}
        r_content = {w for w in r_tokens if len(w) >= 3 and w not in _AR_STOP_WORDS}
        if len(o_content) >= 4:
            overlap = len(o_content & r_content) / len(o_content)
            if overlap >= 0.55:
                return f"تشابه مرتفع مع توجيه المالك ({int(round(overlap * 100))}%)"
    return None

_BANNED_AI_CLICHES_RE = re.compile(
    r"(?:متخصصة\s*جداً|متخصصة\s*جدا|أعضاء\s*متفاعلين\s*صح|اعضاء\s*متفاعلين\s*صح|"
    r"هتشوف\s*الشغل\s*المختلف\s*على\s*أصله|الشغل\s*المختلف\s*على\s*أصله)",
    re.IGNORECASE,
)


def clean_awkward_admin_phrasing(text: str) -> str:
    """Fix stitched 'ابعتلي ارفعني أدمن' artifacts cleanly into 'ارفعني أدمن'."""
    if not text:
        return text
    cleaned = re.sub(r"ابعتلي\s+(?=[أا]رفعني)", "", text)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def format_network_folder_url_isolated(text: str, url: str = PERMANENT_NETWORK_FOLDER_URL) -> str:
    """Ensure the permanent network folder URL sits on its own clean line with zero attached punctuation."""
    if not text or not url:
        return text
    pat = re.compile(rf"[ \t(\[\{{\"«]*({re.escape(url)})[ \t.,;:!?،؛)\]\}}\"»]*", re.IGNORECASE)
    if not pat.search(text):
        return text
    out_lines: List[str] = []
    for line in text.splitlines():
        if re.search(re.escape(url), line, re.IGNORECASE):
            for p in pat.split(line):
                seg = p.strip()
                if not seg:
                    continue
                if seg.lower() == url.lower():
                    out_lines.append(url)
                else:
                    seg_clean = seg.rstrip(".,;،؛")
                    if seg_clean:
                        out_lines.append(seg_clean)
        else:
            out_lines.append(line.strip())
    return "\n".join(ln for ln in out_lines if ln).strip()


def clean_ai_tone_artifacts(text: str, network_url: Optional[str] = None) -> str:
    """Remove awkward admin phrasing, banned cheesy emojis (🤝 ❤️ 🔥 🚀), and isolate network folder URL."""
    if not text:
        return text
    cleaned = clean_awkward_admin_phrasing(text)
    cleaned = _BANNED_CHEESY_EMOJIS_RE.sub("", cleaned)
    # Collapse extra spaces per line while preserving newlines
    lines = [re.sub(r"[ \t]{2,}", " ", ln).strip() for ln in cleaned.splitlines()]
    joined = "\n".join(ln for ln in lines if ln).strip()
    return format_network_folder_url_isolated(joined, url=network_url or PERMANENT_NETWORK_FOLDER_URL)


@dataclass
class ValidationResult:
    warnings: List[str] = field(default_factory=list)
    is_safe_for_autopilot: bool = True

    @property
    def warning_badge(self) -> str:
        if not self.warnings:
            return ""
        deduped = list(dict.fromkeys(self.warnings))
        return " | ".join(f"⚠️ {w}" for w in deduped)


class ActionHydrator:
    def __init__(self, config_store=None):
        self.config_store = config_store

    def _floors(self) -> Dict[str, int]:
        if self.config_store is not None:
            return self.config_store.get_price_floor()
        return {
            "exchange_min_usd": 30,
            "external_min_usd": 50,
            "weekly_fallback_min_egp": 520,
        }

    def _forbidden_terms(self) -> List[str]:
        if self.config_store is not None:
            return self.config_store.get_forbidden_terms()
        return ["autotele", "اوتوتيلي", "أوتوتيلي", "اوتو تيلي", "أوتو تيلي"]

    def validate_text(self, text: str) -> ValidationResult:
        res = ValidationResult()
        if not text:
            return res

        floors = self._floors()
        min_usd = floors["exchange_min_usd"]
        min_egp = floors["weekly_fallback_min_egp"]
        lower = text.lower()

        # 1. AutoTele confidentiality check
        for term in self._forbidden_terms():
            if term in lower:
                res.warnings.append(f"مخالف للسرية: ذكر كلمة محظورة ({term})")
                res.is_safe_for_autopilot = False

        # 2. Raw crypto wallet / Pay ID leak check
        if _RAW_TRC20_RE.search(text) or _RAW_EVM_RE.search(text) or _RAW_PAY_ID_RE.search(text):
            res.warnings.append("تم رصد عنوان محفظة/Pay ID مكتوب داخل النص (ممنوع)")
            res.is_safe_for_autopilot = False

        # 3. Deprecated offers check
        for pattern, label in _DEPRECATED_PATTERNS:
            if pattern.search(text):
                res.warnings.append(label)
                res.is_safe_for_autopilot = False

        # 4. USD price floor check (strictly ignores member counts / durations / %)
        for m in _USD_AMOUNT_RE.finditer(text):
            raw_val = m.group(1) or m.group(2)
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                continue
            if 0 < val < min_usd:
                res.warnings.append(f"سعر أقل من الأرضية (${raw_val} < ${min_usd})")
                res.is_safe_for_autopilot = False

        # 5. Weekly EGP price floor check
        for m in _EGP_AMOUNT_RE.finditer(text):
            try:
                egp_val = int(m.group(1))
            except (TypeError, ValueError):
                continue
            if 0 < egp_val < min_egp:
                res.warnings.append(f"سعر أسبوعي أقل من الحد الأدنى ({egp_val} جنيه < {min_egp} جنيه)")
                res.is_safe_for_autopilot = False

        # 6. Mandatory Admin Guard (HARD-BLOCK any "no admin needed" claim)
        if _NO_ADMIN_RE.search(text):
            res.warnings.append("مخالف لقاعدة الأدمن الإلزامي: لا يُسمح باقتراح الشغل بدون أدمن")
            res.is_safe_for_autopilot = False

        # 7. Internal Enum Leak Guard (NEVER let ACCOUNT_MGMT, VIP_SIGNALS, TIER_A, etc. reach clients)
        enum_hits = _INTERNAL_ENUM_LEAK_RE.findall(text)
        if enum_hits:
            res.warnings.append(f"تسريب رمز داخلي للنظام في رد العميل ({', '.join(dict.fromkeys(enum_hits))})")
            res.is_safe_for_autopilot = False

        # 8. Text-Level Commercial Commitment Guards (runs regardless of action_tag, even NONE)
        if _UNAUTH_DISCOUNT_RE.search(text):
            res.warnings.append("خصم أو وعد دفع غير مصرح به في نص الرد")
            res.is_safe_for_autopilot = False
        if _UNVERIFIED_GUARANTEE_RE.search(text):
            res.warnings.append("وعد ضمان أرقام غير متحقق منه في نص الرد")
            res.is_safe_for_autopilot = False

        if _AWKWARD_ADMIN_PHRASE_RE.search(text):
            res.warnings.append("صياغة غير طبيعية: ابعتلي ارفعني (استخدم ارفعني أدمن مباشرة)")

        if _BANNED_AI_CLICHES_RE.search(text):
            res.warnings.append("صياغة AI مرفوضة: عبارة تسويقية مكررة")
            res.is_safe_for_autopilot = False

        mixed_hits = _MIXED_SCRIPT_GLITCH_RE.findall(text)
        if mixed_hits:
            res.warnings.append(f"تشويه إملائي مختلط (عربي/لاتيني): {', '.join(dict.fromkeys(mixed_hits))}")
            res.is_safe_for_autopilot = False

        leak_reason = detect_coaching_leak(text)
        if leak_reason:
            res.warnings.append(f"تسريب توجيه المالك داخل رد العميل: {leak_reason}")
            res.is_safe_for_autopilot = False

        net_url = (
            self.config_store.get_network_folder_url()
            if self.config_store and hasattr(self.config_store, "get_network_folder_url")
            else PERMANENT_NETWORK_FOLDER_URL
        )
        if net_url and net_url.lower() in text.lower():
            for line in text.splitlines():
                if net_url.lower() in line.lower() and line.strip() != net_url:
                    res.warnings.append("رابط مجلد القنوات يجب أن يكون في سطر منفصل بدون علامات ترقيم ملاصقة")
                    res.is_safe_for_autopilot = False
                    break

        return res

    def validate_options(self, options: List[Dict]) -> ValidationResult:
        combined = ValidationResult()
        for idx, opt in enumerate(options, start=1):
            txt = str(opt.get("text", ""))
            tag = str(opt.get("action_tag", "NONE") or "NONE").upper()
            r = self.validate_text(txt)
            if tag == "REQUEST_ADMIN_EXTERNAL" and _VAGUE_EXTERNAL_ADMIN_RE.search(txt):
                if "قفل" not in txt and "كل الصلاحيات" not in txt:
                    r.warnings.append("صياغة مبهمة للنشر الخارجي — يجب طلب قفل كل الصلاحيات حتى النشر")
                    r.is_safe_for_autopilot = False
            if (tag == "REQUEST_ADMIN_EXTERNAL" or "خارجي" in txt or "external" in txt.lower()) and _EXTERNAL_POST_EXCEPTION_RE.search(txt):
                r.warnings.append("مخالف للنشر الخارجي: يجب قفل كل الصلاحيات 100% بدون استثناء النشر")
                r.is_safe_for_autopilot = False
            if r.warnings:
                combined.is_safe_for_autopilot = False
                for w in r.warnings:
                    combined.warnings.append(f"خيار {idx}: {w}")
        return combined

    def enforce_option_guards(
        self,
        options: List[Dict],
        deal_facts: Optional[Dict] = None,
        channel_tier: Optional[str] = None,
        prepaid_only_strict: bool = False,
        allow_trial_offer: Optional[bool] = None,
        owner_raw_feedback: Optional[str] = None,
    ) -> ValidationResult:
        """
        Programmatically enforce hard business guards directly on generated options:
          1) No Premature Payment / External Admin: downgrade unless agreement_status == 'accepted'
          2) Strict External Wording: flag vague 'ابعتلي الصلاحيات' & 'ما عدا النشر'
          3) Mandatory Admin: block 'بدون أدمن' claims
          4) Text-Level Free Trial Block (even under action_tag=NONE) when allow_trial_offer=False or WEAK/prepaid_only_strict/used/expired
          5) Confidentiality / Wallet / Price floors / Internal Enum leaks / Banned AI clichés
        """
        facts = deal_facts or {}
        agreement_status = str(facts.get("agreement_status") or "negotiating").lower()
        trial_status = str(facts.get("trial_status") or "not_offered").lower()
        forbid_trial = bool(
            (allow_trial_offer is False)
            or prepaid_only_strict
            or str(channel_tier or "").upper() == "WEAK_PREPAID_ONLY"
            or trial_status in ("used", "expired")
        )
        res = self.validate_options(options)

        for idx, opt in enumerate(options, start=1):
            tag = str(opt.get("action_tag", "NONE") or "NONE").upper()
            txt = str(opt.get("text", ""))
            if tag == "SEND_BINANCE_PAYMENT" and agreement_status != "accepted":
                opt["action_tag"] = "NONE"
                res.warnings.append(f"خيار {idx}: تم حظر إرسال الدفع قبل تأكيد الاتفاق على السعر")
                res.is_safe_for_autopilot = False
            elif tag == "REQUEST_ADMIN_EXTERNAL" and agreement_status != "accepted":
                opt["action_tag"] = "NONE"
                res.warnings.append(f"خيار {idx}: تم حظر طلب أدمن النشر الخارجي قبل تأكيد الاتفاق على السعر")
                res.is_safe_for_autopilot = False
            if forbid_trial and _FREE_TRIAL_RE.search(txt):
                reason = "allow_trial_offer=False — البيع المدفوع أولاً" if allow_trial_offer is False else "prepaid_only / تجربة مستهلكة"
                res.warnings.append(f"خيار {idx}: ممنوع عرض تجربة مجانية ({reason})")
                res.is_safe_for_autopilot = False
            terms_str = str(facts.get("agreed_terms") or "")
            d_type = str(facts.get("deal_type") or "").lower()
            pay_st = str(facts.get("payment_status") or "none").lower()
            is_unverified_external = (d_type == "external" or "خارجي" in terms_str) and pay_st != "verified_by_human"
            if is_unverified_external and _PREMATURE_ACTIVATION_RE.search(txt):
                res.warnings.append(f"خيار {idx}: ممنوع تأكيد تفعيل/بدء النشر الخارجي قبل التحقق من الدفع المقدم")
                res.is_safe_for_autopilot = False
            leak_reason = detect_coaching_leak(txt, owner_raw_feedback=owner_raw_feedback)
            if leak_reason:
                msg = f"خيار {idx}: تسريب توجيه المالك داخل رد العميل ({leak_reason})"
                if msg not in res.warnings:
                    res.warnings.append(msg)
                res.is_safe_for_autopilot = False
        return res

    def hydrate_action_bubble(self, action_tag: str) -> Optional[str]:
        """Return locked .env secondary bubble text if configured for this action_tag."""
        if not self.config_store:
            return None
        return self.config_store.get_env_action_template(action_tag)
