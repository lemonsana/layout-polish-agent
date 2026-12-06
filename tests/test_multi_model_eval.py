"""Offline regression tests for T6 multi-vendor LLM benchmark matrix, validators, and secret redaction."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.agent.eval_matrix import run_multi_model_eval  # noqa: E402
from layout_polish.agent.eval_tasks import build_fixed_eval_suite  # noqa: E402
from layout_polish.agent.llm_client import (  # noqa: E402
    DEFAULT_VENDOR_PRESETS,
    ModelEndpoint,
    call_chat_completion,
    describe_endpoint_status,
    redact_secrets,
    resolve_endpoint,
)
from layout_polish.agent.semantic import extract_json_object  # noqa: E402
from layout_polish.cli import main as cli_main  # noqa: E402


def _mock_perfect_response(ep: ModelEndpoint, _sys: str, user_prompt: str, _temp: float, _to: int) -> dict[str, object]:
    """Generate schema-valid, grounded JSON responses derived from the real task prompt."""
    data = json.loads(user_prompt)

    # M1 pin labels task
    if "headers" in data:
        headers_out = []
        for h in data["headers"]:
            des = h["designator"]
            block = (h.get("block_title") or "").lower()
            pins_out = []
            for p in h["pins"]:
                net = (p.get("net") or "").upper()
                if net == "GND":
                    lbl = "GND"
                elif net == "+3V3":
                    lbl = "3V3"
                elif net in ("OLED_SCL", "PA9") or ("oled" in block and p["pin"] == "3"):
                    lbl = "SCL"
                elif net in ("OLED_SDA", "PA10") or ("oled" in block and p["pin"] == "4"):
                    lbl = "SDA"
                elif net in ("PA13", "SWDIO"):
                    lbl = "SWDIO"
                elif net in ("PA14", "SWCLK"):
                    lbl = "SWCLK"
                elif "电流输出" in block:
                    lbl = "IOUT"
                elif "电压采集" in block:
                    lbl = "VIN"
                else:
                    lbl = f"P{p['pin']}"
                pins_out.append({"pin": p["pin"], "label": lbl, "confidence": 0.98})
            headers_out.append({"designator": des, "interface_type": "HEADER", "pins": pins_out})
        # Also test <think> + fenced JSON extraction for DeepSeek/reasoning style
        if ep.vendor == "DeepSeek":
            text = "<think>analyze schematic</think>\n```json\n" + json.dumps({"headers": headers_out}, ensure_ascii=False) + "\n```"
        else:
            text = json.dumps({"headers": headers_out}, ensure_ascii=False)
        return {"vendor": ep.vendor, "model": ep.model, "content": text, "usage": {"total_tokens": 120}}

    # M4 diff pair task
    if "pcb_nets" in data and "rule_detected_pairs" in data:
        nets = set(data["pcb_nets"])
        if "PA12" in nets and "PA11" in nets:
            payload = {
                "implicit_pairs": [{"protocol": "USB", "pos_net": "PA12", "neg_net": "PA11", "confidence": 0.97, "reason": "USB1 Dp/Dn"}],
                "exclude_analog_pairs": [],
            }
        else:
            payload = {
                "implicit_pairs": [],
                "exclude_analog_pairs": [{"pos_net": "IN+", "neg_net": "IN-", "reason": "INA199 电流检测输入"}],
            }
        return {"vendor": ep.vendor, "model": ep.model, "content": json.dumps(payload, ensure_ascii=False), "usage": {"total_tokens": 90}}

    # M5 domain annotation task
    if "components" in data and "pcb_title" in data:
        comps = {c["designator"]: c for c in data["components"]}
        if "U1" in comps and "MT3608" in comps["U1"]["model"]:
            payload = {
                "component_domains": {
                    "U1": "POWER_SWITCHING",
                    "U2": "POWER_LINEAR",
                    "U4": "ANALOG",
                    "U5": "ANALOG",
                    "U7": "ANALOG",
                    "U8": "ANALOG",
                    "U6": "DIGITAL",
                    "USB1": "INTERFACE",
                },
                "analog_nets": ["IN+", "IN-", "PA5"],
            }
        else:
            payload = {
                "component_domains": {
                    "U2": "POWER_LINEAR",
                    "U4": "ANALOG",
                    "U5": "ANALOG",
                    "U8": "DIGITAL",
                    "U3": "DIGITAL",
                    "USB1": "INTERFACE",
                },
                "analog_nets": ["VS1_ADC", "VS1_OUT", "VS2_ADC", "VS2_OUT"],
            }
        return {"vendor": ep.vendor, "model": ep.model, "content": json.dumps(payload, ensure_ascii=False), "usage": {"total_tokens": 110}}

    # M3 / M5 remediation summary task
    audit_ctx = data.get("audit_context") or {}
    if "counts_by_type" in audit_ctx:
        payload = {
            "focus": "M3",
            "priority": "P0",
            "summary": "优先整改 U4 与 U5 的先芯片后电容走线及 C12 远距地过孔。",
            "actions": [
                {"issue_type": "REVERSED_ORDER", "designator": "U4", "net": "+3V3", "step": "电源干线先经过 C7 再连至 U4.1"},
                {"issue_type": "REVERSED_ORDER", "designator": "U5", "net": "+3V3", "step": "调整 U5.5 供电路径先接 C15"},
                {"issue_type": "GND_VIA_TOO_FAR", "designator": "C12", "net": "GND", "step": "在 C12 地焊盘旁就近补打 GND 过孔"},
            ],
        }
    else:
        payload = {
            "focus": "M5",
            "ground_strategy": "KEEP_UNIFIED_GND",
            "priority": "P1",
            "summary": "保持统一完整 GND 地平面不盲目割地，整改 U2 回流与 U1/PA5 分区混排。",
            "actions": [
                {"category": "POWER_RETURN_PLANE", "target": "U2", "step": "清理 U2 下方 L2 参考层的 VBUS 走线并补打 GND 过孔"},
                {"category": "GND_VIA", "target": "U1", "step": "在 U1 关联电容 C1/C2 旁就近补打地过孔"},
                {"category": "DOMAIN_MIXING", "target": "PA5", "step": "将模拟走线 PA5 与 D1/C3 拉开至 8mm 以上物理分区"},
            ],
        }
    return {"vendor": ep.vendor, "model": ep.model, "content": json.dumps(payload, ensure_ascii=False), "usage": {"total_tokens": 130}}


class TestMultiVendorPresetsAndRedaction(unittest.TestCase):
    def test_ten_plus_vendor_presets_aliases_and_env_overrides(self) -> None:
        self.assertGreaterEqual(len(DEFAULT_VENDOR_PRESETS), 10)
        vendors = {p.vendor for p in DEFAULT_VENDOR_PRESETS}
        for required in (
            "Google-Gemini",
            "DeepSeek",
            "Alibaba-Qwen",
            "Zhipu-GLM",
            "Moonshot-Kimi",
            "ByteDance-Doubao",
            "MiniMax",
            "SiliconFlow",
            "OpenRouter",
            "OpenAI",
            "Groq",
            "Ollama-Local",
        ):
            self.assertIn(required, vendors)

        # Case-insensitive & short aliases resolve cleanly
        self.assertEqual(resolve_endpoint("siliconflow").vendor, "SiliconFlow")  # type: ignore[union-attr]
        self.assertEqual(resolve_endpoint("openrouter").vendor, "OpenRouter")  # type: ignore[union-attr]
        self.assertEqual(resolve_endpoint("qwen").vendor, "Alibaba-Qwen")  # type: ignore[union-attr]
        self.assertEqual(resolve_endpoint("ollama").vendor, "Ollama-Local")  # type: ignore[union-attr]

        with mock.patch.dict(
            os.environ,
            {
                "SILICONFLOW_API_KEY": "sk-dummy-sf-1234567890",
                "SILICONFLOW_MODEL": "deepseek-ai/DeepSeek-V3",
                "OPENROUTER_BASE_URL": "https://openrouter.example.com/api/v1",
            },
            clear=False,
        ):
            sf = resolve_endpoint("SiliconFlow")
            or_ep = resolve_endpoint("OpenRouter")
            assert sf is not None and or_ep is not None
            self.assertEqual(sf.model, "deepseek-ai/DeepSeek-V3")
            self.assertEqual(or_ep.base_url, "https://openrouter.example.com/api/v1")

    def test_secret_redaction_and_json_extraction_with_think_tags(self) -> None:
        fake_key = "sk-test-secret-9876543210abcdef"
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": fake_key}, clear=False):
            scrubbed = redact_secrets(f"Authorization: Bearer {fake_key}; raw={fake_key}; url=https://x?key=mysecretval123")
            self.assertNotIn(fake_key, scrubbed)
            self.assertNotIn("mysecretval123", scrubbed)
            self.assertIn("[REDACTED]", scrubbed)

            # Error message from call_chat_completion also scrubs leaked key
            ep = resolve_endpoint("DeepSeek")
            assert ep is not None
            with mock.patch("urllib.request.urlopen", side_effect=OSError(f"failed with {fake_key}")):
                with self.assertRaises(RuntimeError) as ctx:
                    call_chat_completion(ep, "sys", "usr")
                self.assertNotIn(fake_key, str(ctx.exception))
                self.assertIn("[REDACTED]", str(ctx.exception))

        parsed = extract_json_object('<think>reasoning {"noise":1}</think>\n```json\n{"ok": true, "v": 2}\n```')
        self.assertEqual(parsed, {"ok": True, "v": 2})


class TestEvalTasksAndValidators(unittest.TestCase):
    def test_fixed_suite_validators_accept_valid_and_reject_hallucinations(self) -> None:
        suite = build_fixed_eval_suite(ROOT / "samples")
        self.assertEqual(len(suite), 8)
        by_id = {c.task_id: c for c in suite}
        self.assertEqual(
            {c.board_name for c in suite},
            {"stm32f405_board", "current_0_20ma_board", "usb_hub_board"},
        )

        # Positive path for all 8 tasks
        dummy_ep = ModelEndpoint("Google-Gemini", "gemini-3.5-flash-lite", "https://example.invalid/v1", "GEMINI_API_KEY")
        for case in suite:
            resp = _mock_perfect_response(dummy_ep, case.system_prompt, case.user_prompt, 0.05, 30)
            parsed = extract_json_object(str(resp["content"]))
            out = case.validate(parsed, str(resp["content"]))
            self.assertTrue(out.passed, f"{case.task_id} failed unexpectedly: {out.summary} / {out.hallucinations}")
            self.assertTrue(out.schema_valid)
            self.assertTrue(out.anti_hallucination_ok)

        # Negative / anti-hallucination checks
        # 1. M1 corrupts GND & invents nonexistent pin
        bad_m1 = by_id["m1_pin_labels_usbhub"].validate(
            {"headers": [{"designator": "H1", "pins": [{"pin": "1", "label": "FOO"}, {"pin": "99", "label": "X"}]}]},
            "",
        )
        self.assertFalse(bad_m1.passed)
        self.assertFalse(bad_m1.anti_hallucination_ok)

        # 2. M4 fabricates nonexistent net & treats crystal as diff pair
        bad_m4 = by_id["m4_implicit_diff_stm32"].validate(
            {
                "implicit_pairs": [
                    {"protocol": "USB", "pos_net": "PA12", "neg_net": "PA11"},
                    {"protocol": "HIGH_SPEED", "pos_net": "OSC_IN", "neg_net": "OSC32_IN"},
                    {"protocol": "USB", "pos_net": "FAKE_NET_99", "neg_net": "PA11"},
                ],
                "exclude_analog_pairs": [],
            },
            "",
        )
        self.assertFalse(bad_m4.passed)
        self.assertFalse(bad_m4.anti_hallucination_ok)

        # 3. M5 hallucinates U99 and marks GND as analog net
        bad_m5 = by_id["m5_domains_current"].validate(
            {"component_domains": {"U99": "ANALOG", "U1": "POWER_SWITCHING"}, "analog_nets": ["GND"]},
            "",
        )
        self.assertFalse(bad_m5.passed)
        self.assertFalse(bad_m5.anti_hallucination_ok)

        # 4. M3 remediation cites U99
        bad_m3 = by_id["m3_remediation_stm32"].validate(
            {
                "focus": "M3",
                "priority": "P0",
                "summary": "调整 U99",
                "actions": [{"issue_type": "REVERSED_ORDER", "designator": "U99", "net": "+3V3", "step": "修改 U99"}],
            },
            "",
        )
        self.assertFalse(bad_m3.passed)
        self.assertFalse(bad_m3.anti_hallucination_ok)


class TestMultiModelEvalEndToEndMock(unittest.TestCase):
    def test_twelve_vendor_mock_matrix_and_cli_integration(self) -> None:
        # Configure 10 cloud keys + reachable Ollama + leave MiniMax unconfigured to test mixed status reporting
        env_patch = {
            "GEMINI_API_KEY": "AIzaSyDummyKeyForUnitTest1234567890",
            "GOOGLE_API_KEY": "",
            "DEEPSEEK_API_KEY": "sk-dummy-deepseek-1234567890",
            "DASHSCOPE_API_KEY": "sk-dummy-qwen-1234567890",
            "ZHIPU_API_KEY": "zhipu-dummy-key-1234567890",
            "MOONSHOT_API_KEY": "sk-dummy-kimi-1234567890",
            "ARK_API_KEY": "ark-dummy-doubao-1234567890",
            "MINIMAX_API_KEY": "",  # intentionally unconfigured
            "SILICONFLOW_API_KEY": "sk-dummy-sf-1234567890",
            "OPENROUTER_API_KEY": "sk-or-v1-dummy-1234567890",
            "OPENAI_API_KEY": "sk-dummy-openai-1234567890",
            "GROQ_API_KEY": "gsk_dummy_groq_1234567890",
        }

        with tempfile.TemporaryDirectory() as td:
            md_path = Path(td) / "matrix.md"
            log_path = Path(td) / "eval_log.json"

            with mock.patch.dict(os.environ, env_patch, clear=False):
                with mock.patch("layout_polish.agent.llm_client.probe_local_service", return_value=(True, "reachable")):
                    res = run_multi_model_eval(
                        samples_dir=ROOT / "samples",
                        md_out=md_path,
                        log_out=log_path,
                        probe_local=True,
                        chat_fn=_mock_perfect_response,
                        reproduce_command="python scripts/eval_models.py",
                    )

            log = res["log"]
            self.assertEqual(log["summary"]["total_vendors"], 12)
            self.assertEqual(log["summary"]["tested_vendors"], 11)
            self.assertEqual(log["summary"]["passed_vendors"], 11)
            self.assertEqual(log["summary"]["skipped_vendors"], 1)

            by_v = {v["vendor"]: v for v in log["vendors"]}
            self.assertEqual(by_v["MiniMax"]["status"], "SKIPPED_UNCONFIGURED")
            self.assertEqual(by_v["MiniMax"]["pending_env"], "MINIMAX_API_KEY")
            self.assertEqual(by_v["Google-Gemini"]["status"], "PASS")
            self.assertEqual(by_v["DeepSeek"]["tasks_passed"], 8)
            self.assertEqual(by_v["Ollama-Local"]["status"], "PASS")

            # Verify zero secrets appear in saved Markdown & JSON log
            md_txt = md_path.read_text(encoding="utf-8")
            log_txt = log_path.read_text(encoding="utf-8")
            for secret_val in env_patch.values():
                if secret_val:
                    self.assertNotIn(secret_val, md_txt)
                    self.assertNotIn(secret_val, log_txt)
            self.assertIn("Google-Gemini", md_txt)
            self.assertIn("SiliconFlow", md_txt)
            self.assertIn("OpenRouter", md_txt)
            self.assertIn("MINIMAX_API_KEY", md_txt)

            # Verify Ollama unreachable produces SKIPPED_LOCAL_UNAVAILABLE fast
            with mock.patch("layout_polish.agent.llm_client.probe_local_service", return_value=(False, "conn refused")):
                st = describe_endpoint_status(resolve_endpoint("Ollama-Local"), probe_local=True)  # type: ignore[arg-type]
                self.assertFalse(st["ready"])

            # Verify CLI `layout-polish eval-models` works end-to-end with mocked completion
            buf = io.StringIO()
            cli_md = Path(td) / "cli_matrix.md"
            cli_log = Path(td) / "cli_log.json"
            with mock.patch.dict(os.environ, env_patch, clear=False):
                with mock.patch("layout_polish.agent.eval_matrix.call_chat_completion", side_effect=lambda ep, sp, up, temperature=0.05, timeout=45: _mock_perfect_response(ep, sp, up, temperature, timeout)):
                    with redirect_stdout(buf):
                        rc = cli_main(
                            [
                                "eval-models",
                                "--vendors",
                                "Google-Gemini,SiliconFlow,MiniMax",
                                "--tasks",
                                "m4_implicit_diff_stm32,m1_pin_labels_usbhub",
                                "--no-local-probe",
                                "--md-out",
                                str(cli_md),
                                "--log-out",
                                str(cli_log),
                            ]
                        )
            self.assertEqual(rc, 0)
            cli_out = json.loads(buf.getvalue())
            self.assertEqual(cli_out["summary"]["total_vendors"], 3)
            self.assertEqual(cli_out["summary"]["passed_vendors"], 2)
            self.assertEqual(cli_out["summary"]["skipped_vendors"], 1)

    def test_scripts_eval_models_cli_help(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "eval_models.py"), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("eval_models.py", proc.stdout)
        self.assertIn("--vendors", proc.stdout)


if __name__ == "__main__":
    unittest.main()
