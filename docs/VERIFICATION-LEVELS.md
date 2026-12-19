# 验证等级注册表（Verification Levels L0–L4）

本表登记每个模块/功能**已被证据支撑到哪一级**，以及升到下一级需要什么。
它是 [CLAIMS.md](./CLAIMS.md)（逐条声称—证据对照）的模块级汇总：CLAIMS 管
「这句话能不能说」，本表管「这个模块验到了哪一步」。Finding 数据协议的
跨模块一致性（A/B/C/D 映射、去重、建议范围）见 [FINDING-COHERENCE.md](./FINDING-COHERENCE.md)。

## 等级定义

| 等级 | 含义 | 典型证据 |
| :--- | :--- | :--- |
| **L0** | 理论/接口：只有设计、接口或明确决定不做 | 设计文档、空接口、明确声明未实现 |
| **L1** | 单元测试：合成数据上行为正确 | 合成 fixture 的自动测试；无真实板数据 |
| **L2** | 离线样本测试：真实文件离线跑通，无人工真值对照 | 开源板文件离线审计、首跑钉数字、确定性复跑一致 |
| **L3** | 真实 EDA 工程文件：真实工程离线审计且有结构事实/个案真值核对 | 真板离线审计 + 人工核对的计数/角色/个案 |
| **L4** | 真实 EDA 环境操作：真机写回 + 独立复核 | GUI/CLI 实机轮次、写回后重读验证、回滚实测 |

## 读表规则（防误读）

- 等级是**证据上限**，不是准确率。任何一级都不产生 Precision/Recall；
  目前没有逐 finding 人工标注集，样本外准确率声称一律是编造（见 CLAIMS）。
- 同一模块对不同输入格式等级不同（如 M1 对 JLCEDA 工程与对 KiCad 文件），
  分行登记，不取高者冒充低者。
- 数字钉住（pin）只证明确定性与回归可见，不证明数字正确；无人工真值的
  计数是引擎输出，不是检出质量。
- 本项目所有几何/拓扑结论都是 2D 代理量，**不作电磁兼容、电气安全或
  信号完整性结论**；等级再高也不改变这一边界。
- 升一级必须有新证据入仓（测试、证据文件或实机记录），改表不算升级。

## 模块/功能等级表

| 模块/功能 | 等级 | 证据（测试/样本/提交） | 升到下一级需要 |
| :--- | :--- | :--- | :--- |
| M1 丝印审计+重排（JLCEDA） | **L4** | 真机 29→0（保存/撤销未确认）；样本 13/19/29→0；demo 断言 | 保存/撤销实机确认后可去掉括号注记 |
| M1 标脚（JLCEDA） | **L3** | 样本 62/62 人工核对；真机轮次以丝印为主 | 标脚写回真机轮次 + 独立重读 |
| M1 丝印（KiCad 输入） | **L0（不适用，D 类明示）** | KiCad 丝印未转换；28/28 语料板报 PARSER `SILKSCREEN_NOT_CONVERTED` D 类，M1=0 不等于无冲突 | 锚点/字体度量语义验证后真转换 + 样本对照 |
| M2 倒角检测 | L3 | 真板离线 + faulty-vs-fixed 对照板；29 板语料 M2 计数（L2 口径） | 铺铜重建后状态重读实机 |
| M2 倒角写回 | L2 | 离线写回测试；无实机写回记录 | 实机写回 + 重读 + 回滚 |
| M3 去耦拓扑审计（JLCEDA） | L3 | 林海/BSD 真板离线；阈值（5.0mm/3.0mm）为工程经验值 | 逐 finding 人工标注（FP/FN 分母） |
| M3/M4/M5 语义审计（KiCad 输入） | L2 | 29 板语料全管线离线审计（引擎 a8206e7，确定性复跑一致）；无逐条真值 | 语料中至少 1 板逐 finding 人工标注 |
| M3/M5 补地过孔写回 | L2 | 离线 + 执行令牌链；实机记录弱 | 实机写回 + 逐项后验 |
| M4 差分对审计（JLCEDA） | L3 | 样本 + 真板离线；协议阈值表为经验/协议常识，未逐项引规范条款 | 阈值逐项引规范 + 人工标注 |
| M5 回流/平面审计（JLCEDA） | L3 | BSD A/B 个案校准、林海配对板 DS 0 发现；连接器误分类 DCDC 为已知未修项 | 误分类修复 + 人工标注 |
| 多层解析 JLCEDA ≤4L | **L4** | 第 6 轮实机与离线逐项一致 | —（6/8L JLCEDA 真板另行登记） |
| 多层解析 KiCad 4/6/8L | L2 | 29 板语料 28/29 解析+全管线成功（zynqpcb 旧格式解析失败已标注）；层数与 manifest 逐板一致 | 人工核对的转换完整性真值（如逐对象对照） |
| KiCad ≤7 numeric-net 解析 | L2 | `(net <id>)` 按文件声明名解析（a8206e7）；19 块 numeric 板语义层打开，UNKNOWN 层 28/110→3/110；无声明/冲突 id 报 PARSER D 类不猜名 | 含未解析/冲突 id 的真实文件个案 |
| 层角色识别 4L（JLCEDA） | **L4** | 第 6 轮实机一致；人工标注覆盖机器推断、分歧结构化上报 | — |
| 层角色识别 6/8L | **L2** | 29 板语料角色串逐层记录（UNKNOWN 5/164 层保留不猜）；阈值在林海板+合成基准校准；无人工角色真值、无 JLCEDA 6/8L 真板 | 6L/8L 各 1 板人工角色真值 |
| 换层事件检测 | L3（JLCEDA 4L）/ L2（KiCad 6/8L） | 林海 85 事件实测依据；语料换层事件逐板记录；连接判定只认端点重合 | 6/8L 人工事件真值 |
| 盲孔（blind via）跨度 | L2（KiCad 声明跨度）/ L1（JLCEDA） | 语料 231 个 blind via 按文件 `declared_layers` 判跨度；JLCEDA 无真实盲孔实例，跨度诚实报 unknown | JLCEDA 含盲孔真板实机核对 |
| 埋孔（buried via）跨度 | **L1** | 仅合成用例（declared_layers）；语料 0 个 buried 实例 | 真实文件实例（任一格式） |
| M6c 缝合规则 | **L2** | 已接入检查链：多层 `audit` 的 `M6_multilayer.stitching`（含 `reason_counts` 证据分解）、`findings --include-m6` 的 `STITCHING_*` Finding（B→REVIEW、C→UNKNOWN、不可自动修复）、Studio M6 投影与跨模块关联；合成构造 + 林海真板 86 事件 B（共享退化面）+ 语料 verdict 计数；无人工真值，B/C 不是误报率 | 6/8L 人工角色真值 + 板文件在场复跑重钉 B/C 分界 |
| 原理图 S1–S5/S7 | L3 | 林海 482 次比对 0 不一致；BSD 真实检出 U7；无配对原理图板有伪影风险（已知未决） | 伪影二选一落地 + 更多真板 |
| BOM 门禁 G1–G7 | L2 | 样本派生 BOM/CPL（标注 derived/synthetic）+ 损坏变体（缺件/重复位号/位号不一致/封装不符/CPL 出板框/旋转 180° 与非正交/缺 BOM/缺 CPL/空 CPL）判定测试；缺数据判 UNMEASURED、自洽永不 PASS；无真实工厂 BOM/CPL 独立验证 | 一份真实外部 BOM/CPL 独立验证 |
| 约束单引擎（出处/冲突） | L3 | 真板 DS 链路真跑 + 1 真实 WARN；随仓仅 3 张 | 约束单覆盖扩至常用器件并经人工复核 |
| onsite 约束单管线 | L2 | 离线管线 + 诚实 not_found；提取靠 agent SOP 非确定性解析 | 提取结果人工复核闭环记录 |
| ECO Diff（op-log 视图） | L2 | diff_view 24 测试 + ECO closure 测试（磁盘 applied_actions 渲染、provenance 链接快照/写回哈希、未选不变性、回滚/STATE_UNKNOWN）；preview/apply 内嵌；未真机 | 真机修复流程中呈现并核对 |
| 跨版本语义 diff | **L0（明确不做）** | 设计决定：不复制状态匹配语义 diff 算法 | 不适用（决定变更需重新登记） |
| 选择性修复（磁盘路径） | **L4** | 第 5 轮隔离板 + Batch A 实机隔离副本；只修选中、未选中零改动 | — |
| Live Canvas 事务/回滚/冻结 | L4（单批次） | 第 4 轮真机；多批次/双队列未验 | 多批次失败回滚实机 |
| Studio↔插件 apply | L4（隔离板，旧 .eext） | 33/33 APPLIED_VERIFIED（2026-12-10）；新版需重导入复测 | 新版 .eext 重导入复测 |
| Live Sync 只读队列 | L1 | 7 个测试证无写旁路；未实机 | 实机推送→状态→重抓一圈 |
| 执行令牌/审计日志 | L3 | Batch A 实机隔离副本（磁盘路径）；GUI 确认框未验 | GUI 确认/拒绝实机 |
| 原生 DRC gate | **L1** | 离线降级路径；pending-live（无 lceda-pro 环境实测） | 实机 DRC 前后比对一圈 |
| 插件 D 类可见性/GUI 确认 | L1 | 离线设计完成；GUI 未验 | GUI 实机核对 |
| 前端三副本同步 | L2 | 哈希清单 + freshness 检查；结构重复未消除 | 单一源 + 构建分发 |
| MCP 21 工具 / CLI | L2 | 自动测试 + 文档计数校验；多模型仅 2 家实测 | 更多模型实测记录 |
| SMT 建议 + 装配图 | L1–L2 | 样本估算 + 自动测试；无真板验证记录 | 真板装配核对 |
| 叠层模板自动比对 | **L0 未实现** | 只解析工程内叠层；模板代码仅逐字记录 | 实现后按 L1 起登记 |
| FP/FN 分类合成测试（M1–M5） | L1 | `tests/test_fp_fn_taxonomy.py` 合成标注用例（正常/确定错误/边界/合法特殊意图/缺数据/不可判定）；合成真值非真实板真值 | 真实板逐 finding 标注集（见下） |
| 29 板语料回归 pins | L2 | `tests/corpus_pins_v2.json` 钉 a8206e7 逐板 headline（findings 按类、UNKNOWN 层数）；opt-in 复跑比对，缺缓存诚实 skip | 语料扩板或人工真值标注后更新 pins 并记录 delta 原因 |

## ECO Diff 范围（三种 diff 不得混称）

| 类型 | 状态 | 说明 |
| :--- | :--- | :--- |
| op-log / provenance diff（本次修复操作日志渲染） | 已实现，L2 | `diff_view.py`：live 路径渲染 canvas_ops，磁盘选择性修复渲染 applied_actions；before/after 取自操作记录自身字段，归属只按记录内键精确匹配；FAILED/BLOCKED/SKIPPED 零条目保留状态；payload 自声明覆盖边界（`coverage.inferred=false`），provenance 链接板指纹、快照路径与写回前后 SHA-256 |
| before/after 状态 diff（修复前后板状态对比） | 部分，无独立产品面 | preview/apply 的几何 diff_meta + 逐项后验独立重读（重跑检查器、未选 finding 消失检测）存在；没有独立的「状态 diff 视图」，不得把 op-log 视图称作状态对比 |
| 跨版本语义 diff（两版工程对象匹配推断变更） | **L0（明确不做）** | 设计决定：不复制 eprj3-lens 式状态匹配语义 diff 算法；ECO Diff 不覆盖 EDA 内手工改动或其他会话改动，重新审计才能看到 |


## 尚未建立的证据（结构性空白）

- **逐 finding 人工标注集不存在**：所有模块的 Precision/Recall 不可测；
  FP/FN 分类合成测试（L1）只证明分类语义在构造案例上成立，不证明真实板
  检出质量。
- **6/8 层人工角色真值不存在**：层角色阈值为单一样本族校准，泛化未证；
  语料 UNKNOWN 率低（5/164）只说明规则覆盖了这些板，不说明角色正确。
- **真实工厂 BOM/CPL 样本不存在**：BOM 门禁证据全部来自样本派生
  （derived/synthetic）BOM/CPL 与损坏变体，证明判定纪律而非真实
  工厂文件格式/命名习惯的兼容性；CPL 极性只以旋转角与 PCB 放置角
  比对（180° 翻转可检出），无 pin-1/极性标记语义核对。升 L3 需要
  一份真实外部 BOM/CPL（工厂导出）独立验证记录。
- **GUI/实机最后一公里**：11 项 pending-live + DRC gate + 插件 D 类可见性
  未验前，GUI 链不得声称 L4。

## 全入口工程验证能力矩阵

本表对齐 CLI、MCP Server、Studio (Bridge) 与插件 / Live Canvas 四类产品入口的**真实当前状态与验证边界**；未实机验证项如实标为 pending-live 或 L1/L2，绝不以单元测试或离线 Mock 替代实机结论。

| 能力 / 模块 | CLI | MCP | Studio (Bridge) | 插件 / Live Canvas | 证据等级 (L0–L4) | 真机验证情况 | 本地写回后重读 | DRC 门禁支持 | 差异说明 / 待补项 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| M1 丝印审计与重排（JLCEDA） | 支持（`audit` / `silkscreen`） | 支持（`audit_pcb` / `optimize_silkscreen`） | 支持（`/api/studio/preview` / `apply`） | 支持（`liveApplyCanvasOps`） | **L4** | 真机 29→0（保存/撤销待确认）；Live 单命令组已实机 | 写回后重读 + `format validate` | 仅 CLI 支持 `--verify-drc`（L1 mock，pending-live） | CLI 默认 `dry_run=False`；MCP 默认 `dry_run=True`；Studio/插件先预演发牌 |
| M1 排针标脚（JLCEDA） | 支持（`pin-labels`） | 支持（`generate_pin_labels`） | 支持（preview/apply） | 支持（`create_strings`） | **L3** | 样本 62/62 人工核对；实机轮次以丝印为主 | 写回后重读 + `format validate` | 仅 CLI 支持 `--verify-drc`（L1 mock，pending-live） | 写回真机轮次 + 独立重读待补 |
| M1 丝印（KiCad 输入） | 只读报 D 类 | 只读报 D 类 | 只读加载示例板（报 D 类） | 不适用（仅 JLCEDA 画布） | **L0（不适用，D 类明示）** | 不适用 | 不适用（只读） | 不支持 | 28/28 语料报 PARSER `SILKSCREEN_NOT_CONVERTED`，M1=0 不等于无冲突 |
| M2 倒角检测与安全 45° 倒角 | 支持（`audit` / `chamfer`） | 支持（`audit_pcb` / `chamfer_tracks`） | 支持（preview/apply + 铺铜重建提示） | 支持（`create_lines` / `delete_lines` + 可选重铺铜） | L3 检测 / L2 写回 | 真实工程离线 + Live 单组实机；无磁盘倒角实机回滚记录 | 写回后重读 + `format validate` | 仅 CLI 支持 `--verify-drc`（L1 mock，pending-live） | 铺铜重建后实机状态重读待补 |
| M3/M5 补地过孔（`gnd-vias`） | 支持（`gnd-vias`） | 支持（`add_ground_vias`） | 支持（preview/apply） | **显式拒绝**（`create_vias` 拦截，LC-01） | L3 检测 / L2 写回 | 离线 3 板 far-via 归零；`pcb_PrimitiveVia.create` 未核实 | 写回后重读 + `format validate` | 仅 CLI 支持 `--verify-drc`（L1 mock，pending-live） | 插件实时建孔前须先走 `lceda-pro doc api` 核实签名 |
| M4 差分对与 M5 地平面回流审计 | 支持（`audit` / `findings`） | 支持（`audit_pcb` / `list_findings`） | 支持（`studio_geometry` 只读 + 跨模块聚合） | 仅跳点定位 + 显示 | L3（JLCEDA）/ L2（KiCad） | 真板离线校准与对比；仅 2D 几何代理量，不作 SI/EMC 结论 | 不适用（只读） | 不适用（只读） | Batch 1 补齐 Studio 侧跨模块证据关联接线 |
| M6 多层叠层角色 / 换层 / 缝合分析 | 支持（`audit` / `findings --include-m6`） | 支持（`audit_pcb` / `list_findings(include_m6)`） | 支持（`studio_geometry` 含 M6 投影） | **显式未知**（`LIVE_MULTILAYER_UNKNOWN` E12） | **L4**（4L 角色）/ L2（6/8L 语料）/ L1（M6c 缝合） | 4L 第 6 轮实机一致；6/8L 无人工真值 | 不适用（只读） | 不适用（只读） | 盲/埋孔与 6/8L 人工角色真值待补；Batch 1 补齐 Studio M6 投影 |
| 选择性修复（`selective-fix`） | 支持（`selective-fix`） | 支持（`run_selective_fix`） | 支持（`/api/studio/selective-fix` / `preview` / `apply`） | 通过 mailbox + `liveApplyCanvasOps` 单批次 | **L4**（磁盘）/ L4（Live 单批） | 第 5 轮 + Batch A 隔离板实机；多批次与持久化一致待强化 | 逐项独立重读验证 + 未选不变性断言 | 尚未接入 `--verify-drc` | 跨入口 `expected_fingerprint`、持久化 nonce 防重放、统一 8 态与 `STATE_UNKNOWN` 对账待 Batch 2 统一补齐 |
| 原理图 / BOM / 投板检查 | 支持（`schematic-check` / `bom-gate` / `tapeout-check`） | 支持（同名 3 工具 + `list_findings(include_cross_doc)`） | 通过 `list_findings(include_cross_doc)` 与 `cross_module` 消费 | 未暴露独立入口 | L3（SCH）/ L2（BOM） | 林海 482 次比对 / BSD U7 检出；无真实工厂 BOM/CPL | 不适用（只读） | 不适用（只读） | Studio/Bridge 未单独挂 `schematic-check` / `bom-gate` 按钮 |
| 跨模块工程证据关联（EvidenceCorrelation） | 支持（`audit --aggregate` / `findings --aggregate`） | 支持（`audit_pcb` / `list_findings(aggregate=True)`） | 支持（`studio_geometry` `cross_module`） | 未暴露独立视图 | L1–L2（规则合成与真板离线关联） | 离线 3 板与 4L 基准板验证；LLM 候选强制降级上限 `POTENTIAL` | 不适用（只读） | 不适用（只读） | Batch 1 新增 7 类关系与 4 级可信度；永不提升修复权限 |
| ECO Diff（`diff_view`） | 未输出独立 diff 视图 | 未输出独立 diff 视图 | 内嵌（`preview` / `apply` / `/api/studio/diff`） | 未展示 | L2（op-log）/ **L0**（跨版本语义 diff 不做） | 24 测试 + ECO closure 测试；未在真机修复流中人工核对 | 链接写回前后 SHA-256 与板指纹 | 不适用 | 仅 Studio 侧消费，CLI/MCP 返回结构尚未附带 `diff_view` |
| Live Sync 只读队列与 Studio 快照恢复 | — | — | Live Sync L1 只读队列；快照恢复（`/api/studio/snapshots/restore`） | 2s 轮询只读 Sync + mailbox | L1（Live Sync）/ L2（快照恢复） | Live Sync 未实机；Studio 快照恢复仅离线测试 | 恢复后重读 + `format validate` | 不支持 | 快照恢复缺跨进程 `WriteLease`（待 Batch 2 补齐） |

## 跨入口验证能力差异清单

1. **原生 DRC 门禁覆盖不均**：当前 `--verify-drc` 仅接入 CLI 的 4 项批量写回（`silkscreen` / `pin-labels` / `chamfer` / `gnd-vias`，且当前仅 L1 离线降级/mock，pending-live）；`selective-fix`、MCP 与 Studio 均未挂载原生 DRC 门禁。
2. **多入口写回参数与防重放差异**：CLI 默认 `dry_run=False`（强制令牌），MCP 默认 `dry_run=True`；`studio_apply` 的令牌防重放 nonce 仅存进程内存，尚不跨 CLI/MCP 共享；`studio_restore_snapshot` 写盘前尚未申请跨进程 `WriteLease`（纳入 Batch 2 统一收敛）。
3. **多层与跨文档能力暴露差异**：Batch 1 已补齐 Studio `studio_geometry` 缺失 `include_m6=True` 与 `aggregate=True` 的接线；但插件 Live Canvas 因缺少本地叠层/铺铜完整上下文，仍显式上报 `LIVE_MULTILAYER_UNKNOWN` (E12) 并拒绝 `create_vias` (LC-01)。
4. **ECO Diff 可见性差异**：`diff_view.py`（op-log 视图，L2）目前仅在 Studio `preview`/`apply`/`/api/studio/diff` 内嵌，CLI 与 MCP 未单独输出；跨版本语义 diff 为 L0（明确不做）。
5. **不降标与诚实边界**：上表所有 L0–L4 等级均受本文档「读表规则」约束——**不构成准确率或电性/SI/EMC 签核**；Mock 测试不得包装为真机验证。
