---
name: session-handoff
description: >-
  Use this skill at the end of a feature, PR, or long conversation before switching
  to a new session, to persist current progress, modified files, open issues, and
  exact next steps into `docs/PROGRESS.md`.
---

# 会话收尾与交接摘要流程

当完成一个独立模块、重要修复，或准备结束当前长对话切换新会话时执行本流程，确保下一次新对话只需读取 `docs/PROGRESS.md` 即可无缝接手。

## 执行步骤

1. **运行全量测试**：
   ```powershell
   $env:PYTHONPATH = "src"
   python -m unittest discover -s tests -v
   ```
2. **隐私与脏文件检查**：
   - 执行 `git status`，确认没有临时输出文件、`.env`、`samples/_raw_epro2/` 或个人敏感信息被意外跟踪。
3. **更新 `docs/PROGRESS.md`**：
   - 更新「已完成项」「进行中/待办队列」「已知问题」与底部的「最新交接摘要」（包含本次改动文件清单、验证结果和下一会话推荐开场指令）。
   - 如涉及模块边界或重要设计权衡，同步在 `docs/architecture.md` 中追加 ADR 记录。
   - 若达成验收表某项里程碑，同步更新 `ACCEPTANCE.md`。
4. **原子提交并推送（如用户需要）**：
   - 使用语义化 Commit 提交变更，保持仓库工作区干净。
