# LayoutPolish Agent —— 嘉立创 EDA PCB 中后期智能体检与丝印美化助手

> **参赛话题**：`#嘉立创EDA AI生态热身赛` & `#嘉立创EDA CLI API AI硬件开发工具生态热身赛`  
> **技术底座**：Python 3.10+ 纯标准库零强制依赖 · 原生解析/写回 `.eprj3`（`.esch2` / `.epcb2`）· `.epro2` 规范解包 · `lceda-pro` CLI（V4.1.70+，实测 V4.1.123）

[![CI](https://github.com/lemonsana/layout-polish-agent/actions/workflows/ci.yml/badge.svg)](./.github/workflows/ci.yml)
[![Python 3.10+ Stdlib](https://img.shields.io/badge/Python-3.10%2B%20Zero--Dep-3776AB?logo=python&logoColor=white)](./pyproject.toml)
[![MCP 9 Tools](https://img.shields.io/badge/MCP-9%20Tools%20stdio-10b981)](./src/layout_polish/mcp_server.py)
[![Tests](https://img.shields.io/badge/Tests-117%20unittest-22c55e)](./tests)
[![License: MIT](https://img.shields.io/badge/License-MIT-f59e0b)](./LICENSE)

![M1 丝印全局无碰撞重排前后对比（samples/usb_hub_board）](./docs/images/m1_silkscreen_before_after.png)

---

## 30 秒看懂核心能力

面向电子工程师与高校团队在 **PCB 布局布线完成 → 打板前** 的中后期收尾痛点，**LayoutPolish Agent** 提供「**1 大自动美化写回 + 4 大隐性布局布线体检**」的确定性几何引擎 × AI 语义协同闭环（所有数值由确定性代码算出，LLM 仅做语义理解与方案建议，零数值幻觉）：

| 模块 | 能力定位 | 解决的真实痛点 |
| :--- | :--- | :--- |
| **M1 · 丝印无碰撞重排 + AI 语义标脚** | **自动美化写回** | 消除**压焊盘、丝印互叠、出板框与倒字**，强化**贴近所属器件**与 `0°`/`90°` 朝向统一（**小过孔不作为避让规则**，避免把位号推远）；结合 `.esch2` 原理图与可选大模型自动为排针/接口生成 `GND`/`3V3`/`SCL`/`SDA`/`SWDIO` 等功能丝印并安全落盘 |
| **M2 · 直角/锐角检测 + 安全 45° 倒角** | **安全倒角写回** | 过滤焊盘/过孔中心假阳性，仅对自由空间 2 度拐点做异网铜皮（走线/焊盘/过孔/`POURED`/板框/禁布区）间距预检与自适应 45° 倒角；危险区与多分支 T 节点优雅跳过，同时提示受影响铺铜与 `Shift+B` 重建 |
| **M3 · 去耦电容空间距离 & BFS 防串接** | **拓扑红线体检** | 精确切分铜线图与三级物理电源源头识别，抓出普通 DRC 看不到的「**先过芯片再接电容 (`REVERSED_ORDER`)**」「**多电容串联 (`DAISY_CHAIN`)**」与「**GND 过孔过远 (`GND_VIA_TOO_FAR`)**」 |
| **M4 · `.esch2`/AI 隐式差分对与 Skew** | **协议分级体检** | 自动识别 `PA12`/`PA11` 等隐式命名 USB/CAN/RS485/ETH 差分对（含串联匹配电阻跨段追踪），精准剔除 `INA199` 等运放 `IN+`/`IN-` 模拟误报，核算物理线长差（Skew）、解耦分叉段与铜层圆弧 `ARC` |
| **M5 · 电源模块地回流 & 跨分割 2D 精检** | **平面红线 + 报告** | 解析真实 `POURED` 实铺铜（`10 mil` 缩放挖空洞 + **十字花热风焊盘连接桥**）与 `REGION` 禁布区，核查 `SY8089`/`MT3608B`/`TLV75733`/`LP5907` 参考层 GND 覆盖率、跨分割交点及统一地模拟/开关电源混排风险，一键生成**零外部 CDN 的交互式 SVG/HTML 红线对比报告** |

---

## 全形态总览（一引擎四端协同）

![LayoutPolish Agent 系统架构与四端形态总览](./docs/images/architecture_overview.png)

| 形态 | 适用场景 | 核心入口与亮点 |
| :--- | :--- | :--- |
| **1. CLI Agent** | 本地脚本自动化、批量流水线、CI 离线门禁 | `layout-polish {doctor,unpack,validate,audit,silkscreen,pin-labels,chamfer,report,advise,eval-models,mcp-config}`，**纯 Python 3.10+ 标准库零依赖** |
| **2. 9 工具零依赖 MCP Server + Skill** | Claude Code / Codex / Antigravity / DeepSeek Harness / OpenCode / Cursor | `layout-polish mcp` + 对外用户态 [`SKILL.md`](./SKILL.md) / [`skills/layout-polish/SKILL.md`](./skills/layout-polish/SKILL.md)；所有写回工具默认 `dry_run=true`；**订阅套餐用户零额外 API Key 挂载** |
| **3. 嘉立创 `.eext` Live Canvas 扩展** | 嘉立创 EDA「全在线」云端工程与本地工程实时改板 | `dist/layout-polish-agent_v0.9.0.eext`（`Alt+Shift+L` 居中浮动弹窗）；置顶「**当前画布（实时直连）**」，单命令组原子修改 **支持 `Ctrl+Z` 一键撤销**、自动重建铺铜、告警坐标点击定位（Click-to-Jump） |
| **4. 独立桌面工作台 LayoutPolish Studio** | 独立全屏 CAD 体检视图、Dry-Run 拉杆对比与 `.epcb2.bak` 快照时间线 | `layout-polish studio` 或双击零黑框 **`LayoutPolishStudio.exe`**（`scripts/build_studio_exe.py`）；Qoder 悬浮胶囊 + Obsidian/浅色双主题 + `.epro2` 拖放解包导入 |

![LayoutPolish Studio 独立桌面工作台实拍](./docs/images/studio_workbench_real.png)

![M5 电源模块地回流、POURED 热风焊盘与跨分割红线诊断](./docs/images/m5_power_split_redline.png)

---

## 一、环境要求与快速安装

- **Python**：`3.10+`（核心解析、M1–M5 体检与写回、MCP Server、SVG/HTML 报告与 CLI **零第三方强制依赖**，仅依赖 Python 标准库）
- **嘉立创 EDA 专业版**：`V4.1.70+`（本机实测 `V4.1.123`；离线只读体检、干跑预演与 HTML/SVG 报告可在无桌面 EDA 的 Linux/CI 环境独立运行）

```powershell
# 1. 克隆仓库
git clone https://github.com/lemonsana/layout-polish-agent.git
cd layout-polish-agent

# 2. （可选）以可编辑模式安装 CLI 命令
pip install -e .

# 或无需安装，直接通过 PYTHONPATH 运行（Windows PowerShell）
$env:PYTHONPATH = "src"
python -m layout_polish.cli --help
```

### 统一三变量 OpenAI 兼容 LLM 配置（`.env`）

复制仓库根目录的 [`.env.example`](./.env.example) 为本地 `.env`（已被 `.gitignore` 忽略），仅需 **3 个通用环境变量**即可接入任意 OpenAI 兼容服务（各厂商官方端点、第三方中转站及本地 Ollama / vLLM）：

```dotenv
LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
LLM_API_KEY=your_api_key_here
LLM_MODEL=gemini-3.5-flash-lite
```

> - **本地服务免 Key**：当 `LLM_BASE_URL` 指向 `127.0.0.1` / `localhost`（如 Ollama `http://127.0.0.1:11434/v1` 或 vLLM `http://127.0.0.1:8000/v1`）时，`LLM_API_KEY` 可留空。
> - **无 Key 离线可用**：未配置 `LLM_API_KEY` 时，确定性物理/几何引擎、`.esch2` 规则引擎（`--vendor rules`）、M1 丝印排版、M2 倒角与 SVG/HTML 报告仍可 100% 离线运行。

<details>
<summary>常见 OpenAI 兼容服务 <code>LLM_BASE_URL</code> 与示例 <code>LLM_MODEL</code> 参考</summary>

| 服务 / 厂商 | `LLM_BASE_URL` | 示例 `LLM_MODEL` |
| :--- | :--- | :--- |
| **Google Gemini（默认）** | `https://generativelanguage.googleapis.com/v1beta/openai/` | `gemini-3.5-flash-lite` |
| **DeepSeek** | `https://api.deepseek.com/v1` | `deepseek-chat` |
| **OpenAI** | `https://api.openai.com/v1` | `gpt-4o-mini` |
| **通义千问（DashScope）** | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` |
| **智谱（GLM）** | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-plus` |
| **Kimi（Moonshot）** | `https://api.moonshot.cn/v1` | `moonshot-v1-32k` |
| **硅基流动（SiliconFlow）** | `https://api.siliconflow.cn/v1` | `Qwen/Qwen2.5-72B-Instruct` |
| **OpenRouter** | `https://openrouter.ai/api/v1` | `openai/gpt-4o-mini` |
| **Ollama（本地）** | `http://127.0.0.1:11434/v1` | `qwen2.5:14b` |
| **vLLM（本地）** | `http://127.0.0.1:8000/v1` | `Qwen/Qwen2.5-14B-Instruct` |

</details>

---

## 二、快速上手与四端使用方式

### 1. CLI Agent 核心命令

```powershell
# 1. 检测本机嘉立创 EDA 专业版 CLI 连接状态（需先打开客户端）
python -m layout_polish.cli doctor

# 2. 将云端导出的 .epro2 工程解包为标准 .eprj3 目录（遵循 TYAxisDirection 规范，默认脱敏）
python -m layout_polish.cli unpack path/to/board.epro2 -o samples/my_board --name my_board

# 3. 执行 M1–M5 4+1 只读体检（自动加载 .esch2 原理图；可选 --vendor llm 启用大模型语义增强）
python -m layout_polish.cli audit samples/stm32f405_board

# 4. 预演 / 执行 M1 丝印重排、M1 排针标脚、M2 安全 45° 倒角（建议先加 --dry-run 预演）
python -m layout_polish.cli silkscreen samples/usb_hub_board --dry-run
python -m layout_polish.cli pin-labels samples/current_0_20ma_board --dry-run
python -m layout_polish.cli chamfer samples/usb_hub_board --dry-run

# 5. 生成独立可打开的可视化 SVG/HTML 红线诊断与前后对比报告
python -m layout_polish.cli report samples/current_0_20ma_board --out report.html
python -m layout_polish.cli report path/to/before.eprj3 --compare-after path/to/after.eprj3 --out compare.html

# 6. 验证 .env 大模型连通性 & 基于真实数据生成改板建议
python -m layout_polish.cli test-model
python -m layout_polish.cli advise samples/stm32f405_board --focus M3
```

### 2. MCP Server 与对外 Agent Skill（订阅套餐零 API Key 挂载）

如果你使用 **Claude Code / OpenAI Codex / Antigravity / DeepSeek Harness / OpenCode / Cursor** 等 AI 宿主订阅套餐，无需填写任何 `LLM_API_KEY`——只需导出 MCP 配置并挂载用户态 [`SKILL.md`](./SKILL.md)（或 [`skills/layout-polish/SKILL.md`](./skills/layout-polish/SKILL.md)），确定性测量交给 LayoutPolish MCP（9 个工具，写回默认 `dry_run=true`），语义解读直接交给宿主自身大模型：

```powershell
# 一键导出可直接粘贴的 mcpServers JSON（默认注入 "PYTHONUTF8": "1" 防 Windows 中文乱码）
python -m layout_polish.cli mcp-config --client claude --skill-path
python -m layout_polish.cli mcp-config --client codex --skill-path
python -m layout_polish.cli mcp-config --client cursor --skill-path
python -m layout_polish.cli mcp-config --client generic --skill-path
```

### 3. 嘉立创 `.eext` Live Canvas 扩展（v0.9.0，云端/本地通用）

1. 打包或直接使用产物：
   ```powershell
   python -m layout_polish.cli build-eext --sync-iframe
   # 生成 dist/layout-polish-agent_v0.9.0.eext
   ```
2. 在嘉立创 EDA 专业版「设置 → 扩展 → 扩展管理器 → 导入扩展文件 (`.eext`)」导入（勾选允许外部交互与显示在顶部菜单），按需启动本地桥接：
   ```powershell
   python -m layout_polish.cli bridge start   # 或 bridge status / bridge stop（无开机自启后台）
   ```
3. 在编辑器内按 `Alt+Shift+L` 呼出居中浮动弹窗，选择置顶的 **「当前画布（实时直连）」** 即可免导出直接完成 M1–M5 体检、单命令组原子应用（支持 **`Ctrl+Z` 撤销**）、自动重建铺铜与问题点 Click-to-Jump 居中定位。

### 4. LayoutPolish Studio 桌面工作台 & 零黑框 `.exe` 构建

```powershell
# 方式 A：源码/命令直接拉起独立桌面工作台（优先原生 WebView2，缺失时自动降级独立无框浏览器窗口）
python -m layout_polish.cli studio
# 若需使用原生桌面壳：pip install pywebview>=5.0

# 方式 B：一键构建零黑框 Windows 桌面可执行文件（需安装 PyInstaller；可选跳过前端重编译）
python scripts/build_studio_exe.py --skip-frontend-build
# 默认输出绿色目录版：dist/LayoutPolishStudio/LayoutPolishStudio.exe（PE Subsystem=2 GUI 零黑框）
# 可选参数：--onefile（单文件版）、--zip（生成 win64 便携 ZIP）
```

---

## 三、真实样本工程实测结果（3 套脱敏板卡 · 零虚构）

仓库 [`samples/`](./samples) 内置 3 套脱敏真实嘉立创 `.eprj3` 工程，所有数据均可在当前分支实机复现：

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```

| 测试工程 | 基础规模 | 最新代码实测结果（`4ba3214` 基线 + 本分支验证） |
| :--- | :--- | :--- |
| **`samples/stm32f405_board`** | 62 器件 / 979 走线 / 139 过孔 / 5 铺铜 / 71 网络 | **M1**：空间冲突 `13 → 0`（压焊盘 `8→0`、互叠 `2→0`、出板框 `3→0`，无压过孔旧规则）、非标角 `2→0`、朝向统一 `91.9% → 100.0%`、均距器件 `1.40 mil`，40 脚排针 `H1` `40/40` 零碰撞标脚；**M2**：`7` 处多分支锐角保守跳过；**M3**：`16` 项去耦告警；**M4**：检出 `USB_D+/D-`（Skew `0.941 mm`）与 `.esch2` 隐式 `PA12/PA11`（Skew `0.556 mm`）；**M5**：`U3(SY8089AAAC)` IC 下方 GND `100.0%`、电感 `L1` 下方 GND `82.7%`（`+3V3` 穿入）、`50` 处跨缝 |
| **`samples/current_0_20ma_board`** | 78 器件 / 710 走线 / 162 过孔 / 7 铺铜 / 47 网络 | **M1**：空间冲突 `19 → 0`（压焊盘 `10→0`、互叠 `6→0`、出板框 `3→0`）、非标角 `11→0`、朝向统一 `85.9% → 100.0%`、均距器件 `1.43 mil`，5 组接口 `14/14` 脚自动标脚；**M2**：`2` 处多分支锐角跳过；**M3**：识别 `U2.5` LDO 源头与 `15` 项去耦告警；**M4**：检出 `USB_D+/D-`（Skew `0.576 mm`）并排除 `INA199` `IN+/IN-` 模拟误报；**M5**：`U1(MT3608B)` GND `100.0%`、`U2(TLV75733PDBVR)` GND `66.7%`（`VBUS` 穿入、地过孔 `4.42 mm`）、`54` 处跨缝及 `4` 处模拟/功率混排（提示保持统一地） |
| **`samples/usb_hub_board`** | 66 器件 / 1026 走线 / 150 过孔 / 6 铺铜 / 47 网络 | **M1**：空间冲突 `29 → 0`（压焊盘 `14→0`、互叠 `9→0`、出板框 `6→0`）、非标角 `1→0`、朝向统一 `93.9% → 100.0%`、均距器件 `1.62 mil`，2 组排针 `8/8` 自动标脚；**M2**：`5` 处角中安全倒 45° `1` 处（`VIN`）并跳过 `4` 处多分支，准确触发重建铺铜提醒；**M3**：`22` 项去耦告警；**M4**：5 组 USB 差分对中检出 `DP1/DM1` (`4.540 mm`) 与 `DP2/DM2` (`8.757 mm`) 超差及解耦分叉段；**M5**：`U2(LP5907MFX-3.3/NOPB)` GND `44.4%`（`+3V3, VIN` 穿入）与 `70` 处跨缝 |

### 多厂商大模型横向兼容评测（T6）

通过 `python -m layout_polish.cli eval-models`（或 `python scripts/eval_models.py`）在固定 3 套真实工程上运行 8 项结构化 JSON 评测：
- **评测对比表**：[`docs/benchmarks/multi_model_eval.md`](./docs/benchmarks/multi_model_eval.md)（脱敏日志见 [`docs/benchmarks/multi_model_eval_log.json`](./docs/benchmarks/multi_model_eval_log.json)）
- **当前已记录实测**：`Google-Gemini`（`gemini-3.5-flash-lite`）**8/8 PASS**（Schema 100%、防幻觉 100%）；`DeepSeek`（`deepseek-chat`）**7/8 PARTIAL**（Schema 100%、防幻觉 88%）；其余预设均已在矩阵中标出待配配置与离线 mock 回归覆盖。

---

## 四、能力边界与明确不做（Non-Goals）

为了保证工程可信度，**LayoutPolish Agent 明确划定以下能力边界，不虚夸、不越界写坏板子**：

1. **不做全自动重布线或强行自动割裂/修补铜皮**：M3（去耦拓扑序/串联）、M4（差分等长与并行耦合）和 M5（DCDC/LDO 地回流、跨分割与混排）提供**坐标级精确定位、2D 红线视图与改板建议**，不擅自改写已有信号走线拓扑或破坏原有电源平面连通性。
2. **M2 倒角严守“绝不断网、绝不短路”保守边界**：任何位于焊盘/过孔中心的直角、多分支 T 节点、锁定走线、短残桩或异网间距不足的安全危险区一律跳过并记录 `skip_reasons`，**不会为了刷倒角数字而强行斜切制造开路/短路**。
3. **M1 不把小过孔视为丝印障碍物、不做任意角度斜字**：依据实战制板可读性，小过孔不再驱动丝印远离器件，位号优先紧贴器件本体并统一 `0°`/`90°`；面对全锁定或无物理空位的极限拥挤区域，宁可优雅跳过也不重叠压焊盘。
4. **不替代嘉立创官方完整 DRC 与生产前工艺审核**：写回均经过写前快照（`.epcb2.bak`）+ 严格 LF + `lceda-pro format validate` 零新增 ERROR 门禁（直连画布模式走单命令组支持 `Ctrl+Z`），但最终板厂线宽/线距/阻焊桥 DRC 仍应以嘉立创 EDA 专业版规则检查为准。
5. **不安装常驻系统后台或强行接管桌面布局**：本地 HTTP 桥接严格按需启停、仅监听 `127.0.0.1` 并受 `Origin` 白名单 + `X-LayoutPolish-Token` 保护，绝不篡改用户原生编辑器界面。

---

## 五、工程文档与目录导航

- 对外用户态 Agent Skill：[`SKILL.md`](./SKILL.md) · [`skills/layout-polish/SKILL.md`](./skills/layout-polish/SKILL.md)
- 系统架构与技术决策（ADR-001 ~ ADR-013）：[`docs/architecture.md`](./docs/architecture.md)
- 动态开发进度与会话交接日志：[`docs/PROGRESS.md`](./docs/PROGRESS.md)
- 量化目标验收表：[`ACCEPTANCE.md`](./ACCEPTANCE.md)
- AI 开发者协作规范（仓库内部开发用）：[`AGENTS.md`](./AGENTS.md) 与 `.agents/`
- 开源协议：[`LICENSE`](./LICENSE)（MIT）
