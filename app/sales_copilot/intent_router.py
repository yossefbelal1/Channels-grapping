"""
app/sales_copilot/intent_router.py
Zero-Token Layer 0 Classifier & Modular Route Selector.
Routes unambiguous turns directly to Tamer's pinned templates ($0 / 0 tokens)
and sends nuanced/objection turns to Gemini Helium ('low' or 'medium').
"""

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from app.sales_copilot.playbooks import get_playbook_snippet, pinned_templates
from app.sales_copilot.styles import detect_language, get_style_module

_ACK_EXACT = {
    "تمام", "تم", "اوك", "أوك", "اوكي", "أوكي", "ماشي", "حاضر", "طيب", "حلو",
    "كويس", "ممتاز", "ok", "okay", "k", "yes", "yep", "sure", "👍", "👌", "❤️", "🤝",
}

_PAYMENT_CLAIM_PATTERNS = (
    r"حولت", r"تم\s*التحويل", r"دفعت", r"تم\s*الدفع", r"ارسلت\s*(?:الفلوس|المبلغ|التحويل)",
    r"بعتلك?\s*(?:الفلوس|المبلغ|التحويل)", r"بايننس\s*بعت", r"paid", r"i\s*sent", r"transfer\s*done",
    r"txid", r"سكرين\s*التحويل", r"إيصال", r"ايصال",
)

_DECLINE_FIRM_PATTERNS = (
    r"مش\s*مهتم", r"لا\s*شكراً?", r"مش\s*عايز", r"مش\s*محتاج", r"متبعتش", r"بلاش\s*تبعت",
    r"وقف\s*(?:ال)?رسايل", r"امسحني", r"احذفني", r"لا\s*ابحث", r"ماليش\s*فيها",
    r"not\s*interested", r"no\s*thanks?", r"stop\s*messaging", r"^\s*stop\s*$",
    r"unsubscribe", r"don'?t\s*contact",
)

_PRICE_OBJECTION_PATTERNS = (
    r"غالي", r"كتير\s*عليا", r"سعر\s*أقل", r"اقل\s*من\s*كده", r"خصم", r"تخفيض", r"ارخص",
    r"مفيش\s*عرض", r"too\s*expensive", r"lower\s*price", r"discount", r"cheaper",
    r"بعشر(?:ة|ه)", r"بـ?\s*10\s*\$", r"بـ?\s*15\s*\$", r"بـ?\s*20\s*\$", r"أسبوعي", r"اسبوعي",
)

_TRUST_OBJECTION_PATTERNS = (
    r"رشق", r"وهمي", r"بوتات", r"نصاب", r"ضمان", r"مضمون", r"أعضاء\s*حقيق", r"حقيقيين",
    r"خايف", r"بعد\s*ما\s*تخلص", r"الدفع\s*بعد", r"هكسب", r"يشتركوا\s*vip", r"fake", r"bots?",
    r"scam", r"guarantee",
)

_AD_FREQ_OBJECTION_PATTERNS = (
    r"الإعلانات\s*كتير", r"الاعلانات\s*كتير", r"بيخرجوا", r"مغادرة", r"زعج", r"يزعج",
    r"بدون\s*اعلان", r"بدون\s*إعلان", r"مش\s*عايز\s*اعلان", r"too\s*many\s*ads", r"no\s*ads",
)

_ADMIN_PATTERNS = (
    r"أدمن", r"ادمن", r"مشرف", r"صلاحيات", r"ارفعك", r"أرفعك", r"admin", r"permissions?",
)

_RATE_CARD_PATTERNS = (
    r"بكام", r"السعر", r"الأسعار", r"الاسعار", r"الباقات", r"التكلفة", r"التكلفه", r"الاسعار",
    r"price", r"pricing", r"rates?", r"how\s*much", r"cost", r"packages?",
)

_HOW_IT_WORKS_PATTERNS = (
    r"الفكرة", r"ازاي", r"إزاي", r"تفاصيل", r"طريقة\s*الشغل", r"يعني\s*ايه", r"يعني\s*إيه",
    r"بتشتغل", r"how\s*it\s*works", r"details", r"explain",
)

_TRIAL_PATTERNS = (
    r"تجرب[ةه]", r"مجاني", r"مجانا", r"مجاناً", r"فترة\s*تجريبية", r"تجريبي", r"free\s*trial", r"trial",
)

_NETWORK_CHANNELS_PATTERNS = (
    r"(?:و?ايش|إيش|اي|ايه|أيه|وش|شو|ما\s*هي)\s*(?:هي\s*)?القنوات",
    r"القنوات\s*(?:اللي|الي|اللى)\s*(?:تشتغل|شغال|عندك|تبعك)",
    r"قنواتك",
    r"فين\s*(?:قنوات|الشبكة|القنوات)",
    r"مجلد\s*القنوات",
    r"أمثلة\s*(?:قنوات|شغل)",
    r"امثلة\s*(?:قنوات|شغل)",
    r"what\s+channels",
    r"your\s+channels",
    r"channel\s*list",
)

_LATE_STAGE_HESITATION_PATTERNS = (
    r"غالي", r"كتير\s*عليا", r"سعر\s*أقل", r"اقل\s*من\s*كده", r"خصم", r"تخفيض", r"ارخص",
    r"هفكر", r"أفكر", r"افكر", r"متردد", r"خايف", r"[أا]خاف", r"مش\s*متأكد", r"مش\s*متاكد",
    r"التفاعل\s*(?:يكون\s*)?ضعيف", r"النتيج[ةه]\s*(?:تكون\s*)?ضعيف",
    r"بشوف\s*(?:و[أا]رد|و[أا]رجع)", r"[أا]رد\s*عليك\s*(?:بعدين|لاحقاً?|لاحقا)",
    r"رشق", r"وهمي", r"بوتات", r"نصاب", r"تجرب[ةه]\s*سيئ", r"اشتغلت\s*معاك\s*قبل",
    r"متدخلش|متخلش|مدخلش",
    r"too\s*expensive", r"think\s*about", r"not\s*sure", r"hesitant", r"fake", r"scam",
    r"free\s*trial", r"تجرب[ةه]\s*مجاني", r"تجرب[ةه]",
)


def compute_allow_trial_offer(
    latest_message: str,
    recent_messages: Optional[List[Dict[str, Any]]] = None,
    deal_facts: Optional[Dict[str, Any]] = None,
    decision_intent: str = "",
    channel_tier: Optional[str] = None,
) -> bool:
    """
    Paid-First Escalation Gate:
    - Always False on WEAK_PREPAID_ONLY channels or when trial_status is used/expired.
    - Always False during initial inquiries, channel requests, and rate-card questions.
    - True ONLY as a late-stage objection/hesitation/trust-doubt fallback (or explicit trial ask).
    """
    facts = deal_facts or {}
    if str(channel_tier or "").upper() == "WEAK_PREPAID_ONLY":
        return False
    if str(facts.get("trial_status") or "").lower() in ("used", "expired"):
        return False

    intent_up = str(decision_intent or "").upper()
    if intent_up in ("PRICE_OBJECTION", "TRUST_OBJECTION", "TRIAL_ASK"):
        return True

    latest_low = (latest_message or "").lower()
    if _matches_any(latest_low, _LATE_STAGE_HESITATION_PATTERNS):
        return True

    # Check only past client (inbound) turns for hesitation/objection cues
    past_objections = facts.get("past_objections") or []
    if past_objections and any(x in ("price", "trust") for x in past_objections):
        return True

    for m in list(recent_messages or [])[-8:]:
        role = str(m.get("sender_role") or m.get("role") or "lead").lower()
        if role not in ("lead", "user", "client", "inbound"):
            continue
        mt = str(m.get("content_text") or m.get("text") or "").lower()
        if _matches_any(mt, _LATE_STAGE_HESITATION_PATTERNS):
            return True

    return False

_CHANNEL_LINK_PATTERN = r"(?:https?://)?t\.me/[A-Za-z0-9_+/]+"

_REFERRAL_CUE_PATTERNS = (
    r"تواصل\s*خاص",
    r"تواصل\s*(?:مع|ويا)",
    r"كلم\s*(?:ال|ده|هذا|@)?",
    r"المدير",
    r"المالك",
    r"ال[أا]دمن",
    r"ال[إا]دارة",
    r"المس[ؤئ]ول",
    r"صاحب\s*القناة",
    r"راسل",
    r"(?:على|ع)\s*الخاص",
    r"\bdm\b",
    r"\bcontact\b",
    r"\bowner\b",
    r"\badmin\b",
    r"\bmanager\b",
    r"reach\s*out",
)

_REFERRAL_HANDLE_RE = re.compile(
    r"(?:@([A-Za-z][A-Za-z0-9_]{3,31})|(?:https?://)?t\.me/([A-Za-z][A-Za-z0-9_]{3,31})(?![A-Za-z0-9_/+]))",
    re.IGNORECASE,
)

_REFERRAL_SKIP_HANDLES = {
    "tamerchatmang_ads_bot",
    "joinchat",
    "addlist",
    "share",
    "proxy",
    "socks",
}


def detect_owner_referral(
    text: str,
    self_handle: str = "tamerads1",
    channel_username: Optional[str] = None,
    current_stage: str = "",
    recent_messages: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Pre-Scrub Owner/Manager Referral Detector.
    Must run BEFORE PIIScrubber masks @username / t.me/<user> links.
    Catches merged turns ('@AYMAN5600\\nتواصل خاص') AND split consecutive lead bubbles.
    """
    combined = (text or "").strip()
    cue_in_text = _matches_any(combined, _REFERRAL_CUE_PATTERNS)

    # Also stitch the immediately preceding consecutive inbound lead messages
    # so split bubbles ('@AYMAN5600' then 'تواصل خاص') are always caught together.
    if recent_messages:
        tail_lead: List[str] = []
        for m in reversed(recent_messages):
            role = str(m.get("sender_role") or m.get("role") or "").lower()
            if role not in ("lead", "user", "client", "inbound"):
                break
            mt = str(m.get("content_text") or m.get("text") or "").strip()
            if mt:
                tail_lead.append(mt)
            if len(tail_lead) >= 3:
                break
        if tail_lead:
            stitched = "\n".join(reversed(tail_lead))
            if combined and combined not in stitched:
                combined = stitched + "\n" + combined
            elif not combined:
                combined = stitched

    if not combined:
        return None

    # Ignore private invite links explicitly (t.me/+... / joinchat)
    excluded = set(_REFERRAL_SKIP_HANDLES)
    if self_handle:
        excluded.add(self_handle.strip().lstrip("@").lower())
    if channel_username:
        excluded.add(channel_username.strip().lstrip("@").lower())

    candidate_handle: Optional[str] = None
    for m in _REFERRAL_HANDLE_RE.finditer(combined):
        raw_h = (m.group(1) or m.group(2) or "").strip()
        low_h = raw_h.lower()
        if not low_h or low_h in excluded:
            continue
        candidate_handle = raw_h
        break

    if not candidate_handle:
        return None

    cue_matched = cue_in_text or _matches_any(combined, _REFERRAL_CUE_PATTERNS)
    residual_words = re.sub(r"https?://\S+|t\.me/\S+|@[A-Za-z0-9_]+", "", combined, flags=re.IGNORECASE).strip().split()
    stage_up = str(current_stage or "").upper()
    is_standalone = len(residual_words) <= 3 and stage_up in ("", "POST_OFFER", "PITCH_SENT", "INQUIRY")

    if cue_matched or is_standalone:
        return {
            "referred_handle": candidate_handle,
            "cue_matched": bool(cue_matched),
            "combined_text": combined,
        }
    return None


def _matches_any(text: str, patterns: tuple) -> bool:
    return any(re.search(p, text, flags=re.IGNORECASE) for p in patterns)


@dataclass
class RouteDecision:
    intent: str
    language: str
    route_mode: str          # "zero_token" | "llm_low" | "llm_medium"
    thinking_level: str      # "none" | "low" | "medium"
    style_prompt: str
    playbook_snippet: str
    reason: str = ""


class IntentRouter:
    """Layer 0 pure-Python router selecting style + playbook + LLM thinking budget."""

    def __init__(self, config_store=None):
        self.config_store = config_store

    def route(self, text: str, has_photo: bool = False) -> RouteDecision:
        cleaned = (text or "").strip()
        lang = detect_language(cleaned)
        style_mod = get_style_module(lang)

        intent, route_mode, thinking_level, reason = self._classify(cleaned, has_photo=has_photo)
        snippet = get_playbook_snippet(intent, self.config_store)

        return RouteDecision(
            intent=intent,
            language=lang,
            route_mode=route_mode,
            thinking_level=thinking_level,
            style_prompt=style_mod.STYLE_PROMPT,
            playbook_snippet=snippet,
            reason=reason,
        )

    def _classify(self, text: str, has_photo: bool = False):
        """100% AI routing: every intent goes to Gemini using tamer_sales_skill.md."""
        lower = text.lower().strip()

        if _matches_any(lower, _PAYMENT_CLAIM_PATTERNS):
            return ("PAYMENT_CLAIM", "llm_low", "low", "payment claim detected")

        if has_photo and not text:
            return ("PAYMENT_CLAIM", "llm_low", "low", "photo relayed directly to owner")

        if _matches_any(lower, _DECLINE_FIRM_PATTERNS):
            return ("DECLINE_FIRM", "zero_token_reject", "none", "explicit firm rejection (0 tokens)")

        # Objections get 'medium' thinking budget
        if _matches_any(lower, _PRICE_OBJECTION_PATTERNS):
            return ("PRICE_OBJECTION", "llm_medium", "medium", "price negotiation / objection")

        if _matches_any(lower, _TRUST_OBJECTION_PATTERNS):
            return ("TRUST_OBJECTION", "llm_medium", "medium", "trust / fake / guarantee objection")

        if _matches_any(lower, _AD_FREQ_OBJECTION_PATTERNS):
            return ("AD_FREQUENCY_OBJECTION", "llm_medium", "medium", "ad frequency objection")

        if _matches_any(lower, _NETWORK_CHANNELS_PATTERNS):
            return ("NETWORK_CHANNELS_ASK", "llm_low", "low", "lead asked about our channels/network")

        # Direct asks now also go through Gemini AI for natural human replies
        if _matches_any(lower, _RATE_CARD_PATTERNS) and len(lower.split()) <= 10:
            return ("RATE_CARD_ASK", "llm_low", "low", "direct rate card ask")

        if _matches_any(lower, _HOW_IT_WORKS_PATTERNS) and len(lower.split()) <= 10:
            return ("HOW_IT_WORKS", "llm_low", "low", "direct explanation ask")

        if _matches_any(lower, _TRIAL_PATTERNS) and len(lower.split()) <= 10:
            return ("TRIAL_ASK", "llm_low", "low", "direct trial ask")

        if re.search(_CHANNEL_LINK_PATTERN, text, flags=re.IGNORECASE):
            return ("CHANNEL_LINK", "llm_low", "low", "lead sent channel link")

        if _matches_any(lower, _ADMIN_PATTERNS):
            return ("ADMIN_ASK", "llm_low", "low", "admin permission question")

        # Short ack-only messages (1-2 tokens)
        norm_ack = re.sub(r"[.!؟?,،\s]+", " ", lower).strip()
        if norm_ack in _ACK_EXACT:
            return ("ACK_ONLY", "llm_low", "low", "short acknowledgement")

        return ("GENERAL_NEGOTIATION", "llm_low", "low", "nuanced conversation turn")

    def build_zero_token_output(
        self,
        decision: RouteDecision,
        note_prefix: str = "",
    ) -> Dict[str, Any]:
        """Build structured BrainOutput-compatible dict without calling Gemini."""
        bundle = pinned_templates.build_zero_token_bundle(
            intent=decision.intent,
            language=decision.language,
            config_store=self.config_store,
        )
        coach_tip = bundle["coach_tip"]
        if note_prefix:
            coach_tip = f"{note_prefix} {coach_tip}".strip()

        options: List[Dict[str, Any]] = []
        for opt in bundle["options"][:3]:
            options.append({
                "text": str(opt.get("text", "")).strip(),
                "action_tag": str(opt.get("action_tag", "NONE")).upper(),
                "should_pin": bool(opt.get("should_pin", False)),
            })

        return {
            "detected_intent": decision.intent,
            "suggested_stage": bundle["suggested_stage"],
            "updated_summary": "",
            "coach_tip": coach_tip,
            "options": options,
            "route_mode": "zero_token",
            "model_used": "zero_token_playbook",
            "thinking_level": "none",
            "input_tokens": 0,
            "cached_tokens": 0,
            "output_tokens": 0,
            "estimated_cost_usd": 0.0,
        }
