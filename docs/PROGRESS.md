# 开发进度与会话交接日志（PROGRESS.md）

> **新会话开场指令**：直接告诉 AI「先阅读 `docs/PROGRESS.md` 和 `docs/architecture.md`，然后开始推进下一个目标模块」。

---

## 1. 当前总体状态

- **当前版本**：`v0.3`（核心底座、4+1 体检、`.epcb2` 安全写回快照器、M2 安全 45° 自动倒角写回与 **M3 去耦电容 BFS 铜线图拓扑/GND 过孔检查**均已跑通，自动化测试 **22/22** 全部通过）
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
  - M3 **IC 去耦电容空间距离 + BFS 铜线图拓扑防串接 + GND 过孔距离检查**（`checkers/power_graph.py` + `checkers/decoupling.py` + `cli.py audit --max-gnd-via-mm`）：构建焊盘/过孔/T 节点/交叉点精确切分铜线图与铺铜桥接、三级物理电源源头自动识别（内层/大面积电源平面、两轮递推稳压/电感/接口源头、连通分量结构回退 + `power_source_hints`）、基于阻断 BFS 的「电源主干→IC 引脚→电容」顺序反转检测（`REVERSED_ORDER`）与多电容串联检测（`DAISY_CHAIN`，放行并联星型与 4 层独立电源平面过孔）、同网络电容 GND 焊盘到最近地过孔距离检查（`GND_VIA_TOO_FAR` / `MISSING_GND_VIA`，自动区分 `AGND`/`DGND` 并豁免通孔电容），同时修正 `USB*` 连接器误判为 IC 及 LDO 输出脚误判为负载脚的问题；
  - M4 规则差分对识别与物理线长差（Skew）精确核算；
  - M5 多地网络分类、参考层铺铜与漏单点汇接基础检测。
- [x] **工程化基础设施**：`tests/test_real_boards.py` + `tests/test_writeback_and_chamfer.py` + `tests/test_decoupling_topology.py`（**22 项测试全部通过**）、`.gitattributes` 强制 LF 换行、完整分层 `AGENTS.md` 规则、4 个按需 `.agents/skills/` 技能及 `docs/` 真相源文档。

---

## 3. 下一阶段任务队列（按推荐实现顺序）

每次新开一个会话专注完成其中 **1 个独立任务** 并提交 Commit：

1. **[P0 · T2] M1 丝印全局无碰撞自动排版求解器 + 写回**：
   - 复用 `Epcb2Writer` 与 `optimizers/geometry2d.py`，构建焊盘/过孔/板框/丝印 2D 障碍物网格，采用候选位多目标评分 + 局部搜索/模拟退火求解最优 `(x, y, angle)` 并写回 `.epcb2`，验证冲突数下降 ≥90%（常规板归零）。
2. **[P0 · T2 & T4] `.esch2` 原理图网表解析 + AI 语义增强层**：
   - 解析 `.esch2` 提取器件型号、引脚网络与排针/接口连接；接入 `llm_client.py` 实现「排针/接口功能丝印自动生成写回」与「隐式命名隐藏差分对识别」。
3. **[P0 · T5] M5 常见电源模块（DCDC/LDO 等）地回流平面跨分割与模拟/功率混排检测 + SVG/HTML 红线对比报告**：
   - 覆盖 DCDC（开关稳压/升降压）、LDO（线性稳压）等常见电源模块，检测芯片/功率电感/输入输出电容及散热焊盘正下方参考层 GND 铜皮覆盖率、跨分割走线与地回流路径连续性（输入地/芯片地/输出地连通与就近散热地过孔），同时检出显式 `AGND`/`DGND`/`PGND` 跨缝走线及统一地下的模拟/功率混排；生成可视化 SVG/HTML 前后对比报告。
4. **[P1 · T6 & T7] 多厂商大模型横评脚本（8–12 家）+ 演示案例打磨**：
   - 编写 `eval_models.py` 在统一测试集上跑通 ≥8 家厂商模型并固化脱敏评测报告；按需补充装配位号图或基础库替换建议。

---

## 4. 已知问题与待优化细节

- `samples/current_0_20ma_board/pcb/PCB1.epcb2` 存在 1 条原云端历史工程自带的悬空泪滴引用（`TEARDROP.refs` 指向已删除图元），解包器未改动原数据；后续可考虑在 `validate` 或清理模式下提供可选修复提示。
- `checkers/diff_pair.py` 当前在 `current_0_20ma_board` 中将运放模拟输入 `IN+`/`IN-` 按通用 `+`/`-` 规则归为 `HIGH_SPEED` 差分对；后续结合 `.esch2` 器件语义（运放 vs 高速接口）做精确区分。

---

## 5. 最新会话交接摘要（2026-12-04）

- **本次会话完成（M3 去耦电容 BFS 铜线图拓扑与 GND 过孔距离检查）**：
  - 扩展 `src/layout_polish/optimizers/geometry2d.py`：新增 `segment_intersection_point`、`point_in_polygon`、`point_in_pour`、`pour_path_bbox`、`pour_path_area`（支持 EasyEDA 矩形 `'R'` 与一般多边形铺铜路径，供 M3 与后续 M5 复用）；
  - 新增 `src/layout_polish/checkers/power_graph.py`：实现电源网络精确切分铜线图 `build_power_net_graph`（在所有接触焊盘/过孔/T 节点/线段交叉点处切分导线并桥接同网络铺铜，保证遍历不可绕过焊盘）、三级物理电源源头自动识别 `identify_power_sources_for_pcb`（支持内层/大面积电源平面、两轮递推稳压/开关/Buck 电感/电源接口源头及结构回退，支持 `power_source_hints`）以及 `bfs_reachable` / `shortest_paths_from_roots` / `reconstruct_path`；
  - 升级 `src/layout_polish/checkers/decoupling.py`：新增 `audit_decoupling` / `DecouplingAuditSummary`，保持 `check_decoupling` 与 `DecouplingIssue.to_dict()` 向后兼容；实现 `REVERSED_ORDER`（电源主干→IC 引脚→电容与长悬尾分支）、`DAISY_CHAIN`（阻断 BFS 验证的多电容串联并自动归并最长链、豁免并联星型/4 层独立平面过孔及远端稳压器输出滤波电容组）、`UNROUTED`（空板/未布线网络/悬空电源脚）与 `GND_VIA_TOO_FAR`/`MISSING_GND_VIA`（严格匹配同地网络、豁免通孔电容），并修正 `USB*` 连接器误判 IC 与 LDO 输出脚误判负载脚；
  - 更新 `src/layout_polish/cli.py`：`audit` 子命令新增 `--max-gnd-via-mm`（默认 `3.0`）并输出结构化 `M3_decoupling_audit`（含 `counts_by_type`、`power_sources`、`checked_ic_pins`、`checked_caps` 与 `samples`）；
  - 新增 `tests/test_decoupling_topology.py`（9 项测试覆盖构造正常/顺序反/双层过孔/长分支/3 电容串联/并联星型/4 层电源平面/AGND-DGND 过孔过滤/通孔豁免/回退源头/空板与未布线边界，以及 3 套真实板子的电源源头、顺序反、多电容串联、GND 过孔距离与 CLI `audit` JSON 回归）；
  - 真实工程实测检出：`stm32f405_board`（`REVERSED_ORDER`: 6、`DAISY_CHAIN`: 4、`GND_VIA_TOO_FAR`: 5、`TOO_FAR`: 1）、`current_0_20ma_board`（`REVERSED_ORDER`: 8、`DAISY_CHAIN`: 2、`GND_VIA_TOO_FAR`: 5）、`usb_hub_board`（`REVERSED_ORDER`: 4、`DAISY_CHAIN`: 5、`GND_VIA_TOO_FAR`: 3、`TOO_FAR`: 8、`MISSING_CAP`: 2）。
- **验证状态**：`PYTHONPATH=src python -m unittest discover -s tests -v` **22/22 全部通过**（含实机 `JLCEDA Pro 4.1.123.e61f456f` 校验与无头打开/销毁闭环）。
- **推荐下一会话开场**：
  > 「先看 `docs/PROGRESS.md` 和 `docs/architecture.md`，我们推进队列第 1 项：实现 M1 丝印全局无碰撞自动排版求解器并接入 `Epcb2Writer` 安全写回，补充真实工程与构造碰撞单元测试。」
