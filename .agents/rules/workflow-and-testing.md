---
description: Project workflow, contract-first coding, and verification discipline.
---

# 开发工作流与测试纪律

1. **先定契约再写代码**：动工复杂模块（如 M1 丝印求解器、M2 倒角写回、M3 BFS 拓扑、M5 2D 跨分割）前，先明确输入/输出数据结构、算法边界与验收用例，再拆步编码。
2. **测试即活文档**：任何代码修改提交前，必须运行 `PYTHONPATH=src python -m unittest discover -s tests -v` 并确保 100% 通过。
3. **小步高频、语义化 Commit**：遵循 Conventional Commits（`feat:` / `fix:` / `refactor:` / `docs:` / `test:` / `chore:`），每个独立子功能单独提交，保持清晰连续的开发记录。
4. **控制上下文膨胀**：单一会话专注 1 个模块或 PR；任务收尾时更新 `docs/PROGRESS.md` 与 `ACCEPTANCE.md`，方便下次新会话零成本接续。
