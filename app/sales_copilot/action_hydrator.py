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

_RAW_TRC20_RE = re.compile(r"\bT[1-9A-HJ-NP-Za-km-z]{33}\b")
_RAW_EVM_RE = re.compile(r"\b0x[a-fA-F0-9]{40}\b")
_RAW_PAY_ID_RE = re.compile(r"(?:pay\s*id|binance\s*id|بايننس\s*آي?\s*دي)\s*[:#]?\s*\d{6,12}", re.IGNORECASE)

# Explicit USD amounts ONLY (ignores member counts like "20-50 عضو" or "15 دقيقة" or "50%")
_USD_AMOUNT_RE = re.compile(r"(?:\$\s*(\d+(?:\.\d+)?))|(\d+(?:\.\d+)?)\s*(?:\$|usd|دولار)", re.IGNORECASE)

# Explicit EGP amounts (e.g. "400 جنيه", "350 EGP", "450 ج")
_EGP_AMOUNT_RE = re.compile(r"(\d{2,5})\s*(?:جنيه|جنية|egp|ج\.?م\.?|ج(?=\s|$|[.,!،]))", re.IGNORECASE)

_DEPRECATED_PATTERNS = (
    (re.compile(r"أول\s*شهر\s*مجان|اول\s*شهر\s*مجان|شهر\s*مجاني", re.IGNORECASE), "عرض قديم ملغى: شهر مجاني"),
    (re.compile(r"\b0\.00\s*\$|\$\s*0\.00\b", re.IGNORECASE), "عرض قديم ملغى: 0.00$"),
    (re.compile(r"تجرب[ةه]\s*(?:لمدة\s*)?(?:أسبوعين|اسبوعين)", re.IGNORECASE), "عرض قديم ملغى: تجربة أسبوعين"),
    (re.compile(r"(?:نشر\s*خارجي|خارجي).{0,20}(?:30\s*\$|\$\s*30|30\s*دولار)", re.IGNORECASE), "سعر خارجي قديم ملغى ($30)"),
)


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

        return res

    def validate_options(self, options: List[Dict]) -> ValidationResult:
        combined = ValidationResult()
        for idx, opt in enumerate(options, start=1):
            r = self.validate_text(str(opt.get("text", "")))
            if r.warnings:
                combined.is_safe_for_autopilot = False
                for w in r.warnings:
                    combined.warnings.append(f"خيار {idx}: {w}")
        return combined

    def hydrate_action_bubble(self, action_tag: str) -> Optional[str]:
        """Return locked .env secondary bubble text if configured for this action_tag."""
        if not self.config_store:
            return None
        return self.config_store.get_env_action_template(action_tag)
