"""Tests for CLI Agent commands (`advise`, `test-model`), Gemini defaults, and `.env` overrides."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from layout_polish.agent.llm_client import (
    DEFAULT_VENDOR_PRESETS,
    RECOMMENDED_VENDOR,
    is_endpoint_configured,
    load_local_env,
    resolve_endpoint,
    save_env_key,
)
from layout_polish.cli import main as cli_main

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLES_DIR = REPO_ROOT / "samples"


class TestCliAgentAndModels(unittest.TestCase):
    def test_gemini_featured_preset_and_env_overrides(self) -> None:
        self.assertEqual(RECOMMENDED_VENDOR, "Google-Gemini")
        self.assertEqual(DEFAULT_VENDOR_PRESETS[0].vendor, "Google-Gemini")
        self.assertEqual(DEFAULT_VENDOR_PRESETS[0].model, "gemini-3.5-flash-lite")

        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / ".env"
            clean_env = {
                "GEMINI_API_KEY": "",
                "GOOGLE_API_KEY": "",
                "GEMINI_MODEL": "",
                "GEMINI_BASE_URL": "",
            }
            with mock.patch.dict(os.environ, clean_env, clear=False):
                ep0 = resolve_endpoint("Google-Gemini")
                assert ep0 is not None
                self.assertFalse(is_endpoint_configured(ep0))

                save_env_key("GEMINI_API_KEY", "dummy-key-value", env_path=env_file)
                save_env_key("GEMINI_MODEL", "gemini-3.5-flash", env_path=env_file)
                save_env_key("GEMINI_BASE_URL", "https://relay.example.com/v1", env_path=env_file)

                ep1 = resolve_endpoint("Google-Gemini")
                assert ep1 is not None
                self.assertTrue(is_endpoint_configured(ep1))
                self.assertEqual(ep1.model, "gemini-3.5-flash")
                self.assertEqual(ep1.base_url, "https://relay.example.com/v1")

                # GOOGLE_API_KEY acts as fallback when GEMINI_API_KEY is cleared
                save_env_key("GEMINI_API_KEY", "", env_path=env_file)
                os.environ["GOOGLE_API_KEY"] = "fallback-google-key"
                self.assertTrue(is_endpoint_configured(ep1))

                # load_local_env reads saved overrides cleanly
                os.environ.pop("GEMINI_MODEL", None)
                loaded = load_local_env(env_file)
                self.assertEqual(loaded.get("GEMINI_MODEL"), "gemini-3.5-flash")

    def test_cli_test_model_and_advise_commands(self) -> None:
        fake_pong = {"vendor": "Google-Gemini", "model": "gemini-3.5-flash-lite", "content": "OK", "usage": None}
        buf1 = io.StringIO()
        with mock.patch("layout_polish.agent.llm_client.call_chat_completion", return_value=fake_pong):
            with redirect_stdout(buf1):
                rc1 = cli_main(["test-model", "--vendor", "Google-Gemini"])
        self.assertEqual(rc1, 0)
        res1 = json.loads(buf1.getvalue())
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["vendor"], "Google-Gemini")
        self.assertEqual(res1["reply"], "OK")

        # Offline rules advise on real board
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(["advise", str(SAMPLES_DIR / "stm32f405_board"), "--focus", "M3", "--vendor", "rules"])
        self.assertEqual(rc2, 0)
        res2 = json.loads(buf2.getvalue())
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["source"], "rules")
        self.assertGreater(len(res2["steps"]), 0)

        # LLM-enriched advise with mocked Google-Gemini
        fake_adv = {"vendor": "Google-Gemini", "model": "gemini-3.5-flash-lite", "content": "1. 优先调整 U4.1 去耦电容顺序。"}
        buf3 = io.StringIO()
        with mock.patch("layout_polish.agent.recommender.call_chat_completion", return_value=fake_adv):
            with redirect_stdout(buf3):
                rc3 = cli_main(["advise", str(SAMPLES_DIR / "stm32f405_board"), "--focus", "M3", "--vendor", "Google-Gemini"])
        self.assertEqual(rc3, 0)
        res3 = json.loads(buf3.getvalue())
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["source"], "Google-Gemini")
        self.assertIn("U4.1", res3["llm_advice"])


if __name__ == "__main__":
    unittest.main()
