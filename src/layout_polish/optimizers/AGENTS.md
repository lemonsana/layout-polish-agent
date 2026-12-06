---
description: Local rules for PCB layout optimizers that write back modifications to `.eprj3` files.
---

# Optimizers 子目录局部规则（`src/layout_polish/optimizers/`）

1. **写回安全三件套（强制）**：
   - **修改前快照**：任何修改 `.epcb2` / `.esch2` 的入口必须先备份原文件（支持原子回滚）。
   - **碰撞与安全预检**：丝印挪位不得压焊盘/出板框/互相重叠（小过孔不影响丝印，无需避让）；直角倒 45° 斜角不得与邻近不同网络焊盘、过孔或走线产生间距违例。若局部空间无安全解，**必须优雅跳过并记录原因**，禁止强改造成短路。
   - **格式门禁**：写出修改后必须通过 `LcedaCli.validate_format(..., lenient=True)` 校验无新增 `ERROR`；若校验失败立即回滚并抛出明确错误。
2. **日志一致性写回**：修改已有图元（如 `ATTR` 的 `x`/`y`/`angle`/`fontSize` 或替换 `LINE` 线段）时，应正确递增 `ticket`（或保持记录结构完整与 LF 换行），确保嘉立创 EDA 打开时能实时双向同步重载且不破坏网表。
3. **量化前后对比**：每次优化运行必须同时返回 `before` 与 `after` 的客观统计指标（如压焊盘数、重叠数、朝向统一率、距器件平均距离、已倒角数、跳过数），供报告与验收核对。
