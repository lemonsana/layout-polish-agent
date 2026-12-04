---
name: add-pcb-module
description: >-
  Use this skill when implementing, upgrading, or refactoring any PCB audit checker
  (M2-M5), layout optimizer (M1/M2 writeback), or visual report generator in LayoutPolish Agent.
---

# 新增或升级 PCB 体检/优化模块标准流程

在动工任何 M1–M5 模块升级或新增规则时，严格按以下 6 步推进，避免改坏旧逻辑或偏离验收指标。

## 执行步骤

1. **对齐上下文与验收契约**
   - 读取 `docs/PROGRESS.md`、`docs/architecture.md` 与 `ACCEPTANCE.md` 对应条目（T1–T7）。
   - 明确本次改动的输入数据结构、输出 `dataclass` 契约、性能/安全边界与异常降级策略。

2. **核查真实 `.eprj3` 字段**
   - 切勿猜测 `.epcb2` / `.esch2` 的字段名；用 Python 脚本检查 `samples/` 下真实板子的对应记录，或用 `lceda-pro doc format` 确认字段语义。

3. **编码实现（遵守子目录 `AGENTS.md`）**
   - 体检逻辑放 `src/layout_polish/checkers/`（纯函数、零磁盘写入）。
   - 写回优化逻辑放 `src/layout_polish/optimizers/`（先快照备份 → 碰撞安全预检 → 增量写回 → 统计 `before`/`after`）。
   - 接入 `src/layout_polish/cli.py` 子命令与选项，保持旧命令向后兼容。

4. **补齐自动化测试**
   - 在 `tests/` 中增加针对 `samples/` 真实工程的回归测试，以及至少 1 个构造故障/异常边界测试。
   - 若涉及 `.eprj3` 写回，必须在临时目录（`tempfile.TemporaryDirectory`）上测试，绝不污染 `samples/` 原始基线，并在测试或验证脚本中调用 `lceda-pro format validate`。

5. **全量验证**
   ```powershell
   $env:PYTHONPATH = "src"
   python -m unittest discover -s tests -v
   ```
   确认全部测试通过且无隐私信息残留。

6. **更新文档与提交**
   - 更新 `docs/PROGRESS.md`（若涉及架构/决策变化同步更新 `docs/architecture.md`）与 `ACCEPTANCE.md` 状态列。
   - 提交清晰的 Conventional Commit。
