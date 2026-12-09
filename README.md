# LayoutPolish Agent —— 嘉立创 EDA PCB 中后期智能体检与丝印美化助手

> **参赛话题**：`#嘉立创EDA AI生态热身赛`  
> **参赛赛道**：AI Agent 赛道（独立 CLI Agent + 14 工具 MCP Server + 多厂商大模型兼容）  
> **大模型评测**：12 家 OpenAI 兼容预设，**已实测 2 家**（`Google-Gemini` 8/8 PASS、`DeepSeek` 7/8 PARTIAL；其余 10 家待配 Key / 本地 Ollama，见 [ACCEPTANCE.md](./ACCEPTANCE.md) T6 🟡）  
> **技术底座**：原生解析/写回嘉立创 `.eprj3` 工程文件（`.esch2` / `.epcb2`）+ 嘉立创 EDA 专业版内置 CLI（`lceda-pro` v4.1.70+）

---

## 一、项目简介与解决的核心痛点

面向高校电子类学生与初中级硬件工程师在 **PCB 布局布线完成 → 打板前** 的中后期收尾痛点，**LayoutPolish Agent** 提供「**1 大自动美化 + 4 大隐性布局布线体检**」的确定性工程引擎 + AI Agent 闭环：

1. **M1 · PCB 丝印全局无碰撞智能排版 + AI 语义标脚（美化主菜）**：
   - 解决原生「属性位置」大面积压焊盘/压过孔/互叠、「自动裁剪丝印」切残文字的痛点；
   - 自动消除压焊盘、压过孔、丝印互叠、出板框与不规范倒字（统一 0°/90°），结合原理图 `.esch2` 与 AI 自动为排针/电源/通信接口生成功能丝印（如 `5V/GND/TX/RX`）并安全写回 `.epcb2`。
2. **M2 · 直角/锐角走线检测 + 安全 45° 自动倒角修复**：
   - 精准定位 $\le 90^\circ$ 走线拐点（酸蚀陷阱与高频反射风险），在碰撞预检安全区域自动倒 45° 斜角并安全写回工程。
3. **M3 · 芯片去耦电容布局与“防串接”拓扑体检**：
   - 检出普通 DRC 无法发现的新手误区：去耦电容距 IC 电源脚过远、走线顺序反了（先过芯片再接电容）、多电容错误串联及电容 GND 过孔偏远。
4. **M4 · AI 隐藏差分引脚识别 + 差分线等长/并行体检**：
   - 规则 + 大模型双引擎识别 USB / CAN / RS485 / 以太网等差分对（即使网络名随意命名，也能结合芯片引脚定义识别），精确计算物理线长差（Skew）。
5. **M5 · 多地系统（AGND/DGND/PGND）识别 + DCDC/LDO 电源模块地回流平面 2D 体检与红线报告**：
   - 解析真实 `POURED` 实铺铜与禁布区，自动识别 `SY8089`/`MT3608`/`TLV75733`/`LP5907` 等电源模块及模拟/功率功能域，检查参考层 GND 覆盖率、输入→芯片→输出回流连续性、就近地过孔、多地漏单点汇接、2D 跨分割走线及统一地下的模拟/开关电源混排风险，并生成零依赖交互式 SVG/HTML 红线与前后对比报告。

此外，工具内置 **`.epro2 → .eprj3` 规范解包器**（严格遵循嘉立创官方 `TYAxisDirection` Y 轴翻转规范），支持在线模式云端导出的 `.epro2` 一键转为标准本地 `.eprj3` 工程目录并自动脱敏。

---

## 二、一键复现实测总表（3 套真实 `.eprj3` 工程）

克隆仓库后无需配置 API Key、无需安装第三方依赖，执行一条命令即可依次对 3 套真实脱敏工程运行 `validate`、`audit --vendor rules`（离线）、`silkscreen --dry-run` 与交互式 HTML/SVG `report`（产物写入 `out/demo/`，终端最后一行输出单行 JSON 总 verdict）：

```bash
python scripts/run_demo.py
```

以下数据为本机（Windows + `lceda-pro` V4.1.123）执行 `python scripts/run_demo.py` 的直接实测输出（总耗时 `19.77s`，终端 verdict `{"all_cases_verified": true, "contrast_verified": true, "tapeout_verified": true, "boards_verified": 3, "reports_generated": 3}`；无 `lceda-pro` 的 Linux 环境将自动跳过 `validate` 离线完成全部体检、预演、标脚、签核与报告）：

| 样本板 | validate | M1 冲突 (`before→after`) | M1 标脚 (`rules`) | M2 拐点 (总/可倒角) | M3 去耦检出 | M4 差分 (对/超差) | M5 地平面 (告警/跨缝) | `tapeout-check` | 各步耗时 s (`val/aud/silk/rep`) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `stm32f405_board` | `PASS` | `13→0` | `40/40` | `7/0` | `16` | `2对/0超差` | `17条/50跨缝` | `UNMEASURED(no-CPL)` | `1.06 / 1.62 / 1.04 / 1.91` |
| `current_0_20ma_board` | `KNOWN_PREEXISTING(1)`\* | `19→0` | `14/14` | `2/0` | `15` | `1对/0超差` | `25条/54跨缝` | `UNMEASURED(no-CPL)` | `1.19 / 1.17 / 1.53 / 1.10` |
| `usb_hub_board` | `PASS` | `29→0` | `8/8` | `5/1` | `22` | `5对/2超差` | `17条/70跨缝` | `UNMEASURED(no-CPL)` | `1.18 / 1.13 / 1.23 / 1.17` |

> \* `samples/current_0_20ma_board/pcb/PCB1.epcb2` 保留原始云端导出自带的 1 条存量悬空泪滴引用（`REF_DANGLING`），脚本核查其无新增 ERROR 且不修改 `samples/` 原始基线；`out/demo/` 下同步产出 `demo_summary.json` 及 3 份独立可双击打开的 HTML/SVG 诊断报告。

> Linux 离线复测（阶段五后，云端 VM、无 `lceda-pro`、`validate` 全为 `SKIPPED_NO_LCEDA`）：总耗时 `16.64s`，终端 verdict 同样为 `{"all_cases_verified": true, "contrast_verified": true, "tapeout_verified": true, "boards_verified": 3, "reports_generated": 3}`，M1 `13→0 / 19→0 / 29→0` 与标脚 `40/40、14/14、8/8` 与上表一致；与 Windows `19.77s` 的差值来自环境（是否跑 `lceda-pro validate`）与机器性能，并非口径变化。

### Faulty vs Fixed 对照板验证（`examples/faulty-vs-fixed/`）

基于 `samples/stm32f405_board` 派生的对照板由同一条 `python scripts/run_demo.py` 自动断言验证（`contrast_verified: true`）：

| 对照板 | validate | `passed` | M1 冲突/压焊盘 | M3 去耦/反序 | M4 隐式差分超差 | M5 告警/高速跨缝 | `tapeout-check` | 结论 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `examples/faulty-vs-fixed/faulty` | `PASS` | `false` | `1 / 1` | `1 / 1 (REVERSED_ORDER)` | `1`（`PA12/PA11` `3.935mm`） | `2 / 2`（`PA11/PA12` 跨 `3.05mm` 缝） | `N/A` | 4 类埋入故障全部检出 |
| `examples/faulty-vs-fixed/fixed` | `PASS` | `true` | `0 / 0` | `0 / 0` | `0`（`PA12/PA11` `0.556mm`） | `0 / 0` | `UNMEASURED(no-CPL)` | 整改后全量通过 |

---

## 三、环境要求与快速安装

- **Python**：3.10+（核心解析、体检、写回优化与 CLI 桥接**零第三方强制依赖**，仅依赖 Python 标准库即可运行）
- **嘉立创 EDA 专业版桌面客户端**：V4.1.70 及以上（本地实测版本：`V4.1.123`）
- **平台边界**：**LayoutPolish Studio / `.eext` 扩展需 Windows + 嘉立创 EDA V4.1.70+**；**CLI 核心（`audit` / `silkscreen --dry-run` / `report` / `pin-labels --vendor rules` / `tapeout-check`）可在 Linux 完全离线运行**，但 `validate` 与写回落盘校验需本机 `lceda-pro`（缺失时安全回滚并返回结构化 JSON + 安装提示）。

```bash
# 1. 克隆仓库
git clone https://github.com/lemonsana/layout-polish-agent.git
cd layout-polish-agent

# 2. （可选）以可编辑模式安装 CLI 命令
pip install -e .

# 或者无需安装，直接通过 PYTHONPATH 运行（Windows PowerShell）
$env:PYTHONPATH = "src"
python -m layout_polish.cli --help
```

### 大模型配置（统一 OpenAI 兼容规范）

复制仓库根目录的 [.env.example](./.env.example) 为本地 `.env`（已被 `.gitignore` 忽略，永不上传 Git），只需配置 3 个通用环境变量即可接入任意 OpenAI 兼容服务（包括各厂商官方接口、第三方中转站以及本地 Ollama / vLLM）：

```dotenv
LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
LLM_API_KEY=your_api_key_here
LLM_MODEL=gemini-3.5-flash-lite
```

> **本地模型说明**：当 `LLM_BASE_URL` 指向本机地址（如 `127.0.0.1` / `localhost`）时，`LLM_API_KEY` 可留空；若未配置 `LLM_API_KEY`，确定性体检、丝印排版、倒角与规则建议引擎仍可完全离线运行。

#### 常见厂商 `LLM_BASE_URL` 与示例 `LLM_MODEL` 参考

| 服务 / 厂商 | `LLM_BASE_URL` | 示例 `LLM_MODEL` | 备注 |
| :--- | :--- | :--- | :--- |
| **Google Gemini（默认）** | `https://generativelanguage.googleapis.com/v1beta/openai/` | `gemini-3.5-flash-lite` | Google 官方 OpenAI 兼容端点 |
| **DeepSeek** | `https://api.deepseek.com/v1` | `deepseek-chat` | 也可填 `deepseek-reasoner` |
| **OpenAI** | `https://api.openai.com/v1` | `gpt-4o-mini` | 支持任意 Chat Completions 模型 |
| **通义千问（百炼）** | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` | 阿里云 DashScope 兼容模式 |
| **智谱（GLM）** | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-plus` | 智谱开放平台 |
| **Kimi（Moonshot）** | `https://api.moonshot.cn/v1` | `moonshot-v1-32k` | 月之暗面 |
| **硅基流动（SiliconFlow）** | `https://api.siliconflow.cn/v1` | `Qwen/Qwen2.5-72B-Instruct` | 兼容大量开源模型 |
| **OpenRouter** | `https://openrouter.ai/api/v1` | `openai/gpt-4o-mini` | 多模型统一聚合网关 |
| **Ollama（本地）** | `http://127.0.0.1:11434/v1` | `qwen2.5:14b` | `LLM_API_KEY` 可留空 |
| **vLLM（本地）** | `http://127.0.0.1:8000/v1` | `Qwen/Qwen2.5-14B-Instruct` | `LLM_API_KEY` 可留空 |

---

## 四、快速上手与命令说明

```powershell
# 1. 检测本机嘉立创 EDA 专业版 CLI 连接状态（需先打开客户端）
python -m layout_polish.cli doctor

# 2. 将嘉立创导出的 .epro2 工程解包为标准 .eprj3 目录（默认自动脱敏）
python -m layout_polish.cli unpack path/to/board.epro2 -o samples/my_board --name my_board

# 3. 调用嘉立创官方 lceda-pro format validate 校验 .eprj3 工程完整性
python -m layout_polish.cli validate samples/stm32f405_board

# 3.1 轻量投板三方签核（.esch2/.epcb2/BOM/CPL 一致性，三态退出码 PASS=0 / FAIL=1 / UNMEASURED=2）
python -m layout_polish.cli tapeout-check samples/stm32f405_board
# 指定外部 BOM / CPL 核对坐标、板框与旋转角：
# python -m layout_polish.cli tapeout-check path/to/proj --bom bom.csv --cpl cpl.csv

# 4. 对 .eprj3 工程运行 4+1 中后期体检与丝印冲突扫描（自动结合 .esch2 原理图语义；可选 --vendor llm 启用大模型语义增强）
python -m layout_polish.cli audit samples/stm32f405_board

# 5. 执行 M1 丝印全局无碰撞重排 / M1 排针功能丝印自动标脚（默认 rules 离线；可选 --vendor llm）/ M2 安全 45° 自动倒角（加 --dry-run 仅预演不改盘）
python -m layout_polish.cli silkscreen samples/stm32f405_board --dry-run
python -m layout_polish.cli pin-labels samples/current_0_20ma_board --dry-run
python -m layout_polish.cli chamfer samples/usb_hub_board --dry-run

# 6. 生成独立可打开的可视化 SVG/HTML 红线诊断报告（支持 --compare-after 生成整改前后对比视图）
python -m layout_polish.cli report samples/current_0_20ma_board --out report.html
python -m layout_polish.cli report path/to/before.eprj3 --compare-after path/to/after.eprj3 --out compare_report.html

# 7. 验证当前 .env 中 OpenAI 兼容大模型的 API 连通性
python -m layout_polish.cli test-model

# 8. 基于真实体检数据生成逐脚中文改板方案（默认 rules 纯离线规则；传 --vendor llm 走大模型，超时 35s 失败自动回退 rules）
python -m layout_polish.cli advise samples/stm32f405_board --focus M3
# python -m layout_polish.cli advise samples/stm32f405_board --focus M3 --vendor llm

# 9. 运行大模型评测矩阵（默认评测当前 .env 配置，固定 3 套真实 .eprj3 工程、自动零密钥脱敏日志与 Markdown 对比表）
python scripts/eval_models.py
# 或通过 CLI 子命令运行：
python -m layout_polish.cli eval-models

# 10. 打包 v0.9 嘉立创 EDA 扩展（.eext，画布直连 Live Canvas + 内联工作台 + 同款黄色 R1/C1 矢量丝印图标）
python scripts/build_eext.py --no-refresh-logo
# 或：python -m layout_polish.cli build-eext --sync-iframe

# 11. 按需启停轻量本地桥接（无开机自启后台；在嘉立创 EDA 弹窗工作台内一键点击全部功能）
python -m layout_polish.cli bridge start
python -m layout_polish.cli bridge status
python -m layout_polish.cli bridge stop
# 或在前台直接启动（按 Ctrl+C 停止，加 --open 可同步在浏览器打开）：
python -m layout_polish.cli serve --open
```

### 轻量投板签核（`tapeout-check`）与能力边界

- **CLI & MCP 同名能力**：CLI `layout-polish tapeout-check <project> [--bom ...] [--cpl ...]` 与只读 MCP 工具 `tapeout_check`（共 14 个 MCP 工具）共同复用 `checkers/tapeout.py`，返回结构化 JSON（含 `summary.passed/failed/unmeasured` 与首条失败原因 `first_failure`）。
- **三方对照范围（不解析 Gerber 光绘）**：① `.esch2` 与 `.epcb2` 器件位号集合一致性；② BOM（外部 BOM 或从 `.epcb2` 导出器件表）数量与位号一致性；③ CPL 贴片坐标（存在 CPL 文件时核查位号、坐标在板框内、匹配对应器件焊盘包络及旋转角/顶底层）。**不解析 Gerber / Excellon RS-274X 光绘文件**。
- **三态退出码语义**：`PASS=0`（三项全通过）、`FAIL=1`（存在确定性位号/数量/坐标/旋转不一致）、`UNMEASURED=2`（无失败项但缺少 CPL 贴片文件或缺少 `.esch2`，缺 CPL 判 `UNMEASURED` 而非 `FAIL`）。

### 嘉立创 EDA 画布直连实时修改模式 & 居中浮动工作台（`.eext` v0.9.0）

- **画布直连实时修改模式（Live Canvas Mode，v0.9.0 新增）**：在嘉立创 EDA 弹窗工程选择器置顶提供 **`当前画布（实时直连）`**（同时完整保留本地 `.eprj3` 磁盘写回模式），支持**「全在线」云端工程与本地工程通用、无需关闭重开工程**：
  - 优先经 `eda.sys_FileManager.getProjectFile` 抓取当前工程（含 `.esch2` 原理图 + `.epcb2` PCB），无下载权限时自动降级为 `getDocumentSource` + `getDocumentFootprintSources`（及组件焊盘回退）保障 M1/M2/M3/M5 零门槛直连；
  - M1 丝印重排、M1 排针标脚、M2 安全 45° 倒角在单次原子命令组（`beginCommandGroup` / `commitCommandGroup` / `rollbackCommandGroup`）中实时修改当前画布，支持 **`Ctrl+Z` 一键撤销**；异常时回滚并重读验证恢复，回滚失败或提交后验证失败时标记 `STATE_UNKNOWN` 并冻结后续应用（需人工核对画布，绝不谎称“已自动回滚”），M2 倒角影响铺铜时支持自动调用 `rebuildAllCopperRegions()` 重建铺铜（仅实际重建成功才报告 `poursRebuilt: true`）；
  - 应用成功后自动重新抓取画布快照，支持一键生成 **前后对比红线报告**（快照抓取失败时标记 `APPLIED_UNVERIFIED` 并明确提示“已提交但未验证”，不冒充已验证）；M1–M5 体检卡片与明细列表中的带坐标条目支持点击 **「⌖ 定位」** 调用 `navigateToCoordinates` 直接将画布视图居中跳转到问题点。
  - 暂不支持实时创建过孔：含 `create_vias` 的 Live 应用会在解析阶段被明确拒绝（请改用磁盘写回），绝不静默丢弃；`pcb_PrimitiveVia.create` 是否存在、签名如何尚未经 `lceda-pro doc api` 核实，待 Windows 端核实后再补实现。每份 `canvas_ops` 带 `batch_id`（UUID）与 `pcb_uuid`，重试同一批次直接返回首次结果而不重放，跨板应用会被拒绝。
- **居中浮动工作台与按需轻量桥接**：采用 `eda.sys_IFrame.openIFrame` 打开可调大小独立浮动弹窗（`Alt+Shift+L` 呼出，绝不关闭原生右侧面板），本地桥接采用按需轻量启停（无开机自启后台）并强制 `X-LayoutPolish-Token` 鉴权与 `Origin` 白名单；执行 `python scripts/build_eext.py --no-refresh-logo` 打包为 `dist/layout-polish-agent_v0.9.0.eext`，在嘉立创 EDA 专业版「设置 → 扩展 → 扩展管理器 → 导入扩展文件 (.eext)」导入（勾选「允许外部交互」与「显示在顶部菜单」）即可使用。

### 多厂商大模型横向兼容评测（T6 · 12 家预设，已实测 2 家）

仓库内置 `scripts/eval_models.py`（及 CLI 子命令 `layout-polish eval-models` / MCP 只读工具 `eval_models`），在同一 Git Commit 与固定 3 套 `.eprj3` 真实工程上执行 **8 项结构化 JSON 评测任务**（覆盖 M1 排针语义标脚、M4 隐式差分对与运放去误报、M5 模拟/功率功能域标注、M3/M5 整改摘要），通过确定性校验器核查 Schema 合法性、关键字段命中率、防幻觉校验与耗时，内置 **12 家**兼容 OpenAI 接口厂商预设（`Google-Gemini`、`DeepSeek`、`Alibaba-Qwen`、`Zhipu-GLM`、`Moonshot-Kimi`、`ByteDance-Doubao`、`MiniMax`、`SiliconFlow`、`OpenRouter`、`OpenAI`、`Groq`、`Ollama-Local`）：

- 最新实测对比表：[docs/benchmarks/multi_model_eval.md](./docs/benchmarks/multi_model_eval.md)
- 零密钥脱敏原始日志：[docs/benchmarks/multi_model_eval_log.json](./docs/benchmarks/multi_model_eval_log.json)
- **已实测 2 家**（其余 10 家待配 Key / 本地 Ollama）：`Google-Gemini`（`gemini-3.5-flash-lite`）**8/8 PASS**（Schema 100%、关键命中率 96.9%、防幻觉 100%、平均 5840 ms）；`DeepSeek`（`deepseek-chat`）**7/8 PARTIAL**（Schema 100%、关键命中率 98.2%、防幻觉 88%、平均 1369 ms，因 1 项误将 `VBUS1/VBUS2` 归入模拟网触发防幻觉拦截）；其余 10 家预设均已在对比表中标明待配环境变量，离线 12 家 mock 回归已通过。

---

## 五、可运行的标准测试案例与预期结果（≥ 3 个真实工程）

仓库 `samples/` 目录内置 **3 个真实脱敏的嘉立创 `.eprj3` 硬件工程**，可按离线层 / 实机层运行一键复现脚本与自动化测试：

```powershell
# 1. 一键复现 3 板 validate / 离线 audit / silkscreen dry-run / pin-labels rules dry-run / report / tapeout-check（输出到 out/demo/）
python scripts/run_demo.py

# 2A. 快速离线层（无 lceda-pro 即可跑，跳过慢速 HTTP/Studio 服务测试；实测 Windows 101 passed, 23 skipped, ~100.5s；Linux 云端 VM（阶段五后）125 tests 中 102 passed, 23 skipped, 117.1s）
$env:LAYOUT_POLISH_OFFLINE_ONLY = "1"; $env:LAYOUT_POLISH_FAST = "1"; $env:PYTHONPATH = "src"
python -m unittest discover -s tests -v

# 2B. 全量离线层（无 lceda-pro 含全部 HTTP/Studio 测试，实机 test 自动 skip；实测 Windows 122 passed, 2 skipped, ~173.5s；Linux 云端 VM（阶段五后）124 tests 中 122 passed, 2 skipped, 179.4s）
$env:LAYOUT_POLISH_OFFLINE_ONLY = "1"; Remove-Item Env:LAYOUT_POLISH_FAST -ErrorAction SilentlyContinue; $env:PYTHONPATH = "src"
python -m unittest discover -s tests -v

# 2C. 全量实机层（本机已安装并开启 lceda-pro 时运行；实测 124/124 passed, ~215.5s）
Remove-Item Env:LAYOUT_POLISH_OFFLINE_ONLY -ErrorAction SilentlyContinue; Remove-Item Env:LAYOUT_POLISH_FAST -ErrorAction SilentlyContinue; $env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```

| 测试案例 | 工程目录 | 工程特点 | 实测能力验证（均可在 `run_demo.py` 输出中找到对应项） |
| :--- | :--- | :--- | :--- |
| **案例 1** | `samples/stm32f405_board` | STM32F405 主控开发板（62 器件 / 979 导线 / 139 过孔） | `format validate` 0 错误；`.esch2` 网表 100% 匹配；M1 丝印冲突 `13 → 0`（非标准角 `2 → 0`）且 `40/40` 排针无碰撞标脚；M2 检出 `7` 处拐点；M3 检出 `16` 处去耦问题；M4 检出 `2` 对差分（`0` 超差）；M5 检出 `17` 条地平面告警与 `50` 处跨缝；`tapeout-check` 判 `UNMEASURED(no-CPL)` |
| **案例 2** | `samples/current_0_20ma_board` | 0-20mA 模拟/数字混合板（78 器件 / 710 导线 / 162 过孔） | `format validate` 仅保留原云端自带 1 条存量 `REF_DANGLING`（0 新增错误）；M1 丝印冲突 `19 → 0`、非标准朝向 `11 → 0` 且 `14/14` 接口引脚标脚；M2 检出 `2` 处拐点；M3 检出 `15` 处去耦问题；M4 检出 `1` 对差分（`0` 超差）并排除运放误报；M5 检出 `25` 条告警与 `54` 处跨缝；`tapeout-check` 判 `UNMEASURED(no-CPL)` |
| **案例 3** | `samples/usb_hub_board` | 多口 USB 集线器检测板（66 器件 / 1014 导线 / 150 过孔） | `format validate` 0 错误；M1 丝印冲突 `29 → 0`（非标准角 `1 → 0`）且 `8/8` 排针无碰撞标脚；M2 检出 `5` 处拐点（`1` 处可安全自动倒 45° 角）；M3 检出 `22` 处去耦问题；M4 检出 `5` 组 USB 差分对（其中 `2` 组超差）；M5 检出 `17` 条告警与 `70` 处跨缝；`tapeout-check` 判 `UNMEASURED(no-CPL)` |
| **对照板（Faulty vs Fixed）** | `examples/faulty-vs-fixed/{faulty,fixed}` | 基于 `stm32f405_board` 派生的 4 故障对照板 vs 整改通过板 | `faulty`：`passed=false`，精准检出 M1 压焊盘（`1`）、M3 去耦反序 `REVERSED_ORDER`（`1`）、M4 隐式 `PA12/PA11` 超差（`3.935mm`）、M5 高速跨 `3.05mm` 参考缝（`2` 处）；`fixed`：`passed=true`，四项归零（`0/0/0/0`），`format validate` 均为 `0` 错误 |
| **案例 4（异常边界）** | 不存在的工程路径 / 极限小板 / 锁定图元 | 异常路径、无解空间、缺 `lceda-pro` 与断网/无 Key 边界 | 缺 `lceda-pro` 时 `doctor`/`validate`/Studio 写回自动回滚并返回结构化 JSON + 安装提示；无 API Key 时确定性引擎与 `rules` 模式独立可用 |

---

## 六、目标验收表

完整量化目标验收表见 [ACCEPTANCE.md](./ACCEPTANCE.md)。

---

## 七、项目知识库与工程文档

- 架构设计与技术决策（ADR）：[docs/architecture.md](./docs/architecture.md)
- 当前开发进度与交接追踪：[docs/PROGRESS.md](./docs/PROGRESS.md)
- M2/M3/M5 误报抽查报告：[docs/benchmarks/false_positive_audit.md](./docs/benchmarks/false_positive_audit.md)
- AI 协作规则与按需工作流技能：[AGENTS.md](./AGENTS.md) 与 `.agents/`

---

## 八、开源协议

本项目基于 [MIT License](./LICENSE) 开源。
