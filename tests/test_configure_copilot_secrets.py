"""
tests/test_configure_copilot_secrets.py
Unit tests for scripts/configure_copilot_secrets.py pure helpers.
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scripts.configure_copilot_secrets import format_env_value, merge_env_content
from app.sales_copilot.config_store import CopilotConfigStore


class TestConfigureCopilotSecrets(unittest.TestCase):
    def test_merge_env_content_updates_preserves_and_appends(self):
        existing = (
            "# Existing config\n"
            "DB_HOST=postgres\n"
            "REDIS_HOST=redis\n"
            "COPILOT_ENABLED=false\n"
            "COPILOT_DRY_RUN=true\n"
        )
        merged = merge_env_content(
            existing,
            {
                "COPILOT_ENABLED": "true",
                "GEMINI_API_KEY": "AQ.test_key_placeholder",
                "COPILOT_BOT_TOKEN": None,
                "TAMER_ADDLIST_URL": "",
            },
        )
        self.assertIn("# Existing config", merged)
        self.assertIn("DB_HOST=postgres", merged)
        self.assertIn("REDIS_HOST=redis", merged)
        self.assertIn("COPILOT_ENABLED=true", merged)
        self.assertNotIn("COPILOT_ENABLED=false", merged)
        self.assertIn("COPILOT_DRY_RUN=true", merged)
        self.assertIn("# ── AI Sales Copilot ──", merged)
        self.assertIn("GEMINI_API_KEY=AQ.test_key_placeholder", merged)
        self.assertNotIn("COPILOT_BOT_TOKEN=", merged)
        self.assertNotIn("TAMER_ADDLIST_URL=", merged)

    def test_format_env_value_roundtrip_with_dotenv_and_config_store(self):
        from dotenv import dotenv_values

        multiline = "Binance Pay ID: 123456789\nUSDT (TRC20): TEST_NETWORK_ONLY"
        encoded = format_env_value(multiline)
        self.assertNotIn("\n", encoded)

        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".env", delete=False) as tf:
            tf.write(f"BINANCE_PAYMENT_TEMPLATE={encoded}\n")
            tmp_path = tf.name

        try:
            parsed = dotenv_values(tmp_path)
            old_val = os.environ.get("BINANCE_PAYMENT_TEMPLATE")
            os.environ["BINANCE_PAYMENT_TEMPLATE"] = parsed["BINANCE_PAYMENT_TEMPLATE"]
            try:
                hydrated = CopilotConfigStore().get_env_action_template("SEND_BINANCE_PAYMENT")
                self.assertEqual(hydrated, multiline)
            finally:
                if old_val is None:
                    os.environ.pop("BINANCE_PAYMENT_TEMPLATE", None)
                else:
                    os.environ["BINANCE_PAYMENT_TEMPLATE"] = old_val
        finally:
            os.unlink(tmp_path)


if __name__ == "__main__":
    unittest.main()
