# 多厂商大模型横向兼容评测报告（T6 · Multi-Model Evaluation Matrix）

> **零密钥脱敏保证**：本报告与同目录脱敏 JSON 日志均经过 `redact_secrets()` 全量清洗，仅记录模型名称、脱敏输出摘要、确定性校验指标与待配环境变量名，绝不包含任何 API Key、Token 或认证请求头。

## 1. 评测基线与固定测试集

- **评测时间（UTC）**：`2026-12-07T13:28:43Z`
- **Git 基线版本**：`4ba3214` (working tree modified)（分支 `feat/drc-gate-eval-t6`）
- **评测模式**：`live`
- **复现命令**：`python scripts/eval_models.py`
- **实测统计**：覆盖 **10** 家 OpenAI 兼容厂商预设；本机实测 **2** 家（全过 PASS **1** 家、部分通过 PARTIAL **0** 家；其余 **8** 家未配 Key 或本地服务未启动，已标出待配环境变量）。

### 固定 3 套 `.eprj3` 真实工程测试集

| 工程名 | 器件数 | 走线数 | 过孔数 | 铺铜数 | 网络数 | 原理图 `.esch2` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `stm32f405_board` | 62 | 979 | 139 | 5 | 71 | ✅ |
| `current_0_20ma_board` | 78 | 710 | 162 | 7 | 47 | ✅ |
| `usb_hub_board` | 66 | 1026 | 150 | 6 | 47 | ✅ |

## 2. 多厂商横向兼容对比矩阵（同一版本 · 同一 Prompt · 同一测试集）

| 厂商 | 模型 | 环境变量 / 状态说明 | 评测状态 | 通过用例 | Schema 合法率 | 关键字段命中率 | 防幻觉通过率 | 平均耗时 |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Google-Gemini** | `gemini-3.5-flash-lite` | `LLM_API_KEY` 已就绪 | ❌ FAIL | **0 / 8** | 0% | 0.0% | 0% | 30020 ms |
| **DeepSeek** | `deepseek-chat` | `LLM_API_KEY` 已就绪 | ✅ PASS | **8 / 8** | 100% | 98.2% | 100% | 3957 ms |
| **OpenAI** | `gpt-4o-mini` | 待配 `OPENAI_API_KEY` | ⚪ 待配 Key | — / 8 | — | — | — | — |
| **Alibaba-Qwen** | `qwen-plus` | 待配 `DASHSCOPE_API_KEY` | ⚪ 待配 Key | — / 8 | — | — | — | — |
| **Zhipu-GLM** | `glm-4-plus` | 待配 `ZHIPU_API_KEY` | ⚪ 待配 Key | — / 8 | — | — | — | — |
| **Moonshot-Kimi** | `moonshot-v1-32k` | 待配 `MOONSHOT_API_KEY` | ⚪ 待配 Key | — / 8 | — | — | — | — |
| **SiliconFlow** | `Qwen/Qwen2.5-72B-Instruct` | 待配 `SILICONFLOW_API_KEY` | ⚪ 待配 Key | — / 8 | — | — | — | — |
| **OpenRouter** | `openai/gpt-4o-mini` | 待配 `OPENROUTER_API_KEY` | ⚪ 待配 Key | — / 8 | — | — | — | — |
| **Ollama-Local** | `qwen2.5:14b` | 待配 `启动本地 OpenAI 兼容服务（http://127.0.0.1:11434/v1）并确认模型 qwen2.5:14b 可用` | ⚪ 待启本地服务 | — / 8 | — | — | — | — |
| **vLLM-Local** | `Qwen/Qwen2.5-14B-Instruct` | 待配 `启动本地 OpenAI 兼容服务（http://127.0.0.1:8000/v1）并确认模型 Qwen/Qwen2.5-14B-Instruct 可用` | ⚪ 待启本地服务 | — / 8 | — | — | — | — |

## 3. 已实测厂商逐任务明细

### Google-Gemini（`gemini-3.5-flash-lite` · `FAIL` · 总耗时 240159 ms）

| 用例 ID | 工程 | 预期核心指标 | 实测校验摘要 | Schema | 命中率 | 防幻觉 | 耗时 | 结果 |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| `m1_pin_labels_current` | `current_0_20ma_board` | CN1/CN2->IOUT+GND, CN3->VIN+GND, H1->GND/3V3/SCL/SDA, H2->3V3/SWCLK/SWDIO/GND (14/14) | 请求异常：Google-Gemini 请求失败 (HTTP 502)：Backend error: dial tcp [2001:4860:4842:400::]:443: i/o timeout (tunnel generativelanguage | ❌ | 0% | ❌ | 30090 ms | ❌ |
| `m1_pin_labels_usbhub` | `usb_hub_board` | H1->GND/3V3/SCL/SDA, H2->GND/SWDIO/SWCLK/3V3 (8/8) | 请求异常：Google-Gemini 请求失败 (HTTP 502)：Backend error: dial tcp [2001:4860:4842:400::]:443: i/o timeout (tunnel generativelanguage | ❌ | 0% | ❌ | 30017 ms | ❌ |
| `m4_implicit_diff_stm32` | `stm32f405_board` | implicit_pairs 命中 USB PA12/PA11，不误排除 USB_D+/D-，不误判晶振/单端信号 | 请求异常：Google-Gemini 请求失败 (HTTP 502)：Backend error: dial tcp [2001:4860:4842:400::]:443: i/o timeout (tunnel generativelanguage | ❌ | 0% | ❌ | 30005 ms | ❌ |
| `m4_analog_excl_current` | `current_0_20ma_board` | exclude_analog_pairs 命中 IN+/IN-，保留 USB_D+/USB_D-，不把运放/UART/SWD 误判为差分对 | 请求异常：Google-Gemini 请求失败 (HTTP 502)：Backend error: dial tcp [2001:4860:4842:400::]:443: i/o timeout (tunnel generativelanguage | ❌ | 0% | ❌ | 30004 ms | ❌ |
| `m5_domains_current` | `current_0_20ma_board` | U1->POWER_SWITCHING, U2->POWER_LINEAR, U4/U5/U7/U8->ANALOG, U6->DIGITAL, USB1->INTERFACE + 模拟网络 | 请求异常：Google-Gemini 请求失败 (HTTP 502)：Backend error: dial tcp [2001:4860:4842:400::]:443: i/o timeout (tunnel generativelanguage | ❌ | 0% | ❌ | 30016 ms | ❌ |
| `m5_domains_usbhub` | `usb_hub_board` | U2->POWER_LINEAR, U4/U5->ANALOG, U8->DIGITAL, U3->DIGITAL/INTERFACE, USB1->INTERFACE + VS1/VS2 模拟网 | 请求异常：Google-Gemini 请求失败 (HTTP 502)：Backend error: dial tcp [2001:4860:4842:400::]:443: i/o timeout (tunnel generativelanguage | ❌ | 0% | ❌ | 30005 ms | ❌ |
| `m3_remediation_stm32` | `stm32f405_board` | priority=P0, 覆盖 REVERSED_ORDER+DAISY_CHAIN/GND_VIA_TOO_FAR，引用真位号 U4/U5/C* 与真网络 | 请求异常：Google-Gemini 请求失败 (HTTP 502)：Backend error: dial tcp [2001:4860:4842:400::]:443: i/o timeout (tunnel generativelanguage | ❌ | 0% | ❌ | 30005 ms | ❌ |
| `m5_remediation_current` | `current_0_20ma_board` | 保持统一地(KEEP_UNIFIED_GND/FIX_RETURN_PLANE)，覆盖 U1/U2 与模拟混排 PA5/D1/D4 及地过孔/覆盖率建议 | 请求异常：Google-Gemini 请求失败 (HTTP 502)：Backend error: dial tcp [2001:4860:4842:400::]:443: i/o timeout (tunnel generativelanguage | ❌ | 0% | ❌ | 30017 ms | ❌ |

### DeepSeek（`deepseek-chat` · `PASS` · 总耗时 31659 ms）

| 用例 ID | 工程 | 预期核心指标 | 实测校验摘要 | Schema | 命中率 | 防幻觉 | 耗时 | 结果 |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| `m1_pin_labels_current` | `current_0_20ma_board` | CN1/CN2->IOUT+GND, CN3->VIN+GND, H1->GND/3V3/SCL/SDA, H2->3V3/SWCLK/SWDIO/GND (14/14) | 命中 12/14 (86%), 幻觉=0 | ✅ | 86% | ✅ | 12436 ms | ✅ |
| `m1_pin_labels_usbhub` | `usb_hub_board` | H1->GND/3V3/SCL/SDA, H2->GND/SWDIO/SWCLK/3V3 (8/8) | 命中 8/8 (100%), 幻觉=0 | ✅ | 100% | ✅ | 925 ms | ✅ |
| `m4_implicit_diff_stm32` | `stm32f405_board` | implicit_pairs 命中 USB PA12/PA11，不误排除 USB_D+/D-，不误判晶振/单端信号 | 关键项 3/3 (100%), 幻觉=0 | ✅ | 100% | ✅ | 814 ms | ✅ |
| `m4_analog_excl_current` | `current_0_20ma_board` | exclude_analog_pairs 命中 IN+/IN-，保留 USB_D+/USB_D-，不把运放/UART/SWD 误判为差分对 | 关键项 3/3 (100%), 幻觉=0 | ✅ | 100% | ✅ | 725 ms | ✅ |
| `m5_domains_current` | `current_0_20ma_board` | U1->POWER_SWITCHING, U2->POWER_LINEAR, U4/U5/U7/U8->ANALOG, U6->DIGITAL, USB1->INTERFACE + 模拟网络 | 域命中 9/9 (100%), 模拟网=19, 幻觉=0 | ✅ | 100% | ✅ | 1204 ms | ✅ |
| `m5_domains_usbhub` | `usb_hub_board` | U2->POWER_LINEAR, U4/U5->ANALOG, U8->DIGITAL, U3->DIGITAL/INTERFACE, USB1->INTERFACE + VS1/VS2 模拟网 | 域命中 7/7 (100%), 模拟网=2, 幻觉=0 | ✅ | 100% | ✅ | 1223 ms | ✅ |
| `m3_remediation_stm32` | `stm32f405_board` | priority=P0, 覆盖 REVERSED_ORDER+DAISY_CHAIN/GND_VIA_TOO_FAR，引用真位号 U4/U5/C* 与真网络 | 关键项 4/4 (100%), 动作=10, 幻觉=0 | ✅ | 100% | ✅ | 8429 ms | ✅ |
| `m5_remediation_current` | `current_0_20ma_board` | 保持统一地(KEEP_UNIFIED_GND/FIX_RETURN_PLANE)，覆盖 U1/U2 与模拟混排 PA5/D1/D4 及地过孔/覆盖率建议 | 关键项 4/4 (100%), 策略=KEEP_UNIFIED_GND, 幻觉=0 | ✅ | 100% | ✅ | 5903 ms | ✅ |

## 4. 待配环境变量清单（复测即可补全 ≥8~10 家矩阵）

- **OpenAI**（默认模型 `gpt-4o-mini`，`https://api.openai.com/v1`）：OPENAI_API_KEY
- **Alibaba-Qwen**（默认模型 `qwen-plus`，`https://dashscope.aliyuncs.com/compatible-mode/v1`）：DASHSCOPE_API_KEY
- **Zhipu-GLM**（默认模型 `glm-4-plus`，`https://open.bigmodel.cn/api/paas/v4`）：ZHIPU_API_KEY
- **Moonshot-Kimi**（默认模型 `moonshot-v1-32k`，`https://api.moonshot.cn/v1`）：MOONSHOT_API_KEY
- **SiliconFlow**（默认模型 `Qwen/Qwen2.5-72B-Instruct`，`https://api.siliconflow.cn/v1`）：SILICONFLOW_API_KEY
- **OpenRouter**（默认模型 `openai/gpt-4o-mini`，`https://openrouter.ai/api/v1`）：OPENROUTER_API_KEY
- **Ollama-Local**（默认模型 `qwen2.5:14b`，`http://127.0.0.1:11434/v1`）：启动本地 OpenAI 兼容服务（http://127.0.0.1:11434/v1）并确认模型 qwen2.5:14b 可用
- **vLLM-Local**（默认模型 `Qwen/Qwen2.5-14B-Instruct`，`http://127.0.0.1:8000/v1`）：启动本地 OpenAI 兼容服务（http://127.0.0.1:8000/v1）并确认模型 Qwen/Qwen2.5-14B-Instruct 可用

## 5. 一键补跑命令清单（OpenRouter / SiliconFlow / 免费本地 Ollama）

未配置的海外与国内多厂商可通过 **OpenRouter 单 Key** 或 **SiliconFlow 国内聚合 Key** 一键刷齐 ≥8~10 个模型，所有命令均自动脱敏输出：

```powershell
# 1) 全量多厂商预设重跑（读取 .env 中已配厂商 Key + 自动探测本地 Ollama/vLLM）
$env:PYTHONPATH = "src"; python scripts/eval_models.py --all-presets --timeout 45

# 2) OpenRouter 单 Key 跨厂商横向评测（Claude / GPT-4o / Gemini / Llama / Qwen）
$env:LLM_BASE_URL = "https://openrouter.ai/api/v1"; $env:LLM_API_KEY = "<YOUR_OPENROUTER_KEY>"
foreach ($m in @("anthropic/claude-3.5-sonnet","openai/gpt-4o-mini","google/gemini-2.5-flash","meta-llama/llama-3.3-70b-instruct","qwen/qwen-2.5-72b-instruct")) {
  $env:LLM_MODEL = $m; python scripts/eval_models.py --timeout 60
}

# 3) SiliconFlow 硅基流动国内直连（免费/高性价比 Qwen / DeepSeek / GLM）
$env:LLM_BASE_URL = "https://api.siliconflow.cn/v1"; $env:LLM_API_KEY = "<YOUR_SILICONFLOW_KEY>"; $env:LLM_MODEL = "Qwen/Qwen2.5-72B-Instruct"
python scripts/eval_models.py --timeout 60

# 4) 本地零密钥 Ollama（示例拉取 qwen2.5:14b 后直接评测）
ollama pull qwen2.5:14b
$env:LLM_BASE_URL = "http://127.0.0.1:11434/v1"; $env:LLM_MODEL = "qwen2.5:14b"; python scripts/eval_models.py --timeout 60
```
