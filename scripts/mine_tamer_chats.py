"""
scripts/mine_tamer_chats.py
AI Sales Copilot V2 — Offline Deep Mining Pipeline for Historical Sales Chats.

Steps:
1. Sanitization & Turn Grouping (excludes non-sales, merges multi-bubble bursts,
   applies PIIScrubber + Price Normalizer -> [PRICE_REF] so old prices never poison V2).
2. Deterministically splits out 15 rich held-out chats (`holdout_eval_15.json`).
3. Async LLM batch analysis via `gemini-3.5-flash-lite` (with Flash failover,
   checkpoint/resume to `mined_episodes_v2.jsonl`).
4. Generates 4 clean, compact V2 Markdown artifacts in `config/copilot/`:
   - `tamer_sales_skill.md` (< 2,200 chars)
   - `decision_matrix.md` (< 1,800 chars)
   - `style_fingerprint.md` (< 1,100 chars)
   - `anti_patterns.md` (< 1,100 chars)
5. Batch-embeds WON_PAID (`weight=3.0`) & WON_TRIAL (`weight=2.0`) episodes via
   `gemini-embedding-001` (768-dim) and populates Postgres `copilot_style_memory`.
"""

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.sales_copilot.gemini_sales_brain import PIIScrubber
from app.sales_copilot.style_memory import StyleMemoryStore
from app.sales_copilot.styles import detect_language

logger = logging.getLogger("mine_tamer_chats")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

# Price Normalizer: replaces historical USD/EGP prices with [PRICE_REF]
# so deprecated offers never poison sales_playbook.json pricing!
_LEGACY_PRICE_PATTERNS = (
    re.compile(r"(?i)\$\s*\d+(?:[.,]\d+)?"),
    re.compile(r"\d+(?:[.,]\d+)?\s*\$"),
    re.compile(r"(?i)\d+(?:[.,]\d+)?\s*(?:usd|usdt|دولار|dollar[s]?)"),
    re.compile(r"\d+(?:[.,]\d+)?\s*(?:جنيه|ج\.?م|egp|ريال|sar)"),
    re.compile(r"\b0\.00\b"),
)


def normalize_legacy_prices(text: str) -> str:
    out = str(text or "")
    for pat in _LEGACY_PRICE_PATTERNS:
        out = pat.sub("[PRICE_REF]", out)
    # Collapse repeated adjacent tags
    out = re.sub(r"(?:\[PRICE_REF\]\s*){2,}", "[PRICE_REF] ", out)
    return out.strip()


def group_chat_into_turns(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Group consecutive messages by sender role while preserving multi-bubble metadata."""
    turns: List[Dict[str, Any]] = []
    for m in messages or []:
        raw_role = str(m.get("role") or m.get("sender_role") or "").lower()
        role = "tamer" if raw_role in ("tamer", "tamer_human", "ai_copilot", "out") else "lead"
        txt = str(m.get("text") or m.get("content_text") or "").strip()
        if not txt:
            mt = str(m.get("media_type") or "none").lower()
            if mt in ("voice", "audio"):
                txt = "[VOICE_NOTE]"
            elif mt in ("photo", "image_doc"):
                txt = "[PHOTO]"
            else:
                continue

        if turns and turns[-1]["role"] == role:
            turns[-1]["text"] += "\n" + txt
            turns[-1]["bubble_count"] += 1
            turns[-1]["is_multi_bubble"] = True
        else:
            turns.append({
                "role": role,
                "text": txt,
                "bubble_count": 1,
                "is_multi_bubble": False,
            })
    return turns


def sanitize_chat_for_mining(chat: Dict[str, Any], scrubber: Optional[PIIScrubber] = None) -> Optional[Dict[str, Any]]:
    """Sanitize one raw chat record; return None if non-substantive (<2 turns or no Tamer reply)."""
    sc = scrubber or PIIScrubber()
    msgs = chat.get("messages") or []
    turns = group_chat_into_turns(msgs)
    if len(turns) < 2:
        return None
    has_lead = any(t["role"] == "lead" for t in turns)
    has_tamer = any(t["role"] == "tamer" for t in turns)
    if not (has_lead and has_tamer):
        return None

    meta = chat.get("lead_meta") or {}
    clean_turns = []
    for t in turns[-18:]:
        scrubbed, _ = sc.scrub(
            t["text"],
            lead_handle=chat.get("username"),
            lead_channel=meta.get("channel_username"),
        )
        normalized = normalize_legacy_prices(scrubbed)
        clean_turns.append({
            "role": t["role"],
            "text": normalized[:450],
            "bubble_count": t["bubble_count"],
            "is_multi_bubble": t["is_multi_bubble"],
        })

    sample_lead = " ".join(t["text"] for t in clean_turns if t["role"] == "lead")
    return {
        "telegram_user_id": chat.get("telegram_user_id"),
        "dialog_date": chat.get("dialog_date") or "",
        "member_count": meta.get("member_count"),
        "tier": meta.get("tier"),
        "language": detect_language(sample_lead),
        "turn_count": len(clean_turns),
        "turns": clean_turns,
    }


def _build_mining_prompt(sanitized: Dict[str, Any]) -> str:
    transcript = "\n".join(
        f"{'TAMER' if t['role'] == 'tamer' else 'LEAD'} ({t['bubble_count']}b): {t['text']}"
        for t in sanitized["turns"]
    )
    return (
        "Analyze this anonymized Telegram Forex ad-exchange sales chat between TAMER (seller) and LEAD (channel owner).\n"
        "NOTE: [PRICE_REF] replaces historical prices — do NOT invent or output raw prices.\n"
        f"Channel hint: subs={sanitized.get('member_count')} tier={sanitized.get('tier')} lang={sanitized.get('language')}\n\n"
        f"{transcript}\n\n"
        "Return STRICT JSON ONLY with schema:\n"
        '{"chat_outcome": "WON_PAID|WON_TRIAL|STALLED|LOST_REJECTED|NON_SALES", '
        '"episodes": [{"client_turn_context": str (max 160 chars), "intent_tag": "RATE_CARD_ASK|PRICE_OBJECTION|TRUST_OBJECTION|AD_FREQUENCY_OBJECTION|CHANNEL_LINK|TRIAL_ASK|ADMIN_ASK|PAYMENT_CLAIM|DECLINE_FIRM|HOW_IT_WORKS|ACK_ONLY|GENERAL_NEGOTIATION", '
        '"language": "ar_eg|ar_gulf|en", "channel_quality_hint": "STRONG|MEDIUM|WEAK|UNKNOWN", '
        '"tamer_reply": str (max 220 chars, preserve Tamer natural wording with [PRICE_REF]), '
        '"why_it_worked": str (max 120 chars), "is_multi_bubble": bool}], '
        '"lost_mistakes": [str (max 120 chars)]}\n'
        "Extract at most 3 highest-signal situational episodes per chat."
    )


async def _analyze_chat_with_gemini(
    api_key: str,
    sanitized: Dict[str, Any],
    models: List[str],
    timeout_sec: float = 20.0,
) -> Optional[Dict[str, Any]]:
    from google import genai
    from google.genai import types

    prompt = _build_mining_prompt(sanitized)

    def _call_one(model_name: str) -> Dict[str, Any]:
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                max_output_tokens=1024,
                temperature=0.2,
            ),
        )
        raw = (getattr(resp, "text", "") or "").strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
        return json.loads(raw)

    for m in models:
        try:
            return await asyncio.wait_for(asyncio.to_thread(_call_one, m), timeout=timeout_sec)
        except Exception as exc:
            logger.debug(f"Mining model {m} failed for uid={sanitized.get('telegram_user_id')}: {type(exc).__name__}")
            await asyncio.sleep(0.6)
    return None


def write_v2_markdown_artifacts(
    out_dir: Path,
    outcomes: Counter,
    lost_mistakes: List[str],
    multi_bubble_ratio: float,
    total_episodes: int,
    total_chats: int,
) -> Dict[str, int]:
    """Generate the 4 crisp, deduplicated V2 Markdown artifacts within strict token budget."""
    out_dir.mkdir(parents=True, exist_ok=True)
    mistakes_bullets = "\n".join(f"- {m}" for m in lost_mistakes[:7]) if lost_mistakes else (
        "- الرد المتأخر أو الطويل يبرد العميل فوراً.\n"
        "- إرسال قائمة أسعار جامدة بدون طلب رابط القناة أولاً.\n"
        "- الجدل الدفاعي بدل تسمية خوف العميل.\n"
        "- ذكر أسعار قديمة أو التنازل عن أرضية السعر."
    )

    skill_md = (
        "# مهارة مبيعات تامر V2 (Tamer Sales Skill)\n"
        "الهدف الأول: **جلب أكبر عدد قنوات فعالة وتحويل تامر لأدمن بسرعة بثقة عالية** (بدون ضغط أو نصب).\n\n"
        "## العروض والخطوط الحمراء\n"
        "- **تبادل داخلي:** `30$` (150-200 عضو) | `50$` (400-500 عضو) — إعلانات قليلة تُحذف خلال 15 دقيقة.\n"
        "- **نشر خارجي (بدون إعلانات عنده):** `50$` (150-200 عضو) | `90$` (400-500 عضو) — دفع مقدم فقط.\n"
        "- **الأرضية الممنوع كسرها:** `30$` تبادل | `50$` خارجي | `520 جنيه/أسبوع` كخطة أسبوعية أخيرة.\n"
        "- **سرية:** ممنوع ذكر `AutoTele`/أوتوتيلي أو كتابة عنوان محفظة (استخدم `action_tag` فقط).\n"
        "- **صدق:** ممنوع ضمان أرباح أو اشتراكات VIP — نضمن متداولين حقيقيين فقط.\n\n"
        "## القواعد الأساسية\n"
        "- صُغ ردوداً بشرية قصيرة (1–3 سطور) مخصّصة لسياق العميل — ممنوع نسخ القوالب حرفياً.\n"
        "- استخدم أمثلة الـ Style-RAG المرفقة كإلهام للأسلوب فقط، مع الالتزام بالأسعار الحالية أعلاه."
    )

    decision_matrix_md = (
        "# مصفوفة القرار (Decision Matrix)\n"
        "| الحالة / الإشارة | تكتيك تامر لتحويل القناة لأدمن بسرعة |\n"
        "| :--- | :--- |\n"
        "| `[CHANNEL_AUDIT_CARD]` = `STRONG_FREE_MONTH_ELIGIBLE` | امدح نشاط قناته واعرض **شهر مجاناً تبادل** + اطلب رفعك أدمن (نشر ومسح فقط) فوراً |\n"
        "| `MEDIUM_WEEK_TRIAL_ONLY` | اطلب رابط/دخول القناة واقترح **أسبوع تجربة تبادل** (20–50 عضو متوقع) ثم باقة `30$` |\n"
        "| `WEAK_PREPAID_ONLY` | اعتذر بلطف عن التجربة المجانية: الدفع مقدم (`30$` تبادل / `50$` خارجي) أو أسبوع `520 ج` بعد فصال |\n"
        "| لا يوجد فحص قناة بعد | اطلب رابط القناة أولاً دائماً (`ابعتلي قناتك أشوفها الأول`) |\n"
        "| اعتراض سعر / غالي | قارن بميتا/TON (`100–300$`) ← مرونة عدد (`250 عضو/30$`) ← `50%/50%` ← أسبوع `≥520 ج` |\n"
        "| «اشتغلت معاك قبل كده وما دخلش» | صراحة: كنت موقف شغل لظروف، راجع بقوة وببرامج نشر حديثة — جرب أسبوع ومش هنختلف |\n"
        "| خوف من الأدمن / الإعلانات | التبادل: نشر ومسح فقط (`REQUEST_ADMIN_EXCHANGE`) · الخارجي: اقفل كل الصلاحيات (`REQUEST_ADMIN_EXTERNAL`) + حذف خلال 15 د |\n"
        "| عميل قديم/جديد ساكت | متابعة خفيفة: مصلحة مشتركة («إحنا بنكمل بعض») + عرض تجربة سريعة |\n"
        "| عميل كتب إنجليزي / خليجي | رد بنفس لغته بإيجاز ودفء ووضوح |"
    )

    pct_mb = int(round(multi_bubble_ratio * 100))
    style_fingerprint_md = (
        "# بصمة أسلوب تامر (Style Fingerprint)\n"
        f"- **مصدر التحليل:** {total_chats} محادثة حقيقية ({total_episodes} موقف) | تقسيم لرسالتين قصيرتين: ~{pct_mb}%.\n"
        "- **اللهجة:** مصري عامي طبيعي ومريح (`يغالي`، `ابعتلي`، `ارفعني`، `ماتقلقش`، `مش هنختلف`، `دلوقتي`).\n"
        "- **الطول:** 1–3 سطور قصيرة فقط (3–15 كلمة في الرسالة الواحدة).\n"
        "- **الإيموجيز:** بحد أقصى 1–2 (`🤝`، `❤️`، `😅`) — ممنوع `🔥💰🚀🤑💎`.\n"
        "- **ممنوع عبارات AI الروبوتية:** «يسعدنا تقديم»، «نود إعلامكم»، «فريقنا المتخصص»، «عرض حصري لا يفوت»."
    )

    anti_patterns_md = (
        "# أخطاء القنوات الضائعة (Anti-Patterns)\n"
        f"توزيع النتائج المحلّلة: `WON_PAID={outcomes['WON_PAID']}` · `WON_TRIAL={outcomes['WON_TRIAL']}` · `STALLED={outcomes['STALLED']}` · `LOST_REJECTED={outcomes['LOST_REJECTED']}`.\n"
        "أبرز أسباب خسارة الصفقات (تجنّبها تماماً):\n"
        f"{mistakes_bullets}\n"
        "- لا تطارد عميلاً رفض بصراحة («لا شكراً / مش مهتم») — اقفل بهدوء واحترام (`MARK_DECLINED`)."
    )

    files = {
        "tamer_sales_skill.md": skill_md,
        "decision_matrix.md": decision_matrix_md,
        "style_fingerprint.md": style_fingerprint_md,
        "anti_patterns.md": anti_patterns_md,
    }
    sizes = {}
    for fname, content in files.items():
        (out_dir / fname).write_text(content.strip() + "\n", encoding="utf-8")
        sizes[fname] = len(content.strip())
    return sizes


async def run_pipeline(args) -> None:
    input_path = Path(args.input)
    out_dir = Path(args.out_dir)
    holdout_path = out_dir / "holdout_eval_15.json"
    checkpoint_path = out_dir / "mined_episodes_v2.jsonl"

    if not input_path.exists():
        raise FileNotFoundError(f"Missing mined JSONL: {input_path}")

    scrubber = PIIScrubber()
    raw_chats = []
    with input_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                try:
                    raw_chats.append(json.loads(line))
                except Exception:
                    continue

    # Sort richest recent chats first so high-value dialogues are mined first
    raw_chats.sort(
        key=lambda c: (1 if len(c.get("messages", [])) >= 6 else 0, str(c.get("dialog_date") or ""), len(c.get("messages", []))),
        reverse=True,
    )

    sanitized_all: List[Dict[str, Any]] = []
    for ch in raw_chats:
        s = sanitize_chat_for_mining(ch, scrubber)
        if s is not None:
            sanitized_all.append(s)

    logger.info(f"Sanitized {len(sanitized_all)} substantive sales chats out of {len(raw_chats)} raw records.")

    # Hold out 15 rich scenarios deterministically (never mined into vector memory!)
    holdout_candidates = [c for c in sanitized_all if c["turn_count"] >= 4][:15]
    holdout_ids = {c["telegram_user_id"] for c in holdout_candidates}
    if not holdout_path.exists() or args.rebuild_holdout:
        holdout_records = []
        for idx, c in enumerate(holdout_candidates, start=1):
            lead_turns = [t["text"] for t in c["turns"] if t["role"] == "lead"]
            tamer_turns = [t["text"] for t in c["turns"] if t["role"] == "tamer"]
            if not lead_turns:
                continue
            holdout_records.append({
                "id": f"h{idx:02d}",
                "language": c["language"],
                "member_count": c.get("member_count"),
                "tier": c.get("tier"),
                "latest_lead_message": lead_turns[-1][:300],
                "recent_turns": [
                    {"sender_role": "tamer_human" if t["role"] == "tamer" else "lead", "content_text": t["text"]}
                    for t in c["turns"][-5:]
                ],
                "actual_tamer_reply_ref": (tamer_turns[-1][:240] if tamer_turns else ""),
            })
        holdout_path.write_text(json.dumps(holdout_records, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info(f"Saved {len(holdout_records)} held-out evaluation scenarios to {holdout_path}")

    train_chats = [c for c in sanitized_all if c["telegram_user_id"] not in holdout_ids]
    if args.max_chats > 0:
        train_chats = train_chats[: args.max_chats]

    # Resume from checkpoint
    processed: Dict[int, Dict[str, Any]] = {}
    if checkpoint_path.exists():
        with checkpoint_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    try:
                        rec = json.loads(line)
                        processed[int(rec["telegram_user_id"])] = rec
                    except Exception:
                        continue

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if api_key and not args.skip_llm:
        todo = [c for c in train_chats if int(c["telegram_user_id"]) not in processed]
        logger.info(f"LLM mining todo={len(todo)} (already checkpointed={len(processed)})")
        sem = asyncio.Semaphore(max(1, args.concurrency))
        models = ["gemini-3.5-flash-lite", "gemini-3.5-flash"]

        async def _worker(ch_item: Dict[str, Any]):
            async with sem:
                res = await _analyze_chat_with_gemini(api_key, ch_item, models=models)
                if res is not None:
                    res["telegram_user_id"] = int(ch_item["telegram_user_id"])
                    res["language"] = ch_item["language"]
                    res["has_multi_bubble"] = any(t["is_multi_bubble"] for t in ch_item["turns"] if t["role"] == "tamer")
                    return res
                return None

        batch_size = max(4, args.concurrency * 2)
        with checkpoint_path.open("a", encoding="utf-8") as out_fh:
            for i in range(0, len(todo), batch_size):
                chunk = todo[i : i + batch_size]
                results = await asyncio.gather(*(_worker(c) for c in chunk))
                saved_now = 0
                for r in results:
                    if r is not None:
                        processed[int(r["telegram_user_id"])] = r
                        out_fh.write(json.dumps(r, ensure_ascii=False) + "\n")
                        saved_now += 1
                out_fh.flush()
                logger.info(f"Mined batch {i + len(chunk)}/{len(todo)} (+{saved_now} ok, total={len(processed)})")
                if args.delay > 0:
                    await asyncio.sleep(args.delay)

    # Aggregate results
    outcomes = Counter()
    lost_mistakes: List[str] = []
    episodes_to_embed: List[Dict[str, Any]] = []
    multi_bubble_chats = 0

    for rec in processed.values():
        co = str(rec.get("chat_outcome") or "STALLED").upper()
        outcomes[co] += 1
        if rec.get("has_multi_bubble"):
            multi_bubble_chats += 1
        for lm in rec.get("lost_mistakes") or []:
            s = str(lm).strip()
            if len(s) >= 8 and s not in lost_mistakes:
                lost_mistakes.append(s)
        if co in ("WON_PAID", "WON_TRIAL"):
            weight = 3.0 if co == "WON_PAID" else 2.0
            for ep in rec.get("episodes") or []:
                ctx = str(ep.get("client_turn_context") or "").strip()
                rep = str(ep.get("tamer_reply") or "").strip()
                if len(ctx) >= 4 and len(rep) >= 4:
                    episodes_to_embed.append({
                        "client_turn_context": ctx[:400],
                        "tamer_reply": rep[:500],
                        "intent_tag": str(ep.get("intent_tag") or "GENERAL_NEGOTIATION").upper(),
                        "language": str(ep.get("language") or rec.get("language") or "ar_eg").lower(),
                        "channel_quality_hint": str(ep.get("channel_quality_hint") or "UNKNOWN").upper(),
                        "outcome": co,
                        "why_it_worked": str(ep.get("why_it_worked") or "")[:200],
                        "outcome_weight": weight,
                        "is_multi_bubble": bool(ep.get("is_multi_bubble", False)),
                        "source": "mined_chat",
                    })

    mb_ratio = (multi_bubble_chats / len(processed)) if processed else 0.35
    sizes = write_v2_markdown_artifacts(
        out_dir=out_dir,
        outcomes=outcomes,
        lost_mistakes=lost_mistakes,
        multi_bubble_ratio=mb_ratio,
        total_episodes=len(episodes_to_embed),
        total_chats=len(processed),
    )
    logger.info(f"Generated V2 Markdown artifacts: {sizes}")
    logger.info(f"Outcomes: {dict(outcomes)} | High-signal WON episodes: {len(episodes_to_embed)}")

    if args.populate_db and episodes_to_embed:
        import psycopg2
        conn = psycopg2.connect(
            host=os.getenv("DB_HOST", "postgres"),
            port=int(os.getenv("DB_PORT", "5432")),
            dbname=os.getenv("DB_NAME", "leadhunter_db"),
            user=os.getenv("DB_USER", "postgres"),
            password=os.getenv("DB_PASSWORD", "leadhunter_pass"),
        )
        store = StyleMemoryStore(db_conn=conn)
        inserted = 0
        for i in range(0, len(episodes_to_embed), 32):
            batch = episodes_to_embed[i : i + 32]
            vecs = await store.embed_texts([e["client_turn_context"] for e in batch], task_type="RETRIEVAL_DOCUMENT")
            for ep, vec in zip(batch, vecs):
                if vec is None:
                    continue
                ok = await store.upsert_episode(embedding=vec, **ep)
                if ok:
                    inserted += 1
            logger.info(f"Embedded & upserted {inserted}/{len(episodes_to_embed)} episodes into copilot_style_memory")
            await asyncio.sleep(0.3)
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="AI Sales Copilot V2 offline chat miner")
    parser.add_argument("--input", default="/app/config/copilot/mined_chats_raw.jsonl")
    parser.add_argument("--out-dir", default="/app/config/copilot")
    parser.add_argument("--max-chats", type=int, default=120)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--delay", type=float, default=0.5)
    parser.add_argument("--skip-llm", action="store_true")
    parser.add_argument("--populate-db", action="store_true")
    parser.add_argument("--rebuild-holdout", action="store_true")
    args = parser.parse_args()
    asyncio.run(run_pipeline(args))


if __name__ == "__main__":
    main()
