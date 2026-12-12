---
name: layout-polish
description: >-
  Audit and selectively repair JLCEDA Pro (.eprj3 / .epcb2 / .epro2) PCB layouts via the
  LayoutPolish zero-dependency MCP Server (20 tools) or CLI. Covers M1 collision-free
  silkscreen relayout & schematic pin-label generation, M2 45-degree chamfering, M3
  decoupling BFS topology, M4 implicit diff-pair skew, M5 power/ground return-plane
  redline diagnostics, schematic/BOM/tapeout gates, and selective repair that only
  fixes user-selected findings. Defaults to dry_run=true; real writes require the
  execution token issued by the preview.
---

# LayoutPolish Agent — PCB 中后期体检与丝印美化技能（用户态 Skill）

> **定位说明**：本文件为面向 **Claude Code / OpenAI Codex / Antigravity / DeepSeek Harness / OpenCode / Cursor** 等 AI 编程宿主的**对外用户态 Skill**，用于挂载并驱动 LayoutPolish MCP Server 完成嘉立创 EDA 工程诊断与安全优化；区别于仓库内部开发专用的 `.agents/skills/`（`add-pcb-module`、`lceda-cli-verify` 等）。能力声称的证据等级以仓库 `docs/CLAIMS.md` 为准，本文件不超出该表口径。

---

## 1. 触发时机（When to Trigger）

当用户提出以下任一需求时启用本 Skill：
- 对嘉立创 EDA 专业版工程（`.eprj3` 目录、`.epcb2` 单板或云端导出 `.epro2` 归档）做**打板前中后期体检**；
- 整理 **M1 丝印**（消除压焊盘、丝印互叠、出板框，统一 0°/90° 朝向并贴近所属器件；小过孔不作为丝印避让规则）或结合原理图 `.esch2` 为排针/接线端子自动生成功能丝印（`GND`/`3V3`/`SCL`/`SDA`/`SWDIO` 等）；
- 执行 **M2 直角/锐角走线检测与安全 45° 倒角**（保护焊盘/过孔锚点、多分支 T 节点与异网间距）；
- 排查 **M3 去耦电容布局与串联/先过芯片后电容拓扑**、电容 GND 过孔距离，或就近补打地过孔；
- 识别 **M4 隐式差分对**（如 `PA12/PA11`）与线长差（Skew）/ 解耦分叉，过滤运放模拟对误报；
- 诊断 **M5 DCDC/LDO 电源模块下方参考地覆盖率**、跨分割走线红线、`POURED` 热风焊盘连接与模拟/开关电源混排；
- **只修选中的几条问题**（选择性修复）：先列发现、用户勾选、只修选中项，未选中对象绝不改动；
- 投板前**原理图级检查 / BOM 门禁 / 三方对照**（`.esch2` / `.epcb2` / BOM / CPL）；
- 导出零外部 CDN 的交互式 **SVG/HTML 红线与前后对比报告**。

---

## 2. 订阅套餐「零 API Key 挂载」模式

如果你正在使用 **Claude Code / Codex / Antigravity / DeepSeek Harness / OpenCode / Cursor** 等 AI 宿主订阅套餐，**无需配置任何额外的 `LLM_API_KEY` 或 `.env`**：

1. **导出并粘贴 MCP 配置**（自动注入 `"PYTHONUTF8": "1"` 避免 Windows 中文乱码，默认自动附带仓库 `PYTHONPATH`；Codex 额外附带可粘贴的 TOML 片段）：
   ```bash
   python -m layout_polish.cli mcp-config --client claude --skill-path
   python -m layout_polish.cli mcp-config --client codex --skill-path
   python -m layout_polish.cli mcp-config --client cursor --skill-path
   python -m layout_polish.cli mcp-config --client generic --skill-path
   ```
2. **直接把推理交给宿主大模型**：调用 `audit_pcb(..., vendor="rules")`、`generate_pin_labels(..., vendor="rules")`、`advise_pcb(..., vendor="rules")` 时，LayoutPolish 确定性物理引擎与 `.esch2` 规则底座提供真实几何/网表数值，**由当前宿主自身的订阅模型直接完成语义解读与中文改板方案输出**，零二次 API 计费。`vendor` 默认即 `rules`（离线）。

---

## 3. MCP 20 工具清单与安全门禁（对齐 `mcp_server.py` 的 `TOOL_DEFINITIONS`）

### 只读工具（`readOnlyHint=true`）

| 工具名 | 核心用途 | 关键参数 |
| :--- | :--- | :--- |
| `discover_projects` | 发现打开中的 JLCEDA 会话、`extra_paths` 与 `samples/` 工程 | `include_sessions`、`samples_dirs`、`extra_paths` |
| `audit_pcb` | M1–M5 全量 4+1 只读体检（自动解析 `.esch2` 原理图） | `vendor="rules"`（默认）；`max_decouple_mm`、`max_gnd_via_mm`、`max_skew_mm`、`board_margin_mil`、`allow_cloud_egress` |
| `advise_pcb` | 基于真实 M2–M5 审计生成逐脚整改动作清单 | `focus` (`M2` \| `M3` \| `M4` \| `M5`)、`vendor="rules"` |
| `validate_project` | 调用本机 `lceda-pro format validate` 校验全部 `.epcb2` | 依赖本机安装 JLCEDA Pro CLI |
| `list_findings` | 列出全部 M1–M5 发现，每条带稳定 `finding_id`（选择性修复的选择来源） | 同 `audit_pcb` 阈值参数 + `pcb_index`/`pcb_title` |
| `schematic_check` | 原理图级检查：悬空引脚/网络、引脚号集合、别名感知网名一致、电源脚网络、值格式 | `pcb_index`/`pcb_title`；结果含 `UNMEASURED` |
| `bom_gate` | BOM 硬门禁：位号/数量/值/型号/DNP；缺外部 BOM 判 `UNMEASURED`，绝不自证 PASS | `bom_path`、`cpl_path`、`require_bom`、`strict` |
| `tapeout_check` | 轻量三方投板对照（原理图/PCB/BOM/CPL），三态 PASS/FAIL/UNMEASURED，不解析 Gerber | `bom_path`、`cpl_path`、位置/角度容差 |
| `test_model` | 探测 OpenAI 兼容 LLM endpoint 连通性（不暴露 Key） | `vendor`、`allow_cloud_egress` |
| `eval_models` | 多厂商 LLM 评测矩阵（脱敏报告） | `vendors`、`tasks`、`allow_cloud_egress` |
| `analyze_smt_cost` | SMT 扩展库阻容基础库平替建议：英制 0402/0603/0805 焊盘几何严校验 + 静态目录快照（2026-12-07，非实时数据） | `pcb_index`/`pcb_title`；节省为估算，换料前人工核实库别/封装/引脚 |

### 写回 / 编排工具（默认 `dry_run=true`，真实写回需执行令牌，见 §5）

| 工具名 | 核心用途 | 安全门禁 / 关键参数 |
| :--- | :--- | :--- |
| `optimize_silkscreen` | M1 全局无碰撞丝印重排 | **默认 `dry_run=true`**；`preferred_angle_deg` (`0` \| `90`)、`repack_all`、`validate=true`、`execution_token` |
| `generate_pin_labels` | M1 读取 `.esch2` 为排针/接口写入 `STRING` 功能丝印 | **默认 `dry_run=true`**；`designators`、`vendor="rules"`、`skip_existing=true`、`execution_token` |
| `chamfer_tracks` | M2 安全 45° 自动倒角（跳过锚点/多分支/锁定/冲突区） | **默认 `dry_run=true`**；返回 `rebuild_pour_required` 与 `affected_pours`；`execution_token` |
| `add_ground_vias` | M3/M5 为去耦电容与电源模块就近补打 GND 过孔 | **默认 `dry_run=true`**；`max_offset_mm`、孔径/间距参数；`execution_token` |
| `run_selective_fix` | **只修给定的 `finding_ids`**（或 `select_all_fixable` 全选可修复项），未选中绝不改动 | **默认 `dry_run=true`**；`skip_ids`、`request_id`（幂等）、`cancel_after`、`execution_token` |
| `run_workflow_pipeline` | 串联 `audit -> silkscreen -> pin-labels -> chamfer -> report` | **默认 `dry_run=true`**；`steps`、`instruction`、`stop_on_error` |
| `generate_report` | 生成独立零 CDN HTML5+SVG 红线诊断/前后对比报告（写报告文件，不改工程） | `out`、`compare_after`、`pcb_index`、`pcb_title`、`all_boards` |
| `unpack_project` | 把 `.epro2` 云端归档解包为 `.eprj3` 目录（默认脱敏） | `epro2`、`output`、`sanitize`、`sanitize_tier` |
| `generate_assembly_drawing` | 离线交互式焊接装配位号图 SVG/HTML（底面镜像、1 脚标记、分组清单；只写 `out` 一个文件，不改工程） | `out`（必填）、`side`、`format`；可视化辅助，非生产签核 |

> **`.epro2` 归档前置处理**：除 `unpack_project` 外，MCP 工具面向 `.eprj3` 目录 / `.eprj3` 清单 / `.epcb2` 单板。用户只有 `.epro2` 时先 `unpack_project`（或 CLI `python -m layout_polish.cli unpack path/to/board.epro2 -o path/to/board_eprj3`），解包默认脱敏。

---

## 4. Finding 分级（A/B/C/D）与选择性修复

每条发现带稳定 `finding_id` 与工程语义分级（不是显示严重度）：

- **A · 确定性违规**：由解析几何/拓扑确定（如丝印压焊盘、未布线、回流走廊断裂）。可为 ERROR。
- **B · 工程风险**：几何/拓扑证据确定，但电气影响取决于网络等级、工艺与系统设计（如直角拐点、去耦过远、跨分割）。永远不冒充 ERROR。
- **C · 设计建议**：项目规范类（如丝印朝向、字号），不是电气违规。
- **D · 信息不足**：证据不足无法判断（如语义候选未准入、隔离意图未知、缺外部 BOM）。**D 类可见但永不可自动修复**，且必须人工复核；禁止据此跨隔离桥接或下结论。

置信度是带依据的证据等级（high/medium/low/unknown），不是 LLM 自报概率；每条发现附 `limitations`，汇报时必须带上，不得把 B/C/D 说成「违规」或「电气安全」结论。

**选择性修复流程**：`list_findings` → 把发现按 A/B/C/D 分组呈现给用户勾选 → `run_selective_fix(finding_ids=[...], dry_run=true)` 预演 → 用户确认后带执行令牌真实执行。只修选中项；未选中对象零改动；用户误选不可修复项会被记为 `BLOCKED`（附原因），不静默丢弃；执行前重读真实工程状态预检（基线变了就拒绝），执行后逐项验证（`APPLIED_VERIFIED` / `APPLIED_UNVERIFIED` / `FAILED` / `BLOCKED` / `SKIPPED`）。`select_all_fixable` 只是用户主动选择的全选批量操作，不是默认行为；**严禁替用户默认全选**。

---

## 5. 执行令牌（preview → execution 绑定）

- 写回工具（`optimize_silkscreen` / `generate_pin_labels` / `chamfer_tracks` / `add_ground_vias` / `run_selective_fix`）的 `dry_run=true` 预演会签发 `execution_token`，绑定工程指纹、参数与预演操作集。
- 真实写回（`dry_run=false`）**必须回传该令牌**；预演后工程或参数变了，令牌失效，必须重新预演。严禁绕过预演直接 `dry_run=false`，也严禁把旧令牌套用到新参数。
- 写回门禁默认 `validate=true`：写前生成 `.layout_polish_backups/*.epcb2.bak` 快照、严格 LF 换行、写后 `lceda-pro format validate` 零新增 ERROR，失败自动回滚。仅当用户处于无桌面 EDA 的纯离线/Linux 环境并明确要求时，才可传 `validate=false` / `allow_unvalidated_write=true`，且必须提示结果降级为未验证、事后在嘉立创 EDA 中打开复核。

---

## 6. 数据出境确认（egress）

- 默认离线 `rules` 模式零网络；配置了 API Key 不等于同意出境。
- 工具参数 `allow_cloud_egress` 默认 `false`：未确认时不向非本地模型 endpoint 发送工程派生数据，自动回退离线 rules 并返回出境清单（目的、目标 origin、厂商/模型、数据类别与计数、脱敏状态）。只有用户明确同意后才可传 `allow_cloud_egress=true`；永不自动切换到云端。
- 现场约束单管线（CLI `constraint-sheets` 的 onsite 流程）默认零外联：`plan` 只列出境清单，拉取数据手册需显式 `--fetch --allow-outbound` 并展示域名清单；没有公开数据手册的芯片如实报 `not_found`，不编造约束。
- 第三方示例板全部**可选下载、默认不下载**（opt-in）：仅作者自绘三块样本随软件打包；下载是用户显式动作，校验 SHA-256 后解压到本机缓存，永不执行下载内容。不要替用户自动下载示例板。

---

## 7. 推荐标准工作流（Recommended Workflow）

请按以下顺序推进，**严禁跳过预演直接落盘修改用户工程**：

1. **Step 1 · 定位工程与只读体检**
   - 若用户未指定明确路径，先调用 `discover_projects` 查找候选工程；只有 `.epro2` 时先 `unpack_project`。
   - 调用 `audit_pcb(project=..., vendor="rules")` 或 `list_findings` 获取真实诊断快照。
   - 用清晰表格汇总现状并按 A/B/C/D 分组：M1 丝印冲突、M2 直角/锐角（区分可倒角与多分支跳过）、M3 去耦问题、M4 差分对 Skew、M5 电源模块 GND 覆盖率与跨分割/混排风险；D 类单独列出并说明信息缺口。

2. **Step 2 · 用户选定修复范围**
   - 用户只想修几条 → 走选择性修复（§4），把勾选结果复述确认。
   - 用户要整类优化（如全板丝印重排）→ 用对应写回工具，但仍先预演。
   - Studio 聊天里的范围限定（如「只改 R1、C1 的丝印，不动走线」）仅针对当前板本次指令：位号须逐个列出，范围写法（`R1-R5`）、模糊区域与冲突要求不执行；不跨轮继承、不当作工程永久设置。

3. **Step 3 · 强制先走 `dry_run=true` 预演**
   - 汇报**真实预演结果**：冲突/角点前后变化、`applied_count`、`skipped` 结构化原因（如 `MULTI_BRANCH_JUNCTION`、`LOCKED_SILKSCREEN`）、M2 是否触发 `rebuild_pour_required`，并保存预演签发的 `execution_token`。

4. **Step 4 · 用户明确确认后带令牌执行写回（`dry_run=false` + `execution_token`）**
   - 只有在用户确认同意修改磁盘工程后才执行；参数与预演保持一致，否则重新预演换新令牌。

5. **Step 5 · 生成可视化前后对比报告**
   - 调用 `generate_report`，将写回生成的 `writeback.snapshot_path` 作为 `project`（Before）、当前工程目录作为 `compare_after`（After），产出交互式 HTML5+SVG 对比报告。

6. **Step 6 · 收尾提示（防覆盖与重建铺铜）**
   - 若返回 `active_eda_sessions` 非空，必须提醒用户在嘉立创 EDA 中**不要直接按 `Ctrl+S` 覆盖**，应重新打开工程以重载最新 `.epcb2`。
   - 若 `chamfer_tracks` 返回 `rebuild_pour_required=true`，务必提醒用户在嘉立创 EDA 中按 **`Shift+B` 重建全部铺铜**。

---

## 8. 绝对红线（Hard Guardrails）

- **零幻觉原则**：严禁编造未在 MCP 工具 JSON 返回中出现的位号、网络名、坐标、Skew 数值或覆盖率百分比；百分比只在样本口径内成立，不声称 Precision/Recall/泛化准确率（证据等级见 `docs/CLAIMS.md`）。
- **严禁手改 `.epcb2` / `.esch2`**：所有板图写回必须走 LayoutPolish MCP 工具（底层经 `Epcb2Writer` 维护 `ticket`、唯一 16 位 hex ID 与回滚快照），禁止用文本编辑器或正则直接改写工程文件。
- **只修用户选中的**：选择性修复中未选中对象绝不顺带修改；D 类永不自动修复；`STATE_UNKNOWN` 类状态不谎报成功。
- **能力边界透明告知**：对于多分支 T 节点锐角、多电容串联/顺序反转（M3）、差分绕线（M4）与割裂铺铜/混排整改（M5），工具提供精确坐标、红线与改板建议，需由工程师在 EDA 中交互微调铜皮与走线，不强行破坏原有电路连通性。
- **6/8 层证据边界**：多层板支持 2–8 层；6/8 层数字为 KiCad 板离线首跑、无人工真值，不得表述为真机验证结论。
