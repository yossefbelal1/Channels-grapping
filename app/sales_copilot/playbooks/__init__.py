"""
app/sales_copilot/playbooks — Modular, intent-scoped sales playbook snippets.
"""

from app.sales_copilot.playbooks import (
    pinned_templates,
    channel_audit_and_trial,
    admin_onboarding,
    pricing_and_closing,
    objection_handlers,
)


def get_playbook_snippet(intent: str, config_store=None) -> str:
    """Return ONLY the compact relevant rules for the detected intent (low token budget)."""
    intent = (intent or "GENERAL_NEGOTIATION").upper()
    if intent in ("CHANNEL_LINK", "TRIAL_ASK"):
        return channel_audit_and_trial.SNIPPET
    if intent == "ADMIN_ASK":
        return admin_onboarding.SNIPPET
    if intent in ("RATE_CARD_ASK", "PRICE_OBJECTION", "PAYMENT_CLAIM"):
        return pricing_and_closing.SNIPPET
    if intent in ("TRUST_OBJECTION", "AD_FREQUENCY_OBJECTION", "DECLINE_FIRM"):
        return objection_handlers.SNIPPET
    if intent == "HOW_IT_WORKS":
        return channel_audit_and_trial.SNIPPET + "\n" + pricing_and_closing.SNIPPET
    return objection_handlers.SNIPPET + "\n" + pricing_and_closing.SNIPPET
