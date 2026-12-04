---
description: Local rules for `.eprj3` / `.epro2` parsing, coordinate transforms, and privacy sanitization.
---

# Parser 子目录局部规则（`src/layout_polish/parser/`）

1. **最终一致性合并**：`.esch2` / `.epcb2` / `.ecfg` / `.epan2` 均为多 `DOCHEAD` 日志流（`{outer}||{inner}|`）。同一文档内相同 `(type, id)` 必须按更大 `ticket` 覆盖；内层为空字符串 `""` 视为已删除图元，加载到内存模型时必须过滤掉。
2. **双键坐标系规则（`TYAxisDirection`）**：
   - `SCH` / `SCH_PAGE` / `SIM_SCH` / `SIMULATION` / `SYMBOL`：从云端 `.epro2` 解包到本地 `.eprj3` 时，仅对官方翻转表中的坐标字段取反并写入 `"yAxisDirection":"up"`；不得翻转 `rotation`、`isMirror`、`zIndex` 或半径/宽度等幅值字段。
   - `PCB` / `FOOTPRINT` / `DEVICE` / `BLOB` / `FONT`：**整段原样透传**，绝不做 Y 翻转。
   - 注意 `POLY` 在原理图域与封装/PCB 域结构不同，必须按 `(docType, recordType)` 双键区分。
3. **单位约定**：
   - `PCB` / `FOOTPRINT` 坐标、线宽、字号、孔径统一为 `mil`（转 `mm` 乘以 `0.0254`）。
   - `SCH_PAGE` / `SYMBOL` 坐标统一为 `10 mil`（`0.01 inch`）。
   - 底层元件焊盘转为世界坐标时，Bottom 层（`layerId == 2`）需先镜像本地 X 坐标再旋转平移。
4. **换行与脱敏**：写出 `.eprj3` 文本文件一律使用 `newline="\n"`（LF）；`sanitize=True` 时必须清空 `DOCHEAD.user` 并替换标题栏中的个人标识文本。
