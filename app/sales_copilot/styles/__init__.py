"""
app/sales_copilot/styles — Language detection & tone style prompt cards.
"""

import re
from app.sales_copilot.styles import egyptian_warm, gulf_polite, english_concise

_GULF_MARKERS = (
    "وش", "ايش", "وايش", "إيش", "هلا", "ابي", "أبي", "شلونك", "حياك", "يالغالي", "تكفى",
    "لاهنت", "الله يحييك", "كم السعر يالغالي", "يعطيك العافية", "زين", "ابغى", "أبغى",
)


def detect_language(text: str) -> str:
    """Detect lead language/dialect: 'en', 'ar_gulf', or default 'ar_eg'."""
    if not text:
        return "ar_eg"
    alpha_chars = re.findall(r"[A-Za-z\u0600-\u06FF]", text)
    if alpha_chars:
        ascii_count = sum(1 for c in alpha_chars if "a" <= c.lower() <= "z")
        if ascii_count / len(alpha_chars) > 0.60:
            return "en"
    lowered = text.lower()
    if any(marker in lowered for marker in _GULF_MARKERS):
        return "ar_gulf"
    return "ar_eg"


def get_style_module(lang_code: str):
    if lang_code == "en":
        return english_concise
    if lang_code == "ar_gulf":
        return gulf_polite
    return egyptian_warm
