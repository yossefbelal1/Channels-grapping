"""
app/sales_copilot/config_store.py
Loads and live-reloads curated persona, sales playbook, golden examples,
and locked .env payment/admin templates (never injected into LLM prompts).
"""

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

PERMANENT_NETWORK_FOLDER_URL = "https://t.me/addlist/veXQwtsAr8QyM2M0"
PERMANENT_NETWORK_TOTAL_CHANNELS = "200+"

_DEFAULT_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config" / "copilot"


class CopilotConfigStore:
    def __init__(self, config_dir: Optional[str] = None):
        self.config_dir = Path(config_dir) if config_dir else _DEFAULT_CONFIG_DIR
        self.playbook: Dict[str, Any] = {}
        self.persona_md: str = ""
        self.skill_md: str = ""
        self.decision_matrix_md: str = ""
        self.style_fingerprint_md: str = ""
        self.anti_patterns_md: str = ""
        self.golden_examples: List[Dict[str, Any]] = []
        self.reload()

    def reload(self) -> Dict[str, Any]:
        """Reload JSON/Markdown files + .env template references safely."""
        playbook_path = self.config_dir / "sales_playbook.json"
        persona_path = self.config_dir / "persona_style_guide.md"
        skill_path = self.config_dir / "tamer_sales_skill.md"
        matrix_path = self.config_dir / "decision_matrix.md"
        fingerprint_path = self.config_dir / "style_fingerprint.md"
        anti_path = self.config_dir / "anti_patterns.md"
        golden_path = self.config_dir / "golden_examples.json"

        if playbook_path.exists():
            try:
                self.playbook = json.loads(playbook_path.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning(f"CopilotConfigStore: Failed to load sales_playbook.json: {exc}")
                self.playbook = {}
        else:
            self.playbook = {}

        if persona_path.exists():
            try:
                self.persona_md = persona_path.read_text(encoding="utf-8")
            except Exception as exc:
                logger.warning(f"CopilotConfigStore: Failed to load persona_style_guide.md: {exc}")
                self.persona_md = ""
        else:
            self.persona_md = ""

        if skill_path.exists():
            try:
                self.skill_md = skill_path.read_text(encoding="utf-8")
            except Exception as exc:
                logger.warning(f"CopilotConfigStore: Failed to load tamer_sales_skill.md: {exc}")
                self.skill_md = self.persona_md
        else:
            self.skill_md = self.persona_md

        def _read_opt_md(p: Path) -> str:
            if not p.exists():
                return ""
            try:
                return p.read_text(encoding="utf-8")
            except Exception as exc:
                logger.warning(f"CopilotConfigStore: Failed to load {p.name}: {exc}")
                return ""

        self.decision_matrix_md = _read_opt_md(matrix_path)
        self.style_fingerprint_md = _read_opt_md(fingerprint_path)
        self.anti_patterns_md = _read_opt_md(anti_path)

        if golden_path.exists():
            try:
                raw = json.loads(golden_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    self.golden_examples = raw
                elif isinstance(raw, dict):
                    self.golden_examples = raw.get("examples", [])
                else:
                    self.golden_examples = []
            except Exception as exc:
                logger.warning(f"CopilotConfigStore: Failed to load golden_examples.json: {exc}")
                self.golden_examples = []
        else:
            self.golden_examples = []

        return {
            "playbook_version": self.playbook.get("version", "missing"),
            "templates_count": len(self.playbook.get("verbatim_pinned_templates", {})),
            "golden_count": len(self.golden_examples),
            "persona_chars": len(self.persona_md),
            "skill_chars": len(self.skill_md),
            "matrix_chars": len(self.decision_matrix_md),
            "fingerprint_chars": len(self.style_fingerprint_md),
            "anti_patterns_chars": len(self.anti_patterns_md),
        }

    def get_template(self, key: str) -> str:
        templates = self.playbook.get("verbatim_pinned_templates", {}) or {}
        if key in templates:
            return str(templates[key])
        canned = self.playbook.get("observed_canned_templates_active", {}) or {}
        return str(canned.get(key, ""))

    def get_price_floor(self) -> Dict[str, Any]:
        floor = self.playbook.get("hard_price_floor", {}) or {}
        return {
            "exchange_min_usd": int(floor.get("exchange_min_usd", 30)),
            "external_min_usd": int(floor.get("external_min_usd", 50)),
            "weekly_fallback_allowed": bool(floor.get("weekly_fallback_allowed", True)),
            "weekly_fallback_min_egp": int(floor.get("weekly_fallback_min_egp", 520)),
        }

    def get_forbidden_terms(self) -> List[str]:
        rules = self.playbook.get("confidentiality_rules", {}) or {}
        terms = rules.get("forbidden_terms", [])
        if not terms:
            return ["autotele", "اوتوتيلي", "أوتوتيلي", "اوتو تيلي", "أوتو تيلي"]
        return [str(t).lower() for t in terms]

    def get_network_folder_url(self) -> str:
        """Return our permanent live channels folder link."""
        return os.getenv("TAMER_ADDLIST_URL", "").strip() or PERMANENT_NETWORK_FOLDER_URL

    def get_env_action_template(self, action_tag: str) -> Optional[str]:
        """Return locked .env template text for deterministic 2nd-bubble injection."""
        tag = (action_tag or "NONE").upper().strip()
        if tag == "SEND_BINANCE_PAYMENT":
            val = os.getenv("BINANCE_PAYMENT_TEMPLATE", "").strip()
            return val.replace("\\n", "\n") if val else None
        if tag == "REQUEST_ADMIN_EXCHANGE":
            val = os.getenv("ADMIN_REQUEST_EXCHANGE_TEMPLATE", "").strip()
            return val.replace("\\n", "\n") if val else None
        if tag == "REQUEST_ADMIN_EXTERNAL":
            val = os.getenv("ADMIN_REQUEST_EXTERNAL_TEMPLATE", "").strip()
            return val.replace("\\n", "\n") if val else None
        if tag == "SEND_NETWORK_FOLDER":
            url = self.get_network_folder_url()
            return f"تقدر تشوف شبكتنا هنا:\n{url}" if url else None
        if tag == "REQUEST_ADMIN":
            val = os.getenv("ADMIN_REQUEST_EXCHANGE_TEMPLATE", "").strip()
            return val.replace("\\n", "\n") if val else None
        return None

    def get_golden_examples(self, intent: str, limit: int = 3) -> List[Dict[str, Any]]:
        if not self.golden_examples or limit <= 0:
            return []
        intent_norm = (intent or "").lower()
        exact = []
        fallback = []
        for ex in self.golden_examples:
            ex_intent = str(ex.get("intent", "") or ex.get("category", "")).lower()
            if intent_norm and (intent_norm in ex_intent or ex_intent in intent_norm):
                exact.append(ex)
            else:
                fallback.append(ex)
        return (exact + fallback)[:limit]
