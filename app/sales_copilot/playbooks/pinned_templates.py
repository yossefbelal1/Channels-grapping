"""
app/sales_copilot/playbooks/pinned_templates.py
Tamer's 5 verbatim approved pinned templates + Zero-Token 3-option builders.
"""

from typing import Dict, List, Any

DEFAULT_TEMPLATES: Dict[str, str] = {
    "template_1_rate_card_full": (
        "السلام عليكم ورحمة الله وبركاته\n\n"
        "انا تامر معلن تبادل اقدر امنحك اعضاء حقيقين مهتمين بالتداول و اداراة الحسابات\n\n"
        "تبادل\n"
        "30$ 150-200 عضو\n"
        "50$ 400-500 عضو\n\n"
        "نشر خارجي\n"
        "50$ 150-200 عضو\n"
        "90$ 400-500 عضو\n\n"
        "لو حابب نبدء شغل مع بعض عرفني و نبدء ان شاء الله\n\n"
        "الفترة المجانية اسبوع ان شاء الله.\n"
        "التبادل الخارجي يعني انشر قناتك بدون ما انشر عندك اعلانات,\n"
        "التبادل هو اني بنزل عندك كام اعلان بس في اليوم كله. مقابل قناتك بتنزل في جميع قنواتي."
    ),
    "template_2_trial_yield_and_rates": (
        "خلال الفترة التجريبية العدد المتوقع 20-50 عضو\n"
        "بعد كدة\n\n"
        "تبادل\n"
        "30$ 150-200 عضو\n"
        "50$ 400-500 عضو\n\n"
        "نشر خارجي\n"
        "50$ 150-200 عضو\n"
        "90$ 400-500 عضو"
    ),
    "template_3_simple_value_pitch": (
        "الفكرة ببساطة:\n"
        "أنا بمسك لك جانب الإعلانات والترويج لقناتك بالكامل؛ بننشر قناتك في شبكة قنوات فوركس وتداول نشطة جداً تابعة لنا، "
        "وده بيدخلك أعضاء حقيقيين مهتمين بمجالك مش مجرد أرقام، بحيث نكبّر القناة وندخل لك متداولين وزباين مهتمين.\n"
        "وحالياً هنبدأ معاك \"فترة تجريبية مجاناً بدون أي التزام\":\n"
        "عشان تشوف بنفسك التفاعل والزيادة في قناتك قبل ما نقرر أي خطوة جاية.\n"
        "ابعتلي رابط قناتك دلوقتي ونبدأ التجربة فوراً إن شاء الله"
    ),
    "template_5_win_win_followup": (
        "الفكرة كلها اننا بنكمل بعض. انا من مصلحتي اجبلك أعضاء تستفاد و تكسب من وراهم "
        "علشان نستمر شغل مع بعض و اعتبر قناتك دخل لي ثابت\n"
        "فاهم ف المصلحة مشتركة كدة كدة"
    ),
    "template_6_free_channel_audit": (
        "انا شوفت قناة حضرتك.\n"
        "ولكن عندي ملاحظة بس ممكن تحسن من قناتك لو هي قناتي هتعامل كدة.\n"
        "هنشر تحليلات مجانا بالكامل الخسارة و المكسب و ان شاء الله يكون اغلبه مكسب و ازود من صور تحليلات قبل و بعد\n\n"
        "بحيث الناس تكون واخدة مصدقية منك و متاكدة انك شغال فعلا بناء علي تحليل و مش بترميلهم صفقات. "
        "فا هيشتركو معاك علشان يرتاحو و ماتقلقش انك بتنزل تحليلات مجانا بالعكس. انت بتديلهم تحليل فقط مش صفقة. "
        "انت الوحيد ال هتكون عارف امتى تدخل و امتى تخرج و ده ال يميز القناة الخاصة الادارة و هتلاقيهم اشتركو معاك\n\n"
        "و ان شاء الله سوا هنحسن اداء القناة"
    ),
}


def get_template(key: str, config_store=None) -> str:
    if config_store is not None:
        val = config_store.get_template(key)
        if val:
            return val
    return DEFAULT_TEMPLATES.get(key, "")


def build_zero_token_bundle(intent: str, language: str = "ar_eg", config_store=None) -> Dict[str, Any]:
    """Return 3 ready-to-send options + coach tip at 0 LLM tokens for unambiguous intents."""
    intent = (intent or "").upper()
    t1 = get_template("template_1_rate_card_full", config_store)
    t2 = get_template("template_2_trial_yield_and_rates", config_store)
    t3 = get_template("template_3_simple_value_pitch", config_store)
    t5 = get_template("template_5_win_win_followup", config_store)
    t6 = get_template("template_6_free_channel_audit", config_store)

    if language == "en":
        if intent == "RATE_CARD_ASK":
            return {
                "suggested_stage": "PRICE_NEGOTIATION",
                "coach_tip": "رد إنجليزي مباشر بالباقات المعتمدة + تثبيت الرسالة لتقليل استهلاك التوكينز.",
                "options": [
                    {
                        "text": (
                            "Exchange (ads rotation in your channel):\n"
                            "$30 -> 150-200 real traders\n"
                            "$50 -> 400-500 real traders\n"
                            "External (no ads in your channel):\n"
                            "$50 -> 150-200 | $90 -> 400-500\n"
                            "1-week free Exchange trial available (expected 20-50 members). Send your channel link to start 🤝"
                        ),
                        "action_tag": "NONE",
                        "should_pin": True,
                    },
                    {
                        "text": "Expected free trial yield is 20-50 real traders in 1 week (Exchange only). After that, plans start at $30. Want to test your channel first?",
                        "action_tag": "NONE",
                        "should_pin": False,
                    },
                    {
                        "text": "We only win when your channel gets real traders that convert to VIP. Send your channel link and I'll check it right now 🤝",
                        "action_tag": "NONE",
                        "should_pin": False,
                    },
                ],
            }
        if intent in ("HOW_IT_WORKS", "TRIAL_ASK"):
            return {
                "suggested_stage": "TRIAL_SETUP",
                "coach_tip": "اشرح الفكرة بإيجاز بالإنجليزي واطلب رابط القناة لبدء التجربة.",
                "options": [
                    {
                        "text": "We promote your channel across our active Forex network (+100 channels) so real traders join organically. Free 1-week Exchange trial (20-50 members expected). Send your link 🤝",
                        "action_tag": "NONE",
                        "should_pin": True,
                    },
                    {
                        "text": "Quick note: Exchange includes scheduled ads auto-deleted within 15 min. Prefer zero ads? External starts at $50. Which fits you better?",
                        "action_tag": "NONE",
                        "should_pin": False,
                    },
                    {
                        "text": "Send your channel link first and I'll check if it fits the free trial today.",
                        "action_tag": "NONE",
                        "should_pin": False,
                    },
                ],
            }

    if intent == "RATE_CARD_ASK":
        return {
            "suggested_stage": "PRICE_NEGOTIATION",
            "coach_tip": "العميل سأل عن الأسعار مباشرة — ابعت الباقات المعتمدة وثبّت الرسالة (Pin) كمرجع للمحادثة.",
            "options": [
                {"text": t1, "action_tag": "NONE", "should_pin": True},
                {"text": t2, "action_tag": "NONE", "should_pin": True},
                {
                    "text": "الأسعار بتبدأ من 30$ تبادل (150-200 عضو) و50$ خارجي (بدون إعلانات عندك). تحب نبدأ بأسبوع التجربة المجانية الأول؟ 🤝",
                    "action_tag": "NONE",
                    "should_pin": False,
                },
            ],
        }

    if intent == "HOW_IT_WORKS":
        return {
            "suggested_stage": "TRIAL_SETUP",
            "coach_tip": "قالب 'الفكرة ببساطة' يزيل الغموض ويوجهه لإرسال رابط قناته فوراً.",
            "options": [
                {"text": t3, "action_tag": "NONE", "should_pin": True},
                {"text": t1, "action_tag": "NONE", "should_pin": True},
                {"text": t5, "action_tag": "NONE", "should_pin": False},
            ],
        }

    if intent == "TRIAL_ASK":
        return {
            "suggested_stage": "TRIAL_SETUP",
            "coach_tip": "حدد التوقعات من البداية (20–50 عضو في أسبوع تبادل) عشان مايحصلش خلاف بعدين.",
            "options": [
                {"text": t2, "action_tag": "NONE", "should_pin": True},
                {"text": "أكيد يغالي، الفترة المجانية أسبوع (تبادل فقط) والعدد المتوقع 20-50 عضو حقيقي. ابعتلي رابط قناتك أشوفها الأول ونبدأ 🤝", "action_tag": "NONE", "should_pin": False},
                {"text": t3, "action_tag": "NONE", "should_pin": False},
            ],
        }

    if intent == "PAYMENT_CLAIM":
        return {
            "suggested_stage": "PAYMENT_VERIFY",
            "coach_tip": "🚨 العميل بيبلغ إنه حوّل/دفع! تأكد في Binance بنفسك قبل ما تضغط [💰 تأكيد استلام الدفع].",
            "options": [
                {
                    "text": "تمام يغالي، هراجع التحويل حالاً وأبلغك أول ما يوصل 🤝",
                    "action_tag": "ALERT_TAMER_PAYMENT",
                    "should_pin": False,
                },
                {
                    "text": "وصلت رسالتك، دقيقة واحدة أتأكد من التحويل ونبدأ فوراً بإذن الله ❤️",
                    "action_tag": "ALERT_TAMER_PAYMENT",
                    "should_pin": False,
                },
                {
                    "text": "تمام، ابعتلي سكرين شوت أو TxID لو لسه مبعتهوش عشان أأكدلك فوراً.",
                    "action_tag": "ALERT_TAMER_PAYMENT",
                    "should_pin": False,
                },
            ],
        }

    if intent == "DECLINE_FIRM":
        return {
            "suggested_stage": "DECLINED",
            "coach_tip": "رفض صريح — اقفل بهدوء واحترام بدون إلحاح عشان نسيب باب مفتوح قدام.",
            "options": [
                {"text": "بالتوفيق يغالي لو احتجتني في أي وقت 🤝", "action_tag": "MARK_DECLINED", "should_pin": False},
                {"text": "ولا يهمك يا غالي، تحت أمرك في أي وقت وبالتوفيق لقناتك ❤️", "action_tag": "MARK_DECLINED", "should_pin": False},
                {"text": "تمام يغالي، لو غيرت رأيك مستقبلاً أنا موجود 🤝", "action_tag": "MARK_DECLINED", "should_pin": False},
            ],
        }

    if intent == "ACK_ONLY":
        return {
            "suggested_stage": "TRIAL_SETUP",
            "coach_tip": "رد قصير وموجز (تمام/أوك) — ادفعه بخطوة صغيرة واحدة (رابط القناة أو اختيار الباقة).",
            "options": [
                {"text": "ابعتلي رابط قناتك دلوقتي أشوفها ونبدأ بإذن الله 🤝", "action_tag": "NONE", "should_pin": False},
                {"text": t5, "action_tag": "NONE", "should_pin": False},
                {"text": t6, "action_tag": "NONE", "should_pin": False},
            ],
        }

    # Generic fallback (also used when LLM key missing or quota exhausted)
    return {
        "suggested_stage": "INQUIRY",
        "coach_tip": "الرد عبر القوالب الجاهزة — وجّه العميل لإرسال رابط القناة أو اختيار الباقة.",
        "options": [
            {"text": t5, "action_tag": "NONE", "should_pin": False},
            {"text": t3, "action_tag": "NONE", "should_pin": True},
            {"text": t1, "action_tag": "NONE", "should_pin": True},
        ],
    }
