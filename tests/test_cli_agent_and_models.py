"""Tests for CLI Agent commands (`advise`, `test-model`), unified OpenAI-compatible `.env` config, and validation."""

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
    DEFAULT_LLM_BASE_URL,
    DEFAULT_LLM_MODEL,
    ENV_LLM_API_KEY,
    ENV_LLM_BASE_URL,
    ENV_LLM_MODEL,
    RECOMMENDED_VENDOR,
    LLMConfigError,
    ModelEndpoint,
    is_endpoint_configured,
    load_local_env,
    resolve_endpoint,
    resolve_llm_endpoint,
    save_llm_config,
    validate_endpoint,
)
from layout_polish.cli import main as cli_main

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLES_DIR = REPO_ROOT / "samples"


class TestCliAgentAndModels(unittest.TestCase):
    def test_unified_openai_compatible_config_and_validation(self) -> None:
        self.assertEqual(RECOMMENDED_VENDOR, "llm")
        self.assertEqual(DEFAULT_LLM_BASE_URL, "https://generativelanguage.googleapis.com/v1beta/openai/")
        self.assertEqual(DEFAULT_LLM_MODEL, "gemini-3.5-flash-lite")

        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / ".env"
            clean_env = {
                ENV_LLM_BASE_URL: "",
                ENV_LLM_API_KEY: "",
                ENV_LLM_MODEL: "",
            }
            with mock.patch.dict(os.environ, clean_env, clear=False):
                ep0 = resolve_llm_endpoint()
                self.assertEqual(ep0.base_url, DEFAULT_LLM_BASE_URL)
                self.assertEqual(ep0.model, DEFAULT_LLM_MODEL)
                self.assertEqual(ep0.vendor, "Google-Gemini")
                self.assertFalse(is_endpoint_configured(ep0))
                with self.assertRaises(LLMConfigError) as ctx_missing_key:
                    validate_endpoint(ep0)
                self.assertIn(ENV_LLM_API_KEY, str(ctx_missing_key.exception))

                # Save unified 3 variables for a custom relay
                ep1 = save_llm_config(
                    base_url="https://relay.example.com/v1",
                    api_key="dummy-key-value",
                    model="deepseek-chat",
                    env_path=env_file,
                )
                self.assertTrue(is_endpoint_configured(ep1))
                self.assertEqual(ep1.model, "deepseek-chat")
                self.assertEqual(ep1.base_url, "https://relay.example.com/v1")

                # load_local_env reads saved overrides cleanly
                os.environ.pop(ENV_LLM_MODEL, None)
                loaded = load_local_env(env_file)
                self.assertEqual(loaded.get(ENV_LLM_MODEL), "deepseek-chat")

                # Local Ollama / vLLM endpoints work without LLM_API_KEY
                ep_local = save_llm_config(
                    base_url="http://127.0.0.1:11434/v1",
                    api_key="",
                    model="qwen2.5:14b",
                    env_path=env_file,
                )
                self.assertTrue(ep_local.is_local)
                self.assertEqual(ep_local.vendor, "Ollama-Local")
                self.assertTrue(is_endpoint_configured(ep_local))

                # Malformed base URL fails validation clearly
                with self.assertRaises(LLMConfigError) as ctx_bad_url:
                    validate_endpoint(ModelEndpoint(base_url="not-a-url", model="gpt-4o-mini", api_key="sk-123456"))
                self.assertIn(ENV_LLM_BASE_URL, str(ctx_bad_url.exception))

                with self.assertRaises(LLMConfigError) as ctx_bad_model:
                    validate_endpoint(ModelEndpoint(base_url="https://api.openai.com/v1", model="", api_key="sk-123456"))
                self.assertIn(ENV_LLM_MODEL, str(ctx_bad_model.exception))

                # resolve_endpoint("llm") returns active config; "rules" returns None
                self.assertIsNone(resolve_endpoint("rules"))
                ep_active = resolve_endpoint("llm")
                assert ep_active is not None
                self.assertEqual(ep_active.base_url, "http://127.0.0.1:11434/v1")

    def test_cli_test_model_and_advise_commands(self) -> None:
        fake_pong = {"vendor": "Google-Gemini", "model": DEFAULT_LLM_MODEL, "content": "OK", "usage": None}
        buf1 = io.StringIO()
        env_patch = {
            ENV_LLM_BASE_URL: DEFAULT_LLM_BASE_URL,
            ENV_LLM_API_KEY: "AIza-dummy-test-key-123456",
            ENV_LLM_MODEL: DEFAULT_LLM_MODEL,
        }
        with mock.patch.dict(os.environ, env_patch, clear=False):
            with mock.patch("layout_polish.agent.llm_client.call_chat_completion", return_value=fake_pong):
                with redirect_stdout(buf1):
                    rc1 = cli_main(["test-model", "--allow-cloud-egress"])
        self.assertEqual(rc1, 0)
        res1 = json.loads(buf1.getvalue())
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["vendor"], "Google-Gemini")
        self.assertEqual(res1["reply"], "OK")

        # Offline rules advise on real board (default --vendor is now 'rules')
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(["advise", str(SAMPLES_DIR / "stm32f405_board"), "--focus", "M3"])
        self.assertEqual(rc2, 0)
        res2 = json.loads(buf2.getvalue())
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["source"], "rules")
        self.assertGreater(len(res2["steps"]), 0)

        # pin-labels dry-run also defaults to 'rules' offline
        buf_pl = io.StringIO()
        with redirect_stdout(buf_pl):
            rc_pl = cli_main(["pin-labels", str(SAMPLES_DIR / "usb_hub_board"), "--dry-run"])
        self.assertEqual(rc_pl, 0)
        res_pl = json.loads(buf_pl.getvalue())
        self.assertEqual(res_pl["vendor"], "rules")
        self.assertEqual(res_pl["boards"][0]["summary"]["placed_count"], 8)

        # Explicit --vendor llm invokes OpenAI-compatible client
        fake_adv = {"vendor": "Google-Gemini", "model": DEFAULT_LLM_MODEL, "content": "1. 优先调整 U4.1 去耦电容顺序。"}
        buf3 = io.StringIO()
        with mock.patch.dict(os.environ, env_patch, clear=False):
            with mock.patch("layout_polish.agent.recommender.call_chat_completion", return_value=fake_adv):
                with redirect_stdout(buf3):
                    rc3 = cli_main(["advise", str(SAMPLES_DIR / "stm32f405_board"), "--focus", "M3", "--vendor", "llm", "--allow-cloud-egress"])
        self.assertEqual(rc3, 0)
        res3 = json.loads(buf3.getvalue())
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["source"], "Google-Gemini")
        self.assertIn("U4.1", res3["llm_advice"])


if __name__ == "__main__":
    unittest.main()
