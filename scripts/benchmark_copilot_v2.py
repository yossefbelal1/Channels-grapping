"""
scripts/benchmark_copilot_v2.py
Benchmarks AI Sales Copilot V2 (Skill MD v2 + Decision Matrix + Style-RAG Top-4)
against V1 token footprint on the 15 held-out real scenarios (`holdout_eval_15.json`).
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import psycopg2
from psycopg2.extras import RealDictCursor

from app.sales_copilot.action_hydrator import ActionHydrator
from app.sales_copilot.config_store import CopilotConfigStore
from app.sales_copilot.feedback_learner import FeedbackLearner
from app.sales_copilot.gemini_sales_brain import GeminiSalesBrain
from app.sales_copilot.intent_router import IntentRouter
from app.sales_copilot.style_memory import StyleMemoryStore


async def main() -> None:
    holdout_path = Path("/app/config/copilot/holdout_eval_15.json")
    out_path = Path("/app/config/copilot/benchmark_v2_results.json")
    scenarios = json.loads(holdout_path.read_text(encoding="utf-8"))

    conn = psycopg2.connect(
        host=os.getenv("DB_HOST", "postgres"),
        port=int(os.getenv("DB_PORT", "5432")),
        dbname=os.getenv("DB_NAME", "leadhunter_db"),
        user=os.getenv("DB_USER", "postgres"),
        password=os.getenv("DB_PASSWORD", "leadhunter_pass"),
        cursor_factory=RealDictCursor,
    )
    store = CopilotConfigStore()
    router = IntentRouter(store)
    hydrator = ActionHydrator(store)
    style_mem = StyleMemoryStore(db_conn=conn)
    saved_inst = FeedbackLearner(db_conn=conn).get_active_instructions(limit=8)
    brain_v2 = GeminiSalesBrain(store, router, style_memory=style_mem)

    print(f"STYLE_MEMORY_COUNT={style_mem.count()} | HOLDOUT={len(scenarios)}")
    print(f"SKILL={len(store.skill_md)}c | MATRIX={len(store.decision_matrix_md)}c | FINGERPRINT={len(store.style_fingerprint_md)}c")

    results = []
    violations = 0
    for sc in scenarios:
        msg = sc["latest_lead_message"]
        dec = router.route(msg)
        retrieved = await style_mem.retrieve_similar(msg, language=dec.language, intent_tag=dec.intent, top_k=4)
        top_sim = retrieved[0]["similarity"] if retrieved else 0.0

        # Measure prompt chars & live Gemini generation on V2
        sys_i, u_p, _ = brain_v2.build_prompt(
            decision=dec,
            current_stage="INQUIRY",
            latest_lead_message=msg,
            recent_messages=sc["recent_turns"],
            saved_instructions=saved_inst,
            retrieved_examples=retrieved,
        )
        t0 = time.monotonic()
        out = await brain_v2.generate(
            decision=dec,
            current_stage="INQUIRY",
            latest_lead_message=msg,
            recent_messages=sc["recent_turns"],
            saved_instructions=saved_inst,
            retrieved_examples=retrieved,
            force_ai=True,
        )
        dt = time.monotonic() - t0
        val = hydrator.validate_options(out.to_option_dicts())
        if not val.is_safe_for_autopilot:
            violations += 1

        results.append({
            "id": sc["id"],
            "intent": dec.intent,
            "lang": dec.language,
            "rag_hits": len(retrieved),
            "top_sim": top_sim,
            "prompt_chars": len(sys_i) + len(u_p),
            "input_tokens": out.input_tokens,
            "output_tokens": out.output_tokens,
            "latency_s": round(dt, 2),
            "model_used": out.model_used,
            "cost_usd": out.estimated_cost_usd,
            "guardrail_ok": val.is_safe_for_autopilot,
        })
        print(
            f"{sc['id']} | {dec.intent:22s} | rag={len(retrieved)} (sim={top_sim:.3f}) | "
            f"in={out.input_tokens:4d} out={out.output_tokens:3d} | {dt:5.2f}s | "
            f"ok={val.is_safe_for_autopilot} | {out.model_used}"
        )

    ai_rows = [r for r in results if r["input_tokens"] > 0]
    avg_in = sum(r["input_tokens"] for r in ai_rows) / len(ai_rows) if ai_rows else 0
    avg_lat = sum(r["latency_s"] for r in ai_rows) / len(ai_rows) if ai_rows else 0
    avg_cost = sum(r["cost_usd"] for r in ai_rows) / len(ai_rows) if ai_rows else 0
    summary = {
        "scenarios_total": len(results),
        "ai_completed": len(ai_rows),
        "v1_baseline_input_tokens": 2625,
        "v2_avg_input_tokens": round(avg_in, 1),
        "token_reduction_pct": round((1 - avg_in / 2625.0) * 100.0, 1) if avg_in else 0.0,
        "v2_avg_latency_s": round(avg_lat, 2),
        "v2_avg_cost_usd": round(avg_cost, 6),
        "guardrail_violations": violations,
        "results": results,
    }
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\nSUMMARY:", json.dumps({k: v for k, v in summary.items() if k != "results"}, ensure_ascii=False))
    conn.close()


if __name__ == "__main__":
    asyncio.run(main())
