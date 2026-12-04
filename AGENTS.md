---
description: Global architectural rules, hard invariants, and AI collaboration workflow for LayoutPolish Agent.
---

# LayoutPolish Agent — 项目全局规则（AGENTS.md）

本文件为仓库根目录全局规则，子目录包含更细粒度的局部规则（按工作目录自动向上继承加载）。

## 1. 项目定位与技术栈

- **定位**：面向嘉立创 EDA 专业版（JLCEDA Pro V4.1.70+）的 PCB 中后期智能体检与丝印无碰撞美化 Agent（M1 丝印美化与语义标脚 + M2 直角/锐角检测与安全 45° 倒角 + M3 去耦电容防串接拓扑 + M4 隐藏差分对识别与线长差 + M5 多地系统与 DCDC 地平面体检）。
- **技术栈**：Python 3.10+；核心解析、体检与 CLI 桥接仅依赖 Python 标准库（零强制第三方依赖），可选依赖见 `pyproject.toml`（`shapely`、`httpx`、`pytest`）。
- **EDA 底座**：原生读写 `.eprj3` 目录化工程（`.esch2` / `.epcb2`）+ 嘉立创内置 CLI `lceda-pro`。

## 2. 目录职责

| 路径 | 职责 |
| :--- | :--- |
| `src/layout_polish/bridge/` | 嘉立创 `lceda-pro` CLI 封装（`doctor` / `open` / `invoke` / `format validate` / `session close`） |
| `src/layout_polish/parser/` | `.epro2 → .eprj3` 解包器与 `.eprj3` 日志流解析器（含子目录规则） |
| `src/layout_polish/checkers/` | 确定性 PCB 规则体检引擎 M2–M5（含子目录规则） |
| `src/layout_polish/optimizers/` | 写回式版图优化引擎 M1 丝印重排 / M2 安全倒角（含子目录规则） |
| `src/layout_polish/agent/` | OpenAI-Compatible 多厂商大模型适配层、侧边栏指令路由与确定性摘要 |
| `src/layout_polish/server/` | 纯标准库侧边栏本地 HTTP 桥接服务、前端静态界面与 `.eext` 打包器 |
| `extensions/lceda-sidebar/` | 嘉立创 EDA 专业版侧边栏扩展清单与入口脚本 |
| `tests/` | 基于真实 `.eprj3` 工程的自动化测试（标准库 `unittest` 可直接运行） |
| `samples/` | 已脱敏的真实 `.eprj3` 公开测试工程（原始未脱敏归档位于 `_raw_epro2/` 且已被 `.gitignore` 忽略） |
| `docs/` | 真相源文档：`architecture.md`（架构与 ADR）、`PROGRESS.md`（动态进度与会话交接） |
| `.agents/` | 流程规范与按需加载的 Skill（`lceda-cli-verify`、`add-pcb-module`、`multi-model-eval`、`session-handoff`） |

## 3. 绝对不能碰的红线（Hard Invariants）

1. **禁止伪造或硬编码检查结果**：所有检测指标、写回改动与多模型评测必须来自真实 `.eprj3` 数据与真实运行输出。
2. **禁止裸写破坏工程文件**：任何写回 `.eprj3`（`.epcb2`/`.esch2`）的操作必须先创建可回滚快照，强制使用 LF 换行，并在写回后调用 `lceda-pro format validate` 校验通过。
3. **严守坐标系约定**：原理图族（`SCH` / `SCH_PAGE` / `SYMBOL`）单位为 `10 mil` 且 `.eprj3` 本地文件按 `TYAxisDirection` 翻转为 Y 向上；PCB 族（`PCB` / `FOOTPRINT`）单位为 `mil`，**严禁对 PCB 坐标做 Y 翻转**。
4. **禁止泄露隐私与密钥**：严禁向 Git 提交任何个人真实姓名、学号、手机号、嘉立创账号信息、`samples/_raw_epro2/` 或大模型 API Key。
5. **CLI 发现优先，禁止凭记忆盲调**：调用 `lceda-pro` 命令或 `eda.*` API 前必须通过 `--help` / `doc api` / `doc format` 核实当前版本签名，并记得在 PowerShell 中通过 `| Out-String` 或 Python `subprocess.run` 捕获输出；通过 CLI 打开的临时会话用完必须 `session close --destroy`。
6. **禁止在公开文档写入个人日程/隐私信息**：`README.md`、`ACCEPTANCE.md`、`docs/` 仅记录技术架构、验收指标与工程进度。

## 4. 编码与可维护性规范

- 所有模块开启 `from __future__ import annotations`，使用清晰的类型注解与 `dataclass` 契约，单文件职责单一、尽量控制在 400 行以内。
- 几何/图论确定性计算与大模型语义推理严格分层：数值指标必须由确定性代码算出，LLM 只负责语义识别、策略解析与整改建议。
- 每次改动代码后，必须运行：
  ```powershell
  $env:PYTHONPATH = "src"; python -m unittest discover -s tests -v
  ```

## 5. 会话启动与交接约定

- **新会话开场**：先读取 `docs/PROGRESS.md` 与 `docs/architecture.md`，确认当前基线与目标模块后再动工。
- **一功能一会话**：每完成一个独立模块或重要 PR，触发 `session-handoff` Skill 更新 `docs/PROGRESS.md` 与 `ACCEPTANCE.md` 并完成测试与 Commit。
