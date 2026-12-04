# 开发进度与会话交接日志（PROGRESS.md）

> **新会话开场指令**：直接告诉 AI「先阅读 `docs/PROGRESS.md` 和 `docs/architecture.md`，然后开始推进下一个目标模块」。

---

## 1. 当前总体状态

- **当前版本**：`v0.2`（核心底座、4+1 基础体检、`.epcb2` 安全写回快照器与 M2 安全 45° 自动倒角写回已跑通，自动化测试 13/13 全部通过）
- **实测环境**：`JLCEDA Pro 4.1.123.e61f456f`（Windows，Python `3.13.4`）
- **仓库地址**：https://github.com/lemonsana/layout-polish-agent
- **赛事立项状态**：已在立创开源平台提交立项申请（当前状态：**审核中**）

---

## 2. 已完成里程碑

- [x] **CLI 桥接层（`bridge/lceda_cli.py`）**：打通 `doctor`、`mode query`、`session list`、`format validate`、`open --headless`、`session close --destroy`、`invoke`。
- [x] **格式解包与安全读写层（`parser/`）**：
  - 完成符合官方 `TYAxisDirection` 规范的 `.epro2 → .eprj3` 解包器与自动脱敏；
  - 完成 `.eprj3` 多 `DOCHEAD` 最终一致性 `ticket` 合并解析、封装世界坐标焊盘计算（含旋转角 `PadWorld.angle` 与走线锁定状态 `TrackSegment.locked`）；
  - 完成通用 `.epcb2` 安全增量写回器 `Epcb2Writer`（`parser/epcb2_writer.py`）：原样保留非 PCB 块与未改行、递增 `ticket` 并保留 `firstTicket`、唯一 16 位 hex ID 分配、可选 `TEARDROP` 级联墓碑删除、写前字节级快照备份 + 原子 LF 落盘 + `lceda-pro format validate` 零新增 ERROR 门禁 + 校验失败自动回滚；
  - 导出并脱敏 3 套真实公开测试工程（`stm32f405_board`、`current_0_20ma_board`、`usb_hub_board`，隐私扫描 0 残留），实测无头打开/关闭通过。
- [x] **v0.1 体检基线 + M2 安全倒角写回（`checkers/` & `optimizers/`）**：
  - M1 丝印 2D 碰撞扫描（压焊盘、压过孔、互叠、非标准朝向、字高/线宽）；
  - M2 直角/锐角走线精准检测 + **安全 45° 自动倒角写回**（`optimizers/geometry2d.py` + `optimizers/chamfer.py` + `cli.py chamfer` 子命令）：精确 2D 线段/旋转焊盘/过孔间距预检、自适应回退切边尺寸搜索、串联拐点实时坐标联动、自动跳过焊盘/过孔锚点/多分支 T 节点/锁定走线/短线/狭窄冲突区并输出结构化原因；已在 `usb_hub_board` 真实工程和注入故障矩阵上通过 `lceda-pro format validate` 与无头打开复验；
  - M3 IC 去耦电容空间距离检查；
  - M4 规则差分对识别与物理线长差（Skew）精确核算；
  - M5 多地网络分类、参考层铺铜与漏单点汇接基础检测。
- [x] **工程化基础设施**：`tests/test_real_boards.py` + `tests/test_writeback_and_chamfer.py`（13 项测试全部通过）、`.gitattributes` 强制 LF 换行、完整分层 `AGENTS.md` 规则、4 个按需 `.agents/skills/` 技能及 `docs/` 真相源文档。

---

## 3. 下一阶段任务队列（按推荐实现顺序）

每次新开一个会话专注完成其中 **1 个独立任务** 并提交 Commit：

1. **[P0 · T4] M3 去耦电容“防串接/顺序反”图论 BFS 拓扑检查**：
   - 将电源网络铜线与焊盘建图，检测“电源主干先过 IC 引脚再进电容”、多电容错误串联以及电容 GND 脚到最近地过孔距离。
2. **[P0 · T2] M1 丝印全局无碰撞自动排版求解器 + 写回**：
   - 复用 `Epcb2Writer` 与 `optimizers/geometry2d.py`，构建焊盘/过孔/板框/丝印 2D 障碍物网格，采用候选位多目标评分 + 局部搜索/模拟退火求解最优 `(x, y, angle)` 并写回 `.epcb2`，验证冲突数下降 ≥90%（常规板归零）。
3. **[P0 · T2 & T4] `.esch2` 原理图网表解析 + AI 语义增强层**：
   - 解析 `.esch2` 提取器件型号、引脚网络与排针/接口连接；接入 `llm_client.py` 实现「排针/接口功能丝印自动生成写回」与「隐式命名隐藏差分对识别」。
4. **[P0 · T5] M5 DCDC 功率区地平面跨分割与模拟/功率混排检测 + SVG/HTML 红线对比报告**：
   - 检测 DCDC 芯片/电感正下方参考层 GND 覆盖率与跨分割走线、显式 `AGND`/`DGND` 跨缝走线及统一地下的模拟/功率混排；生成可视化 SVG/HTML 前后对比报告。
5. **[P1 · T6 & T7] 多厂商大模型横评脚本（8–12 家）+ 演示案例打磨**：
   - 编写 `eval_models.py` 在统一测试集上跑通 ≥8 家厂商模型并固化脱敏评测报告；按需补充装配位号图或基础库替换建议。

---

## 4. 已知问题与待优化细节

- `samples/current_0_20ma_board/pcb/PCB1.epcb2` 存在 1 条原云端历史工程自带的悬空泪滴引用（`TEARDROP.refs` 指向已删除图元），解包器未改动原数据；后续可考虑在 `validate` 或清理模式下提供可选修复提示。
- `checkers/diff_pair.py` 当前在 `current_0_20ma_board` 中将运放模拟输入 `IN+`/`IN-` 按通用 `+`/`-` 规则归为 `HIGH_SPEED` 差分对；后续结合 `.esch2` 器件语义（运放 vs 高速接口）做精确区分。

---

## 5. 最新会话交接摘要（2026-12-04）

- **本次会话完成（队列 1+2：T1 安全写回 + T3 M2 自动倒角）**：
  - 增强 `src/layout_polish/parser/eprj3_loader.py`：补充 `PadWorld.angle` 世界旋转角、`TrackSegment.locked` 锁定标志，并修复墓碑记录在低 `ticket` 下的乱序覆盖边界；
  - 新增 `src/layout_polish/parser/epcb2_writer.py`（`Epcb2Writer`、`WriteBackResult`、`Epcb2ValidationError`、`restore_snapshot`）：实现非 PCB 块与未改行零改动透传、递增 `ticket` 与 `firstTicket` 保留、唯一 16 位 hex `TElementId` 分配、可选 `TEARDROP` 级联删除、写前字节级快照备份、原子 LF 落盘、`lceda-pro format validate` 零新增 ERROR 门禁（兼容含历史悬空泪滴的旧工程基线比对）以及失败自动字节级回滚；
  - 新增 `src/layout_polish/optimizers/geometry2d.py` 与 `src/layout_polish/optimizers/chamfer.py`（`chamfer_pcb`）：基于精确 2D 线段/旋转矩形焊盘/过孔间距预检、自适应倒角尺寸回退与串联拐点实时坐标跟踪实现安全 45° 自动倒角，自动跳过焊盘/过孔锚点、T 型多分支、锁定走线、短线段与异网狭窄冲突区并给出结构化原因；
  - 接入 `src/layout_polish/cli.py` 新增 `chamfer` 子命令（支持 `--dry-run` / `--chamfer-mil` / `--min-clearance-mil` / `--right-angle-only` / `--backup-dir` / `--out`），并在 `.gitignore` 中忽略 `.layout_polish_backups/`；
  - 新增 `tests/test_writeback_and_chamfer.py`（9 项写回与倒角自动化测试，覆盖真实 3 块板子、注入安全/串联/锐角/自适应缩尺/异网走线与焊盘与过孔冲突/锁定/短线边界、离线及实机 `lceda-pro format validate` 校验回滚，以及 `usb_hub_board` 写回后实机无头 `lceda-pro open --headless` 复验）。
- **验证状态**：`PYTHONPATH=src python -m unittest discover -s tests -v` **13/13 全部通过**（含实机 `JLCEDA Pro 4.1.123.e61f456f` 校验与无头打开/销毁闭环）。
- **推荐下一会话开场**：
  > 「先看 `docs/PROGRESS.md`，我们推进队列第 1 项：实现 M3 去耦电容“防串接/顺序反”图论 BFS 拓扑检查与电容 GND 过孔距离核算，并补充真实工程与构造故障单元测试。」
