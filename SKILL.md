---
name: layout-polish
description: >-
  Audit and optimize JLCEDA Pro (.eprj3 / .epcb2 / .epro2) PCB layouts via the
  LayoutPolish zero-dependency MCP Server or CLI. Covers M1 collision-free silkscreen
  relayout & schematic pin-label generation, M2 45-degree chamfering, M3 decoupling
  BFS topology, M4 implicit diff-pair skew, and M5 power/ground return-plane redline
  diagnostics. Defaults to dry_run=true for safe preview before any disk write.
---

# LayoutPolish Agent — PCB 中后期体检与丝印美化技能（用户态 Skill）

> **定位说明**：本文件为面向 **Claude Code / OpenAI Codex / Antigravity / DeepSeek Harness / OpenCode / Cursor** 等 AI 编程宿主的**对外用户态 Skill**，用于挂载并驱动 LayoutPolish MCP Server 完成嘉立创 EDA 工程诊断与安全优化；区别于仓库内部开发专用的 `.agents/skills/`（`add-pcb-module`、`lceda-cli-verify` 等）。

---

## 1. 触发时机（When to Trigger）

当用户提出以下任一需求时启用本 Skill：
- 对嘉立创 EDA 专业版工程（`.eprj3` 目录、`.epcb2` 单板或云端导出 `.epro2` 归档）做**打板前中后期体检**；
- 整理 **M1 丝印**（消除压焊盘、丝印互叠、出板框，统一 0°/90° 朝向并贴近所属器件；小过孔不作为丝印避让规则）或结合原理图 `.esch2` 为排针/接线端子自动生成功能丝印（`GND`/`3V3`/`SCL`/`SDA`/`SWDIO` 等）；
- 执行 **M2 直角/锐角走线检测与安全 45° 倒角**（保护焊盘/过孔锚点、多分支 T 节点与异网间距）；
- 排查 **M3 去耦电容布局与串联/先过芯片后电容拓扑**、电容 GND 过孔距离；
- 识别 **M4 隐式差分对**（如 `PA12/PA11`）与线长差（Skew）/ 解耦分叉，过滤运放模拟对误报；
- 诊断 **M5 DCDC/LDO 电源模块下方参考地覆盖率**、跨分割走线红线、`POURED` 热风焊盘连接与模拟/开关电源混排；
- 导出零外部 CDN 的交互式 **SVG/HTML 红线与前后对比报告**。

---

## 2. 订阅套餐「零 API Key 挂载」模式

如果你正在使用 **Claude Code / Codex / Antigravity / DeepSeek Harness / OpenCode / Cursor** 等 AI 宿主订阅套餐，**无需配置任何额外的 `LLM_API_KEY` 或 `.env`**：

1. **导出并粘贴 MCP 配置**（自动注入 `"PYTHONUTF8": "1"` 避免 Windows 中文乱码，默认自动附带仓库 `PYTHONPATH`）：
   ```bash
   python -m layout_polish.cli mcp-config --client claude --skill-path
   python -m layout_polish.cli mcp-config --client codex --skill-path
   python -m layout_polish.cli mcp-config --client cursor --skill-path
   python -m layout_polish.cli mcp-config --client generic --skill-path
   ```
2. **直接把推理交给宿主大模型**：调用 `audit_pcb(..., vendor="rules")`、`generate_pin_labels(..., vendor="rules")`、`advise_pcb(..., vendor="rules")` 时，LayoutPolish 确定性物理引擎与 `.esch2` 规则底座提供 100% 真实几何/网表数值，**由当前宿主自身的订阅模型直接完成语义解读与中文改板方案输出**，零二次 API 计费。

---

## 3. MCP 9 工具清单与安全门禁（100% 对齐 `mcp_server.py`）

| 工具名 | 权限属性 | 核心用途 | 安全门禁 / 关键参数 |
| :--- | :--- | :--- | :--- |
| `discover_projects` | 只读 (`readOnlyHint`) | 发现打开中的 JLCEDA 会话、`extra_paths` 与 `samples/` 工程 | `include_sessions`、`samples_dirs`、`extra_paths` |
| `audit_pcb` | 只读 (`readOnlyHint`) | M1–M5 全量 4+1 只读体检（自动解析 `.esch2` 原理图） | 推荐默认 `vendor="rules"`；支持 `max_decouple_mm`、`max_gnd_via_mm`、`max_skew_mm`、`board_margin_mil` |
| `optimize_silkscreen` | 写回优化 | M1 全局无碰撞丝印重排（消除压焊盘/互叠/出板框，强化贴近器件与 0°/90° 朝向统一） | **默认 `dry_run=true`**；`preferred_angle_deg` (`0` \| `90`)、`repack_all`、`validate=true` |
| `generate_pin_labels` | 写回优化 | M1 读取 `.esch2`（及可选语义）为排针/接口写入 `STRING` 功能丝印 | **默认 `dry_run=true`**；`designators`、`vendor="rules"`、`skip_existing=true` |
| `chamfer_tracks` | 写回优化 | M2 安全 45° 自动倒角（自动跳过锚点/多分支/锁定/冲突区） | **默认 `dry_run=true`**；返回 `rebuild_pour_required` 与 `affected_pours` |
| `generate_report` | 只读输出文件 | 生成独立零 CDN HTML5+SVG 红线诊断/前后对比报告 | 支持 `out`、`compare_after`、`pcb_index`、`pcb_title`、`all_boards` |
| `advise_pcb` | 只读 (`readOnlyHint`) | 基于真实 M2–M5 审计生成逐脚整改动作清单 | `focus` (`M2` \| `M3` \| `M4` \| `M5`)、`vendor="rules"` |
| `validate_project` | 只读 (`readOnlyHint`) | 调用本机 `lceda-pro format validate` 校验 `.epcb2` 完整性 | 依赖本机安装 JLCEDA Pro CLI |
| `run_workflow_pipeline` | 编排流水线 | 串联执行 `audit -> silkscreen -> pin-labels -> chamfer -> report` | **默认 `dry_run=true`**；非 `dry_run` 时自动留存工作流前临时快照供对比报告 |

> **`.epro2` 归档前置处理**：MCP 工具直接面向 `.eprj3` 目录 / `.eprj3` 清单 / `.epcb2` 单板。若用户手里只有云端导出的 `.epro2`，先引导或通过终端执行：
> ```bash
> python -m layout_polish.cli unpack path/to/board.epro2 -o path/to/board_eprj3
> ```

---

## 4. 推荐标准工作流（Recommended Workflow）

请按以下顺序推进，**严禁跳过预演直接落盘修改用户工程**：

1. **Step 1 · 定位工程与只读体检**
   - 若用户未指定明确路径，先调用 `discover_projects` 查找候选工程。
   - 调用 `audit_pcb(project=..., vendor="rules")` 获取 M1–M5 真实诊断快照。
   - 用清晰表格汇总现状：M1 丝印冲突（压焊盘/互叠/出板框/非标角）、M2 直角/锐角（区分可倒角与多分支跳过）、M3 去耦问题、M4 差分对 Skew、M5 电源模块 GND 覆盖率与跨分割/混排风险。

2. **Step 2 · 强制先走 `dry_run=true` 预演**
   - 对用户需要自动优化的项，先调用 `optimize_silkscreen`、`generate_pin_labels` 或 `chamfer_tracks`（保持默认 `dry_run=true`，不修改磁盘）。
   - 向用户汇报**真实预演结果**：冲突/角点前后变化、`applied_count`、`skipped` 结构化原因（如 `MULTI_BRANCH_JUNCTION`、`LOCKED_SILKSCREEN`）、以及 M2 是否触发 `rebuild_pour_required`。

3. **Step 3 · 用户明确确认后再执行写回（`dry_run=false`）**
   - 只有在用户确认同意修改磁盘工程后，才显式传 `dry_run=false` 执行写回（或运行 `run_workflow_pipeline(..., dry_run=false)`）。
   - **校验门禁**：默认保持 `validate=true`（写前自动生成 `.layout_polish_backups/*.epcb2.bak` 快照 + 严格 LF 换行 + `lceda-pro format validate` 零新增 ERROR 门禁，失败自动回滚）。仅当用户处于无桌面 EDA 的纯离线/Linux 环境并明确要求跳过格式门禁时，才可显式传 `validate=false` 并提示事后在嘉立创 EDA 中打开复核。

4. **Step 4 · 生成可视化前后对比报告**
   - 调用 `generate_report`，将写回生成的 `writeback.snapshot_path` 作为 `project`（Before）、当前工程目录作为 `compare_after`（After），产出交互式 HTML5+SVG 对比报告。

5. **Step 5 · 收尾提示（防覆盖与重建铺铜）**
   - 若返回 `active_eda_sessions` 非空，必须提醒用户在嘉立创 EDA 中**不要直接按 `Ctrl+S` 覆盖**，应重新打开工程以重载最新 `.epcb2`。
   - 若 `chamfer_tracks` 返回 `rebuild_pour_required=true`，务必提醒用户在嘉立创 EDA 中按 **`Shift+B` 重建全部铺铜**。

---

## 5. 绝对红线（Hard Guardrails）

- **零幻觉原则**：严禁编造未在 MCP 工具 JSON 返回中出现的位号、网络名、坐标、Skew 数值或覆盖率百分比。
- **严禁手改 `.epcb2` / `.esch2`**：所有板图写回必须走 LayoutPolish MCP 工具（底层经 `Epcb2Writer` 维护 `ticket`、唯一 16 位 hex ID 与回滚快照），禁止用文本编辑器或正则直接改写工程文件。
- **能力边界透明告知**：对于多分支 T 节点锐角、多电容串联/顺序反转（M3）、差分绕线（M4）与割裂铺铜/混排整改（M5），工具提供精确坐标、红线与改板建议，需由工程师在 EDA 中交互微调铜皮与走线，不强行破坏原有电路连通性。
