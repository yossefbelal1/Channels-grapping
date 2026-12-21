"""
app/sales_copilot/chat_analyzer.py — Offline Deep Analyzer for Mined Lead Chats.

Reads JSONL from `chat_miner.py` and produces an anonymized, chronologically
ordered `mining_report.json` capturing:
- Coverage & monthly chronology
- Tamer linguistic fingerprint (length, burst pacing, vocabulary, emojis, greetings/closings)
- Repeated / canned / pinned messages (highlighting Oct-Dec 2026 active templates)
- Chronological offers, pricing, trial, public-channel & admin-onboarding mentions
- Intent-categorized (lead -> tamer) persuasion & objection-handling pairs
- Top 15 richest recent multi-turn anonymized conversations
"""

import argparse
import json
import os
import re
import statistics
from collections import Counter, defaultdict
from typing import Any, Dict, List, Tuple

WALLET_RE = re.compile(r"\b(T[1-9A-HJ-NP-Za-km-z]{33}|0x[a-fA-F0-9]{40})\b")
PAY_ID_RE = re.compile(r"(?i)(pay\s*id|id|ايدي|آيدي|بايننس\s*باي)\s*[:#\-]?\s*\d{6,14}")
PHONE_RE = re.compile(r"(?:\+?\d[\d\s\-]{8,15}\d)")
USERNAME_RE = re.compile(r"@([A-Za-z0-9_]{4,32})")
URL_TME_RE = re.compile(r"(?:https?://)?t\.me/([A-Za-z0-9_+/]{3,40})", re.IGNORECASE)
EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\u2600-\u26FF"
    "\u2700-\u27BF"
    "]"
)

OFFER_KEYWORD_RE = re.compile(
    r"(سعر|دولار|\$|usdt|بايننس|binance|جنيه|ريال|تجرب|مجان|اسبوع|أسبوع|"
    r"ادمن|أدمن|صلاحيات|القناة العامة|قناة عامة|تبادل|تثبيت|اشتراك|باقة|نسبة|فعالة|تفاعل|بوست|عرض|خصم|مقابل|ارباح|أرباح)",
    re.IGNORECASE,
)

INTENT_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("PAYMENT_CLOSING", re.compile(r"(حولت|تحويل|بايننس|binance|usdt|trc20|bep20|محفظ|محفظة|ادريس|أدريس|عنوان|ادفع|الدفع|pay\s*id|ايصال|إيصال|سكرين)", re.IGNORECASE)),
    ("ADMIN_ONBOARDING", re.compile(r"(ادمن|أدمن|صلاحيات|رفعتك|خليتك|ضفتك|اضيفك|أضيفك|مسؤول|مشرف|admin|نشر|تعديل)", re.IGNORECASE)),
    ("TRUST_ADMIN_FEAR", re.compile(r"(خايف|أمان|امان|ثقة|مضمون|ضمان|سرق|تتهكر|نصب|حذف|احذف|اثبات|إثبات|ازاي اضمن|كيف اضمن|تجارب|ناس تانية|عملاء)", re.IGNORECASE)),
    ("PRICE_OBJECTION", re.compile(r"(غالي|غاليه|السعر|كام|بكام|كم|تكلفة|مكلف|ميزانية|اقل|أقل|خصم|نزل|تفاوض|مبلغ|دولار|\$|جنيه|ريال)", re.IGNORECASE)),
    ("NOT_INTERESTED", re.compile(r"(مش\s*مهتم|غير\s*مهتم|لا\s*شكرا|لأ\s*شكراً|لا\s*اريد|لا\s*أريد|ما\s*احتاج|مش\s*محتاج|وقف|ممنوع|لا\s*اتعامل|بالتوفيق|مش\s*دلوقتي|مكتفي)", re.IGNORECASE)),
    ("PUBLIC_CHANNEL_CHECK", re.compile(r"(القناة\s*العامة|قناة\s*عامة|رابط\s*القناة|ابعتلي\s*القناة|اشوف\s*القناة|عدد\s*المشترك|متفاعلة|فعالة|تفاعل|مشاهدات|انضم|دخلت|لينك|رابط)", re.IGNORECASE)),
    ("FREE_TRIAL_QUALIFICATION", re.compile(r"(تجرب|تجربة|تجريبية|مجان|مجانية|فري|اسبوع|أسبوع|ببلاش|اجرب|أجرب|نجرب|ايام|أيام)", re.IGNORECASE)),
    ("DETAILS_INQUIRY", re.compile(r"(تفاصيل|ازاي|إزاي|كيف|نظام|النظام|طريقة|طريقه|بتشتغل|بتعمل|مهتم|اشرح|وضح|فهمني|ممكن|ايه|إيه|شو|وش|ايش)", re.IGNORECASE)),
]

ARABIC_STOPWORDS = {
    "في", "من", "على", "علي", "الى", "إلى", "عن", "مع", "يا", "لا", "ما", "مش", "ده", "دي",
    "اللي", "ال", "او", "أو", "و", "بس", "كل", "لو", "ان", "إن", "أن", "انه", "إنه", "كان",
    "هي", "هو", "هم", "انا", "أنا", "انت", "أنت", "انتا", "لك", "لي", "لنا", "ليك", "فيها",
    "فيه", "عند", "بعد", "قبل", "بين", "حتى", "عشان", "علشان", "كده", "كدة", "هنا", "هناك",
    "تم", "غير", "ممكن", "جدا", "جداً", "تكون", "يكون", "اي", "أي", "إيه", "ايه", "ولا",
    "لكن", "بتاع", "بتاعت", "بتاعك", "بـ", "لـ", "وـ", "ف", "ب", "ل", "ك",
}

RECENT_MONTHS = {"2026-10", "2026-11", "2026-12"}


def scrub_pii(text: str) -> str:
    """Replaces wallet addresses, pay IDs, phone numbers, @handles, and t.me links."""
    if not text:
        return ""
    s = WALLET_RE.sub("[WALLET_REDACTED]", text)
    s = PAY_ID_RE.sub(lambda m: f"{m.group(1)}: [PAY_ID_REDACTED]", s)
    s = PHONE_RE.sub("[PHONE_REDACTED]", s)
    s = URL_TME_RE.sub("t.me/[HANDLE_REDACTED]", s)
    s = USERNAME_RE.sub("@[USER_REDACTED]", s)
    return s.strip()


def normalize_for_cluster(text: str) -> str:
    """Normalizes message text so identical/near-identical canned replies group cleanly."""
    if not text:
        return ""
    s = text.lower().strip()
    s = scrub_pii(s)
    s = EMOJI_RE.sub("", s)
    s = re.sub(r"[^\w\u0600-\u06FF\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _month_of(iso_date: str) -> str:
    if not iso_date or len(iso_date) < 7:
        return "unknown"
    return iso_date[:7]


def _classify_intent(lead_text: str) -> str:
    for intent, pat in INTENT_PATTERNS:
        if pat.search(lead_text):
            return intent
    return "OTHER"


def _conversation_richness_score(chat: Dict[str, Any]) -> Tuple[int, int, str]:
    msgs = chat.get("messages", [])
    text_blob = " ".join((m.get("text") or "") for m in msgs)
    has_trial = int(bool(re.search(r"تجرب|مجان|اسبوع|أسبوع", text_blob)))
    has_admin = int(bool(re.search(r"ادمن|أدمن|صلاحيات", text_blob)))
    has_price = int(bool(re.search(r"سعر|دولار|\$|usdt|بايننس|جنيه|ريال", text_blob, re.IGNORECASE)))
    has_public = int(bool(re.search(r"قناة عامة|القناة العامة|رابط|تفاعل", text_blob)))
    milestone_score = has_trial + has_admin + has_price + has_public
    last_dt = msgs[-1].get("date") if msgs else (chat.get("dialog_date") or "")
    is_recent = int(_month_of(last_dt or "") in RECENT_MONTHS)
    return (is_recent * 10 + milestone_score * 3, len(msgs), last_dt or "")


def analyze_chats(input_path: str, output_path: str) -> Dict[str, Any]:
    chats: List[Dict[str, Any]] = []
    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Input JSONL not found: {input_path}")

    with open(input_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                chats.append(json.loads(line))
            except Exception:
                continue

    monthly_chats: Counter = Counter()
    chats_with_4plus = 0
    total_messages = 0
    total_tamer_msgs = 0
    total_lead_msgs = 0
    voice_notes_lead = 0
    voice_notes_tamer = 0
    photos_lead = 0
    photos_tamer = 0

    tamer_word_counts: List[int] = []
    tamer_char_counts: List[int] = []
    tamer_words: Counter = Counter()
    tamer_bigrams: Counter = Counter()
    tamer_emojis: Counter = Counter()
    tamer_openers: Counter = Counter()
    tamer_closers: Counter = Counter()
    burst_events = 0
    burst_eligible = 0

    # cluster_key -> {sample_text, chats: set, count, first_seen, last_seen}
    canned_clusters: Dict[str, Dict[str, Any]] = {}
    pinned_summary: List[Dict[str, Any]] = []
    offers_by_month: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    seen_offer_keys: set = set()
    intent_pairs: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for chat in chats:
        msgs = chat.get("messages", [])
        uid = chat.get("telegram_user_id")
        total_messages += len(msgs)
        if len(msgs) >= 4:
            chats_with_4plus += 1

        last_date = ""
        for m in msgs:
            if m.get("date"):
                last_date = m["date"]
        monthly_chats[_month_of(last_date or chat.get("dialog_date") or "")] += 1

        for pm in chat.get("pinned_messages", []) or []:
            ptxt = scrub_pii((pm.get("text") or "").strip())
            if ptxt:
                pinned_summary.append({
                    "date": pm.get("date"),
                    "role": pm.get("role"),
                    "text": ptxt[:500],
                })

        prev_tamer_ts = None
        for i, m in enumerate(msgs):
            role = m.get("role")
            txt = (m.get("text") or "").strip()
            media_t = m.get("media_type", "none")
            mdate = m.get("date") or ""
            mmonth = _month_of(mdate)

            if role == "lead":
                total_lead_msgs += 1
                if media_t in ("voice", "audio", "video_note"):
                    voice_notes_lead += 1
                elif media_t in ("photo", "image_doc"):
                    photos_lead += 1
                continue

            # role == "tamer"
            total_tamer_msgs += 1
            if media_t in ("voice", "audio", "video_note"):
                voice_notes_tamer += 1
            elif media_t in ("photo", "image_doc"):
                photos_tamer += 1

            if mdate:
                try:
                    from datetime import datetime
                    cur_ts = datetime.fromisoformat(mdate.replace("Z", "+00:00")).timestamp()
                    if prev_tamer_ts is not None:
                        burst_eligible += 1
                        if 0 <= (cur_ts - prev_tamer_ts) <= 60:
                            burst_events += 1
                    prev_tamer_ts = cur_ts
                except Exception:
                    pass

            if not txt:
                continue

            words = [w for w in re.split(r"\s+", txt) if w]
            tamer_word_counts.append(len(words))
            tamer_char_counts.append(len(txt))

            for e in EMOJI_RE.findall(txt):
                tamer_emojis[e] += 1

            clean_tokens = [
                re.sub(r"[^\w\u0600-\u06FF]", "", w.lower())
                for w in words
            ]
            clean_tokens = [t for t in clean_tokens if len(t) >= 2 and t not in ARABIC_STOPWORDS and not t.isdigit()]
            for tok in clean_tokens:
                tamer_words[tok] += 1
            for a, b in zip(clean_tokens, clean_tokens[1:]):
                tamer_bigrams[f"{a} {b}"] += 1

            first_phrase = " ".join(words[:3]).strip()
            last_phrase = " ".join(words[-3:]).strip()
            if first_phrase:
                tamer_openers[scrub_pii(first_phrase)] += 1
            if last_phrase:
                tamer_closers[scrub_pii(last_phrase)] += 1

            # Canned/repeated message clustering (ignore ultra-short 1-word acks under 10 chars)
            norm = normalize_for_cluster(txt)
            if len(norm) >= 10:
                entry = canned_clusters.get(norm)
                if not entry:
                    canned_clusters[norm] = {
                        "sample_text": scrub_pii(txt)[:600],
                        "chat_ids": set([uid]),
                        "count": 1,
                        "first_seen": mdate,
                        "last_seen": mdate,
                    }
                else:
                    entry["count"] += 1
                    entry["chat_ids"].add(uid)
                    if mdate and (not entry["first_seen"] or mdate < entry["first_seen"]):
                        entry["first_seen"] = mdate
                    if mdate and (not entry["last_seen"] or mdate > entry["last_seen"]):
                        entry["last_seen"] = mdate

            # Chronological offers/pricing/trial/admin/public-channel extraction
            if OFFER_KEYWORD_RE.search(txt):
                scrubbed = scrub_pii(txt)
                dedup_k = (mmonth, normalize_for_cluster(txt)[:80])
                if dedup_k not in seen_offer_keys:
                    seen_offer_keys.add(dedup_k)
                    offers_by_month[mmonth].append({
                        "date": mdate,
                        "text": scrubbed[:500],
                        "has_price": bool(re.search(r"سعر|دولار|\$|usdt|بايننس|جنيه|ريال", txt, re.IGNORECASE)),
                        "has_trial": bool(re.search(r"تجرب|مجان|اسبوع|أسبوع", txt, re.IGNORECASE)),
                        "has_admin": bool(re.search(r"ادمن|أدمن|صلاحيات", txt, re.IGNORECASE)),
                        "has_public_channel": bool(re.search(r"القناة العامة|قناة عامة|تبادل|تفاعل|فعالة", txt, re.IGNORECASE)),
                    })

        # Extract (lead -> tamer) pairs from this chat
        idx = 0
        while idx < len(msgs):
            if msgs[idx].get("role") == "lead":
                lead_burst: List[str] = []
                while idx < len(msgs) and msgs[idx].get("role") == "lead":
                    lt = (msgs[idx].get("text") or "").strip()
                    if lt:
                        lead_burst.append(lt)
                    elif msgs[idx].get("media_type") in ("voice", "audio"):
                        lead_burst.append("[VOICE_NOTE]")
                    elif msgs[idx].get("media_type") in ("photo", "image_doc"):
                        lead_burst.append("[PHOTO]")
                    idx += 1

                tamer_burst: List[str] = []
                reply_date = ""
                while idx < len(msgs) and msgs[idx].get("role") == "tamer":
                    tt = (msgs[idx].get("text") or "").strip()
                    if tt:
                        tamer_burst.append(tt)
                        if not reply_date:
                            reply_date = msgs[idx].get("date") or ""
                    idx += 1

                if lead_burst and tamer_burst:
                    lead_joined = " | ".join(lead_burst)
                    tamer_joined = " | ".join(tamer_burst)
                    intent = _classify_intent(lead_joined)
                    if intent != "OTHER":
                        intent_pairs[intent].append({
                            "date": reply_date,
                            "month": _month_of(reply_date),
                            "lead_text": scrub_pii(lead_joined)[:400],
                            "tamer_reply": scrub_pii(tamer_joined)[:500],
                            "member_count": (chat.get("lead_meta") or {}).get("member_count"),
                            "tier": (chat.get("lead_meta") or {}).get("tier"),
                        })
            else:
                idx += 1

    # Format canned clusters occurring in >= 3 distinct chats
    repeated_messages = []
    for norm, data in canned_clusters.items():
        distinct_chats = len(data["chat_ids"])
        if distinct_chats >= 3:
            last_m = _month_of(data["last_seen"] or "")
            repeated_messages.append({
                "chat_count": distinct_chats,
                "total_occurrences": data["count"],
                "first_seen": data["first_seen"],
                "last_seen": data["last_seen"],
                "is_recent": last_m in RECENT_MONTHS,
                "text": data["sample_text"],
            })
    repeated_messages.sort(key=lambda x: (x["is_recent"], x["chat_count"]), reverse=True)

    # Sort offers_by_month newest month first, newest items first within month
    sorted_offers: Dict[str, List[Dict[str, Any]]] = {}
    for mo in sorted(offers_by_month.keys(), reverse=True):
        items = sorted(offers_by_month[mo], key=lambda x: x.get("date") or "", reverse=True)
        sorted_offers[mo] = items[:40]

    # Sort intent pairs newest first, cap at 25 per intent
    sorted_intents: Dict[str, List[Dict[str, Any]]] = {}
    for intent, plist in intent_pairs.items():
        plist.sort(key=lambda x: x.get("date") or "", reverse=True)
        sorted_intents[intent] = plist[:25]

    # Top 15 richest recent multi-turn anonymized conversations
    ranked_chats = sorted(chats, key=_conversation_richness_score, reverse=True)
    deep_samples = []
    for idx_c, ch in enumerate(ranked_chats[:15], start=1):
        meta = ch.get("lead_meta") or {}
        turns = []
        for m in ch.get("messages", []):
            txt = scrub_pii((m.get("text") or "").strip())
            mt = m.get("media_type", "none")
            if not txt and mt == "none":
                continue
            turns.append({
                "role": "TAMER" if m.get("role") == "tamer" else f"LEAD_{idx_c}",
                "date": m.get("date"),
                "media": mt if mt != "none" else None,
                "text": txt[:400],
            })
        deep_samples.append({
            "alias": f"LEAD_{idx_c}",
            "member_count": meta.get("member_count"),
            "tier": meta.get("tier"),
            "vip": meta.get("vip"),
            "account_management": meta.get("account_management"),
            "message_count": len(turns),
            "turns": turns[:40],
        })

    report = {
        "coverage": {
            "total_chats_mined": len(chats),
            "chats_with_4plus_messages": chats_with_4plus,
            "total_messages": total_messages,
            "total_tamer_messages": total_tamer_msgs,
            "total_lead_messages": total_lead_msgs,
            "voice_notes_from_leads": voice_notes_lead,
            "voice_notes_from_tamer": voice_notes_tamer,
            "photos_from_leads": photos_lead,
            "photos_from_tamer": photos_tamer,
            "chats_by_month": dict(sorted(monthly_chats.items(), reverse=True)),
        },
        "linguistic_fingerprint": {
            "median_words_per_msg": round(statistics.median(tamer_word_counts), 1) if tamer_word_counts else 0,
            "avg_words_per_msg": round(statistics.mean(tamer_word_counts), 1) if tamer_word_counts else 0,
            "median_chars_per_msg": round(statistics.median(tamer_char_counts), 1) if tamer_char_counts else 0,
            "avg_chars_per_msg": round(statistics.mean(tamer_char_counts), 1) if tamer_char_counts else 0,
            "burst_sending_ratio": round(burst_events / burst_eligible, 3) if burst_eligible else 0,
            "top_40_words": tamer_words.most_common(40),
            "top_25_bigrams": tamer_bigrams.most_common(25),
            "top_15_emojis": tamer_emojis.most_common(15),
            "top_15_openers": tamer_openers.most_common(15),
            "top_15_closers": tamer_closers.most_common(15),
        },
        "repeated_canned_messages": repeated_messages[:40],
        "pinned_messages": pinned_summary[:40],
        "offers_by_month_newest_first": sorted_offers,
        "intent_pair_counts": {k: len(v) for k, v in intent_pairs.items()},
        "intent_pairs_newest_first": sorted_intents,
        "deep_conversation_samples": deep_samples,
    }

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as out:
        json.dump(report, out, ensure_ascii=False, indent=2)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze mined outreach lead chats.")
    parser.add_argument("--input", default="/app/config/copilot/mined_chats_raw.jsonl")
    parser.add_argument("--output", default="/app/config/copilot/mining_report.json")
    args = parser.parse_args()
    rep = analyze_chats(args.input, args.output)
    print(
        f"Report written to {args.output} | "
        f"chats={rep['coverage']['total_chats_mined']} | "
        f"msgs={rep['coverage']['total_messages']} | "
        f"canned={len(rep['repeated_canned_messages'])} | "
        f"offer_months={list(rep['offers_by_month_newest_first'].keys())}"
    )


if __name__ == "__main__":
    main()
