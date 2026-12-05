# 开发进度与会话交接日志（PROGRESS.md）

> **新会话开场指令**：直接告诉 AI「先阅读 `docs/PROGRESS.md` 和 `docs/architecture.md`，然后开始推进下一个目标模块」。

---

## 1. 当前总体状态

- **当前版本**：`v0.5`（聚焦纯 CLI Agent + Agent Skill 路线：核心底座、4+1 体检、`.epcb2` 安全写回快照器、M1 丝印全局无碰撞自动排版与安全写回、M2 安全 45° 自动倒角写回、M3 去耦电容 BFS 铜线图拓扑/GND 过孔检查、以及默认案例模型 `Google-Gemini / gemini-3.5-flash-lite` 接入与 `advise`/`test-model` CLI 命令均已跑通）
- **实测环境**：`JLCEDA Pro 4.1.123.e61f456f`（Windows，Python `3.13.4`）
- **仓库地址**：https://github.com/lemonsana/layout-polish-agent
- **赛事立项状态**：已在立创开源平台提交立项申请（当前状态：**审核中**）

---

## 2. 已完成里程碑

- [x] **CLI 桥接层（`bridge/lceda_cli.py`）**：打通 `doctor`、`mode query`、`session list`、`format validate`、`open --headless`、`session close --destroy`、`invoke`。
- [x] **格式解包与安全读写层（`parser/`）**：
  - 完成符合官方 `TYAxisDirection` 规范的 `.epro2 → .eprj3` 解包器与自动脱敏；
  - 完成 `.eprj3` 多 `DOCHEAD` 最终一致性 `ticket` 合并解析、封装世界坐标焊盘计算（含旋转角 `PadWorld.angle`、`DEVICE → FOOTPRINT` 安装孔回退解析、独立 `STRING` 丝印与走线/丝印锁定状态 `locked`）；
  - 完成通用 `.epcb2` 安全增量写回器 `Epcb2Writer`（`parser/epcb2_writer.py`）：原样保留非 PCB 块与未改行、递增 `ticket` 并保留 `firstTicket`、唯一 16 位 hex ID 分配、可选 `TEARDROP` 级联墓碑删除、写前字节级快照备份 + 原子 LF 落盘 + `lceda-pro format validate` 零新增 ERROR 门禁 + 校验失败自动回滚；
  - 导出并脱敏 3 套真实公开测试工程（`stm32f405_board`、`current_0_20ma_board`、`usb_hub_board`，隐私扫描 0 残留），实测无头打开/关闭通过。
- [x] **v0.1 体检基线 + M1/M2 写回优化 + M3 拓扑体检（`checkers/` & `optimizers/`）**：
  - **M1 丝印 2D 碰撞扫描 + 全局无碰撞自动排版求解器与安全写回**（`optimizers/silkscreen_grid.py` + `optimizers/silkscreen_candidates.py` + `optimizers/silkscreen_solver.py` + `optimizers/silkscreen.py` + `cli.py silkscreen` 子命令）：统一 2D 障碍物空间哈希网格（旋转焊盘精确 SAT、圆形过孔、圆角/多边形板框内含检测、独立 `STRING` 固定丝印、锁定丝印与器件本体包络），多目标候选位评分（贴近所属器件、归属无歧义、避让其他器件本体、0°/90° 朝向与嘉立创字高/线宽规范、安全余量与最小扰动）+ MRV 贪心初始化 + 模拟退火（SA）+ 1-opt/2-opt 局部修复与残余冲突活网扩展，经 `Epcb2Writer` 走快照备份 + `lceda-pro format validate` 零新增 ERROR 门禁写回；3 套真实工程冲突总数全部归零（下降 **100%**），并通过实机 `lceda-pro open --headless` 复验；
  - M2 直角/锐角走线精准检测 + **安全 45° 自动倒角写回**（`optimizers/geometry2d.py` + `optimizers/chamfer.py` + `cli.py chamfer` 子命令）：精确 2D 线段/旋转焊盘/过孔间距预检、自适应回退切边尺寸搜索、串联拐点实时坐标联动、自动跳过焊盘/过孔锚点/多分支 T 节点/锁定走线/短线/狭窄冲突区并输出结构化原因；已在 `usb_hub_board` 真实工程和注入故障矩阵上通过 `lceda-pro format validate` 与无头打开复验；
  - M3 **IC 去耦电容空间距离 + BFS 铜线图拓扑防串接 + GND 过孔距离检查**（`checkers/power_graph.py` + `checkers/decoupling.py` + `cli.py audit --max-gnd-via-mm`）：构建焊盘/过孔/T 节点/交叉点精确切分铜线图与铺铜桥接、三级物理电源源头自动识别（内层/大面积电源平面、两轮递推稳压/电感/接口源头、连通分量结构回退 + `power_source_hints`）、基于阻断 BFS 的「电源主干→IC 引脚→电容」顺序反转检测（`REVERSED_ORDER`）与多电容串联检测（`DAISY_CHAIN`，放行并联星型与 4 层独立电源平面过孔）、同网络电容 GND 焊盘到最近地过孔距离检查（`GND_VIA_TOO_FAR` / `MISSING_GND_VIA`，自动区分 `AGND`/`DGND` 并豁免通孔电容），同时修正 `USB*` 连接器误判为 IC 及 LDO 输出脚误判为负载脚的问题；
  - M4 规则差分对识别与物理线长差（Skew）精确核算；
  - M5 多地网络分类、参考层铺铜与漏单点汇接基础检测。
- [x] **CLI Agent 编排与多厂商模型接入（`services.py`、`agent/llm_client.py`、`agent/recommender.py`、`cli.py`）**：
  - 保留 `services.py` 确定性高层编排与 `agent/recommender.py` 零幻觉整改建议生成器；
  - 将 `Google-Gemini`（默认 `gemini-3.5-flash-lite`，兼容 `GEMINI_API_KEY` / `GOOGLE_API_KEY` 及可选 `GEMINI_MODEL` / `GEMINI_BASE_URL` 覆写）设为默认推荐案例模型，并在 CLI 提供 `layout-polish test-model` 与 `layout-polish advise` 命令；
  - 已按 ADR-008 移除侧边栏本地 HTTP 服务（`server/`）、`.eext` 扩展（`extensions/`）及 Windows 开机自启脚本，回归零常驻进程的纯 CLI Agent + Skill 路线。
- [x] **工程化基础设施**：`tests/test_real_boards.py` + `tests/test_writeback_and_chamfer.py` + `tests/test_decoupling_topology.py` + `tests/test_silkscreen_optimizer.py` + `tests/test_cli_agent_and_models.py`、`.gitattributes` 强制 LF 换行、完整分层 `AGENTS.md` 规则、4 个按需 `.agents/skills/` 技能及 `docs/` 真相源文档。

---

## 3. 下一阶段任务队列（按推荐实现顺序）

每次新开一个会话专注完成其中 **1 个独立任务** 并提交 Commit：

1. **[P0 · T2 & T4] `.esch2` 原理图网表解析 + AI 语义增强层**：
   - 解析 `.esch2` 提取器件型号、引脚网络与排针/接口连接；接入 `llm_client.py` 实现「排针/接口功能丝印自动生成写回」与「隐式命名隐藏差分对识别」。
2. **[P0 · T5] M5 常见电源模块（DCDC/LDO 等）地回流平面跨分割与模拟/功率混排检测 + SVG/HTML 红线对比报告**：
   - 覆盖 DCDC（开关稳压/升降压）、LDO（线性稳压）等常见电源模块，检测芯片/功率电感/输入输出电容及散热焊盘正下方参考层 GND 铜皮覆盖率、跨分割走线与地回流路径连续性（输入地/芯片地/输出地连通与就近散热地过孔），同时检出显式 `AGND`/`DGND`/`PGND` 跨缝走线及统一地下的模拟/功率混排；生成可视化 SVG/HTML 前后对比报告。
3. **[P1 · T6 & T7] 多厂商大模型横评脚本（8–12 家）+ 演示案例打磨**：
   - 编写 `eval_models.py` 在统一测试集上跑通 ≥8 家厂商模型并固化脱敏评测报告；按需补充装配位号图或基础库替换建议。

---

## 4. 已知问题与待优化细节

- `samples/current_0_20ma_board/pcb/PCB1.epcb2` 存在 1 条原云端历史工程自带的悬空泪滴引用（`TEARDROP.refs` 指向已删除图元），解包器未改动原数据；后续可考虑在 `validate` 或清理模式下提供可选修复提示。
- `checkers/diff_pair.py` 当前在 `current_0_20ma_board` 中将运放模拟输入 `IN+`/`IN-` 按通用 `+`/`-` 规则归为 `HIGH_SPEED` 差分对；后续结合 `.esch2` 器件语义（运放 vs 高速接口）做精确区分。

---

## 5. 最新会话交接摘要（2026-12-05）

- **本次会话完成（聚焦纯 CLI Agent + Skill 路线 & 接入默认案例模型 Google-Gemini）**：
  - 停止本机 `127.0.0.1:8765` 本地桥接服务、卸载 Windows 开机自启脚本（`LayoutPolishBridge.vbs`），并完整移除 `src/layout_polish/server/`、`extensions/lceda-sidebar/`、`dist/`、`agent/intent.py`、`agent/summarize.py` 与 `tests/test_sidebar_and_extension.py`；
  - 保留并强化核心纯 CLI Agent 能力：升级 `agent/llm_client.py` 将 `Google-Gemini`（默认 `gemini-3.5-flash-lite`）设为推荐案例模型，支持 `.env` 自动加载、`GEMINI_MODEL`/`GEMINI_BASE_URL` 覆写与 `test_endpoint()` 连通性检测；在 `cli.py` 新增 `test-model` 与 `advise` 子命令，移除全部侧边栏/自启/分栏命令；
  - 新增 `tests/test_cli_agent_and_models.py`，同步清理 `pyproject.toml`、`README.md`、`AGENTS.md`、`docs/architecture.md`（更新 ADR-008）与 `docs/PROGRESS.md`。
- **推荐下一会话开场**：
  > 「先看 `docs/PROGRESS.md` 和 `docs/architecture.md`，我们推进队列第 1 项（P0 · T2 & T4）：实现 `.esch2` 原理图网表解析并接入 `Google-Gemini` / 多厂商 LLM 语义层，完成排针/接口功能丝印自动生成写回与隐式命名隐藏差分对识别，补充真实工程与构造测试。」

---

### 上一次会话交接摘要（2026-12-04）

- **本次会话完成（M1 丝印全局无碰撞自动排版求解器与安全写回）**：
  - 升级 `src/layout_polish/optimizers/geometry2d.py`：依据官方 `TPcbSinglePolygon` 规范修正 EasyEDA 矩形 `'R'` 的 `sub[5]=rot` 与 `sub[6]=cornerRadius` 槽位解析并实现圆角矩形与 `'CIRCLE'` 轮廓采样；新增 `decode_outline_polygons`、`aabb_intersects_aabb`、`aabb_overlap_area`、`aabb_distance`、`pad_world_aabb`、`aabb_intersects_oriented_pad`（旋转焊盘精确 SAT）、`aabb_intersects_circle`（圆形过孔精确碰撞）与 `box_inside_polygon`（含圆角/凹角板框内缩判定）；
  - 升级 `src/layout_polish/parser/eprj3_loader.py`：新增 `estimate_text_size`、`silkscreen_bbox_for_pose` 与 `anchor_for_bbox_center`（支持全部 9 种 `EAlign` 对齐与底层 `mirror` 镜像正反算），新增 `SilkscreenText` 解析独立 `STRING` 丝印图元，补齐 `SilkscreenItem.locked`/`mirror` 字段与 `DEVICE → META.attributes.Footprint` 回退映射（准确加载 `SCREW1..4` M3 安装孔焊盘）；
  - 新增 `src/layout_polish/optimizers/silkscreen_grid.py`：实现 `SilkscreenObstacleMap` 统一 2D 空间哈希网格（单真相源共享给体检与求解），索引旋转焊盘、圆形过孔、板框多边形、固定 `STRING`/锁定丝印及器件本体包络；
  - 新增 `src/layout_polish/optimizers/silkscreen_candidates.py` 与 `src/layout_polish/optimizers/silkscreen_solver.py`：实现四层候选位生成（原位/原地 0°/90° 纠偏 → 器件四边及长边多站点 → 扩展同心环 → 细粒度局部扫描 + 可选可读字号自适应微缩兜底）、多目标评分（贴近器件、归属无歧义、避让本体、朝向一致、安全余量、已净位号最小扰动）与 MRV 贪心 + 确定性模拟退火（SA 单项/双项交换）+ 1-opt/2-opt 局部修复 + 残余冲突活网扩展，不可解或锁定图元优雅跳过并记录结构化原因；
  - 升级 `src/layout_polish/optimizers/silkscreen.py`、`optimizers/__init__.py` 与 `src/layout_polish/cli.py`：统一 `audit_silkscreen`（新增 `out_of_board`、独立 `STRING` 碰撞与 `total_conflicts`/`total_issues`）并实现 `optimize_silkscreen` 接入 `Epcb2Writer`（快照 + LF + `lceda-pro format validate` 零新增 ERROR 门禁）；新增 `layout-polish silkscreen` 一键重排子命令（支持 `--dry-run`、`--font-size-mil`、`--stroke-width-mil`、`--repack-all`、`--seed`、`--out` 等）；
  - 新增 `tests/test_silkscreen_optimizer.py`（10 项测试覆盖 2D 几何/圆角板框/旋转焊盘 SAT/9 种 `EAlign` 与镜像正反算/`DEVICE` 安装孔、构造高密度集群/全障碍物/锁定/极限小板与空板边界、3 套真实板写回与 CLI `silkscreen` 端到端闭环 + 实机无头 `open --headless` / `session close --destroy` 复验）；
  - **3 套真实工程实测结果（冲突与全量问题全部归零，下降 100%，零字号缩水，`format validate` 与无头打开全部通过）**：
    - `stm32f405_board`：冲突 `33 → 0`（压焊盘 `8→0`、压过孔 `21→0`、丝印互叠 `2→0`、出板框 `2→0`），非标准角 `2→0`，总问题 `35 → 0`，中位距器件 `5.0 mil`，`format_ok=True`（0 ERROR）；
    - `current_0_20ma_board`：冲突 `34 → 0`（压焊盘 `10→0`、压过孔 `17→0`、丝印互叠 `7→0`），非标准角 `11→0`，总问题 `45 → 0`，9 条独立 `STRING` 丝印完整无叠，`format_ok=True`（0 新增 ERROR，1 条存量悬空泪滴无回归）；
    - `usb_hub_board`（经 CLI `silkscreen`）：冲突 `28 → 0`（压焊盘 `4→0`、压过孔 `16→0`、丝印互叠 `6→0`、出板框 `2→0`），非标准角 `1→0`，总问题 `29 → 0`，`format_ok=True`（0 ERROR）。
- **验证状态**：`PYTHONPATH=src python -m unittest discover -s tests -v` **32/32 全部通过**（含实机 `JLCEDA Pro 4.1.123.e61f456f` 校验与 3 套真实板无头打开/销毁闭环）。
- **推荐下一会话开场**：
  > 「先看 `docs/PROGRESS.md` 和 `docs/architecture.md`，我们推进队列第 1 项（P0 · T2 & T4）：实现 `.esch2` 原理图网表解析并接入多厂商 LLM 语义层，完成排针/接口功能丝印自动生成写回与隐式命名隐藏差分对识别，补充真实工程与构造测试。」
