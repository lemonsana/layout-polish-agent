"""Batch E P2-5/P2-6/P1-19: config trust, HTTP gate, preset truth."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from layout_polish.agent.llm_client import (  # noqa: E402
    ALLOW_CWD_ENV_VAR,
    ALLOW_INSECURE_HTTP_VAR,
    PRESET_COUNT,
    PRESET_NAMES,
    LLMConfigError,
    ModelEndpoint,
    env_file_security,
    load_local_env,
    save_env_key,
    validate_endpoint,
)
from layout_polish.egress import build_manifest  # noqa: E402


class TestConfigTrust(unittest.TestCase):
    def test_cwd_env_not_loaded_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cwd = Path(td)
            (cwd / ".env").write_text("LLM_MODEL=cwd-model\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("LLM_MODEL", None)
                os.environ.pop(ALLOW_CWD_ENV_VAR, None)
                with mock.patch("pathlib.Path.cwd", return_value=cwd):
                    load_local_env()
                self.assertNotEqual(os.environ.get("LLM_MODEL"), "cwd-model")
                os.environ[ALLOW_CWD_ENV_VAR] = "1"
                with mock.patch("pathlib.Path.cwd", return_value=cwd):
                    load_local_env()
                self.assertEqual(os.environ.get("LLM_MODEL"), "cwd-model")

    def test_save_env_key_tightens_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / ".env"
            target.write_text("LLM_MODEL=x\n", encoding="utf-8")
            if os.name != "nt":
                os.chmod(target, 0o644)
            save_env_key("LLM_MODEL", "y", env_path=target)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            info = env_file_security(target)
            self.assertEqual(info["config_source"], str(target))
            self.assertIn("明文", info["plaintext_warning"])


class TestHttpGate(unittest.TestCase):
    def _ep(self, url: str) -> ModelEndpoint:
        return ModelEndpoint("X", "m", url, api_key="k")

    def test_nonlocal_http_refused(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ALLOW_INSECURE_HTTP_VAR, None)
            with self.assertRaises(LLMConfigError):
                validate_endpoint(self._ep("http://example.com/v1"))
            with self.assertRaises(LLMConfigError):
                validate_endpoint(self._ep("http://192.168.1.10:8000/v1"))

    def test_loopback_http_and_https_allowed(self) -> None:
        validate_endpoint(self._ep("http://127.0.0.1:11434/v1"), require_api_key=False)
        validate_endpoint(self._ep("https://example.com/v1"))

    def test_insecure_exception_needs_switch_and_manifest_warns(self) -> None:
        with mock.patch.dict(os.environ, {ALLOW_INSECURE_HTTP_VAR: "1"}):
            validate_endpoint(self._ep("http://example.com/v1"))
        manifest = build_manifest(purpose="generic_llm",
                                  destination_origin="http://example.com")
        self.assertEqual(manifest["transport"], "plaintext_http")
        self.assertIn("transport_warning", manifest)


class TestPresetTruth(unittest.TestCase):
    def test_preset_count_is_code_truth(self) -> None:
        self.assertEqual(PRESET_COUNT, 10)
        self.assertEqual(len(PRESET_NAMES), 10)
        self.assertIn("vLLM-Local", PRESET_NAMES)
        self.assertNotIn("ByteDance-Doubao", PRESET_NAMES)

    def test_frontend_counts_match(self) -> None:
        for rel in ("src/layout_polish/server/static/index.html",
                    "src/layout_polish/server/static/app.js",
                    "studio/src/components/FloatingRail.tsx",
                    "extensions/layout-polish-eext/iframe/index.html"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("12 家", text, rel)
            self.assertNotIn("12家", text, rel)


if __name__ == "__main__":
    unittest.main()
