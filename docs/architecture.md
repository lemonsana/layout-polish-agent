# 系统架构与技术决策（Architecture & ADRs）

本文档是 **LayoutPolish Agent** 的静态架构真相源，描述模块边界、核心数据流、内部模型契约以及关键架构决策记录（ADR）。

---

## 1. 系统整体架构与数据流

```mermaid
flowchart TD
    IN1["本地 .eprj3 目录 (.esch2 + .epcb2)"] --> P["parser/eprj3_loader.py"]
    IN2["云端导出 .epro2 归档"] --> UN["parser/epro2_unpacker.py"] --> IN1

    P --> M["统一内存模型: Eprj3Project / PcbModel"]

    M --> C2["checkers/right_angle.py (M2)"]
    M --> C3["checkers/decoupling.py (M3)"]
    M --> C4["checkers/diff_pair.py (M4)"]
    M --> C5["checkers/ground_plane.py (M5)"]
    M --> O1["optimizers/silkscreen.py (M1)"]

    M --> AG["agent/llm_client.py (多厂商 LLM 语义层)"]
    AG -->|"隐式差分对 / 功能域标注"| C4
    AG -->|"模拟/数字/功率域标注"| C5
    AG -->|"排针/接口功能丝印与排版策略"| O1

    O1 -->|"快照备份 + 写回 .epcb2"| WB["写回与门禁校验"]
    C2 -->|"安全 45° 自动倒角写回"| WB
    WB --> CLI["bridge/lceda_cli.py (format validate + open)"]
    CLI --> RPT["JSON / HTML / SVG 前后对比诊断报告"]
```

---

## 2. 模块边界与核心数据契约

### 2.1 `parser/`（格式与内存模型）
- `epro2_unpacker.py`：将 `.epro2` zip 中的 `.epru` 按 `DOCHEAD` 拆分为符合官方 `easyeda-eprj3-format` 规范的目录结构（`<name>.eprj3`、`sch/`、`pcb/`、`panel/`），按官方 `TYAxisDirection` 表仅对原理图族执行 Y 轴翻转，并在 `sanitize=True` 时清除用户信息与个人标题文本。
- `eprj3_loader.py`：合并多 `DOCHEAD` 增量日志（同 `(type, id)` 取最大 `ticket`，空内层视为删除），将封装内 `PAD` 局部坐标经镜像（底层）与旋转平移还原为世界坐标 `PadWorld`（含旋转角 `angle` 与 `DEVICE → FOOTPRINT` 安装孔回退解析），解析独立 `STRING` 丝印图元及走线/丝印 `locked`/`mirror` 状态，并提供 9 种 `EAlign` 锚点与包围盒正反算。
- `epcb2_writer.py`：通用 `.epcb2` 增量安全写回器（`Epcb2Writer`），原样保留非 PCB 块与未修改记录（最小化 Diff、强制 LF 换行），维护单调递增 `ticket` / `firstTicket` 与唯一 16 位 hex ID，支持可选 `TEARDROP` 级联墓碑删除、写前字节级快照备份、原子写盘、`lceda-pro format validate` 零新增 ERROR 门禁（自动对比快照基线兼容旧工程历史告警）与校验失败自动回滚。
- **核心实体**：`Eprj3Project` → `PcbModel`（`components: dict[str, ComponentItem]`、`tracks: list[TrackSegment]`、`vias: list[ViaItem]`、`pours: list[CopperPour]`、`silkscreen_texts: list[SilkscreenText]`、`nets: list[str]`、`board_outline`、`layers`）。

### 2.2 `checkers/`（确定性只读体检层）
- **输入**：`PcbModel`（及可选的原理图/AI 语义标签）。
- **原则**：只读无副作用、零幻觉数学/图论计算、每条告警带精确坐标或器件/网络标识。
- **模块清单**：
  - `right_angle.py`（M2）：同层同网络线段端点拼接成图，向量点积识别锐角（`< 82°`）与非 T 型分支直角（`82°..95°`）。
  - `power_graph.py` & `decoupling.py`（M3）：构建电源网络精确切分铜线图（在焊盘/过孔/T 节点/交叉点处切分导线并桥接同网络铺铜），经三级物理电源源头识别（电源平面、两轮稳压/电感/接口递推、结构回退）与阻断 BFS 检测空间过远（`TOO_FAR`）、缺电容（`MISSING_CAP`）、未布线（`UNROUTED`）、先芯片后电容（`REVERSED_ORDER`）、多电容串联（`DAISY_CHAIN`）及 SMD 电容 GND 焊盘到最近同网络地过孔距离（`GND_VIA_TOO_FAR`/`MISSING_GND_VIA`）。
  - `diff_pair.py`（M4）：规则 + LLM 识别差分对，精确汇总同网络走线段物理长度（`mil → mm`）并计算长度差（Skew）。
  - `ground_plane.py`（M5）：分类 `AGND`/`DGND`/`PGND`/`PE`/`GND`，检查多地单点汇接桥接器件、参考层铺铜，及（待补）DCDC/LDO 等常见电源模块地回流平面完整性（下方 GND 覆盖率、跨分割走线、输入/输出/芯片地回流连通）与跨地分割缝的 2D 多边形几何检查。

### 2.3 `optimizers/`（写回式版图优化层）
- `geometry2d.py`：纯 Python 标准库精确 2D 欧氏几何原语（点到线段、线段到线段/交点、线段到旋转矩形焊盘距离、旋转焊盘 SAT 碰撞、圆形过孔碰撞、EasyEDA 圆角矩形/圆形/多边形 `POUR` 与 `BOARD_OUTLINE` 解码、盒内含多边形检测与面积计算），供 M1/M2/M3/M5 复用。
- `chamfer.py`（M2）：安全 45° 自动倒角写回引擎（`chamfer_pcb`），内置拓扑安全守卫（跳过焊盘/过孔锚点、多分支 T 节点、非分割 T 节点、锁定走线、短线段）、精确 2D 异网铜皮（走线/焊盘/过孔）间距预检与自适应切边尺寸回退，经 `Epcb2Writer` 安全写回并输出真实落盘前后对比。
- `silkscreen_grid.py` / `silkscreen_candidates.py` / `silkscreen_solver.py` / `silkscreen.py`（M1）：共享单真相源 2D 空间哈希障碍物网格（旋转焊盘、圆形过孔、带圆角/多边形板框、独立 `STRING` 与锁定丝印、器件本体包络）+ 四层候选位多目标评分 + MRV 贪心/模拟退火（SA）/1-opt & 2-opt 局部搜索求解器，统一 0°/90° 朝向与嘉立创可读字高线宽规范，经 `Epcb2Writer` 安全写回并输出落盘前后量化对比。

### 2.4 `bridge/`（嘉立创 CLI 桥接层）
- `lceda_cli.py`：封装 `lceda-pro`（自动发现 PATH 与常见安装路径），统一通过 Python `subprocess.run` 规避 PowerShell 5.1 对 GUI 子系统 stdout 丢弃及 JSON 引号剥离问题。

### 2.5 `agent/`（多厂商大模型语义层与指令路由）
- `llm_client.py`：基于 Python 标准库 `urllib` 的 OpenAI-Compatible 客户端，预置多家国内外厂商及本地 Ollama 端点，API Key 仅从环境变量读取。
- `intent.py` & `summarize.py`：侧边栏指令路由器（斜杠命令 `/audit` / `/silkscreen` / `/chamfer` / `/validate` / `/doctor`、规则引擎离线关键词路由、可选多厂商 LLM 意图路由与确定性中文摘要生成）。

### 2.6 `server/` & `extensions/lceda-sidebar/`（侧边栏本地桥接服务与 EDA 扩展）
- `services.py`：CLI 与侧边栏共用的高层服务编排层，保证 CLI 与 UI 输出完全同源。
- `server/app.py`：纯标准库 `ThreadingHTTPServer` 本地桥接服务（默认仅绑定 `127.0.0.1:8765`，内置 `Host` 防 DNS Rebinding 与 JLCEDA/本地 Origin CORS 守卫、写回互斥锁），提供 `/api/health`、`/api/commands`、`/api/models`、`/api/projects`、`/api/projects/add`、`/api/chat`、`/api/run` 及静态预览页面。
- `server/static/`：Claudian 风格深色/浅色侧边栏前端（`index.html` / `style.css` / `renderers.js` / `app.js`），自动适配 `eda.sys_ClientUrl.request` 与浏览器 `fetch`，支持多标签会话、`/` 与 `@` 自动补全、结构化 M1–M5 诊断卡片、默认 `dry-run` 预览 + 确认写回与 `YOLO` 开关。
- `extensions/lceda-sidebar/` & `server/extension_pack.py` & `server/autostart.py` & `server/desktop_dock.py`：提供两种侧边栏形态：① 嘉立创 EDA 专业版内置扩展（`onStartupFinished: true`、`Alt+Shift+L`、自动收起原生右面板并贴右满高停靠、支持 `eda.sys_ClientUrl` 分块 `POST` 与本地 `.env` Key 配置）；② Windows 桌面无缝并排分栏模式（`layout-polish dock` / `install-dock-shortcut`，基于 Edge `--app` 无边框应用窗口与 `DWMWA_EXTENDED_FRAME_BOUNDS` 阴影补偿，实现 100% 不遮挡 PCB 画布的左右无缝分屏与最小化自动联动还原）；配套纯标准库 `.eext` 打包器与 UTF-16 无黑框静默自启。

---

## 3. 架构决策记录（ADR）

### ADR-001：确定性几何/图论引擎与大模型语义层严格解耦
- **背景**：纯聊天式大模型审查原理图/PCB 容易产生坐标幻觉、漏检与无法量化的弊端。
- **决策**：所有数值测量（碰撞数、拐角角度、物理线长差、距离、多边形覆盖率）均由确定性 Python 引擎计算；LLM 仅负责语义识别（隐藏差分引脚、接口功能名、模拟/数字/功率功能域）、自然语言策略解析和整改建议生成。
- **收益**：测试 100% 可复现、离线无 Key 时确定性体检仍可运行，且易于对多厂商大模型做客观横评。

### ADR-002：核心运行与测试坚持零强制第三方依赖
- **背景**：评审复现与开源社区试用往往卡在复杂的环境安装与二进制包编译上。
- **决策**：核心解析、CLI 桥接、基础 4+1 体检与 `tests/` 自动化测试（`unittest`）仅使用 Python 3.10+ 标准库；高阶多边形几何（`shapely`）等作为可选加速依赖或按需引入。
- **收益**：克隆仓库后 0 依赖 1 秒即可跑通全部核心测试与真实板子体检。

### ADR-003：内置 `.epro2 → .eprj3` 规范解包与隐私自动脱敏
- **背景**：嘉立创 EDA 桌面端在 `ONLINE` 模式下不支持直接导出离线 `.eprj3` 文件夹，绝大多数用户的历史板子在云端且默认导出为 `.epro2`。
- **决策**：依据官方 `easyeda-eprj3-format` 与 `TYAxisDirection` 规范实现原生解包器，并默认清除 `DOCHEAD.user` 与个人标题信息；原始 `.epro2` 纳入 `.gitignore`。
- **收益**：无缝兼容在线云端与本地 `.eprj3` 两种用户工作流，同时确保公开仓库零隐私泄露。

### ADR-004：所有 `.eprj3` 写回必须受「快照 + 碰撞预检 + `format validate`」三重门禁保护
- **背景**：直接修改文本日志流一旦产生字段缺失或跨引用悬空，可能导致编辑器无法加载或静默丢图元。
- **决策**：统一要求写回前落盘快照备份、强制 LF 换行（配合 `.gitattributes`）、修改后自动执行 `lceda-pro format validate`，不通过即回滚。
- **收益**：保障用户工程零损坏，满足高可靠性工程验收标准。

### ADR-005：`.epcb2` 原地 `ticket` 更新与“绝不断网”的保守倒角边界
- **背景**：实测真实 `.epcb2` 工程发现两点关键事实：① 大量 `TEARDROP.refs` 强引用 `LINE` 的图元 `id`，若倒角采用“删旧线+建新线”会制造大量悬空引用；② 真实板子中超过 85% 的 90° 交点位于焊盘中心或过孔中心，盲目斜切会造成直接开路。
- **决策**：① `Epcb2Writer` 对已有图元执行原地更新（保留原 `id` 与 `firstTicket`，递增 `ticket` 与 `DOCHEAD`），仅对新增斜切段分配新 16 位 hex `id`；当历史云端工程本身存在少量存量 `ERROR` 时，与写前快照校验结果做差集比对，确保零新增 `ERROR`。② M2 倒角严格仅对自由空间 2 度拐点生效，任何位于焊盘/过孔上、多分支 T 节点、锁定走线或异网间距不满足安全门槛的拐点一律优雅跳过并记录结构化原因。
- **收益**：在真实硬件工程上零开路、零短路、零悬空泪滴引用，且保持最小 Git Diff。

### ADR-006：M3 精确切分铜线图与三级物理电源源头识别
- **背景**：若直接以 `LINE`/`PAD` 图元邻接建图，连续穿过焊盘的导线或汇聚在焊盘内的两条导线会让 BFS 直接跨过焊盘，导致无法判定“先过电容还是先过芯片”；同时真实板卡存在多级电源（USB 接口 → 理想二极管/LDO/Buck 电感 → 负载芯片，或 4 层板内层电源平面）与混合功能芯片（如双电源电流检测芯片），简单静态规则易误判电源方向或将 LDO 输出脚误当负载脚。
- **决策**：① `power_graph.py` 在每条导线所有接触到的同网络焊盘、过孔、T 节点与交叉点处做参数化切分，并将焊盘内部端点收敛至唯一 `PAD` 节点，同时用 `point_in_pour` 桥接同网络铺铜；② 采用三级物理电源源头识别（Tier-1 内层/大面积电源平面 → Tier-2 基于外部接口与纯功率器件的电压/上游两轮递推，区分 Buck 输出电感与 Boost 输入电感，排除含通用信号脚的监测/混合芯片 → Tier-3 按连通分量回退至非 IC 馈电焊盘、电源过孔或最宽主干端点，并支持 `power_source_hints`），并将识别出的稳压器输出脚从负载 IC 引脚检查中排除；③ 以阻断 BFS（割点屏蔽与独立馈电判定）结合物理铜长最短路同时识别 `REVERSED_ORDER` 与 `DAISY_CHAIN`，避免对并联星型和 4 层独立电源过孔产生误报。
- **收益**：无需原理图即可在 3 套真实板卡上 100% 准确还原全部电源轨方向，精准检出真实硬件工程中的顺序反、多电容串联及远距 GND 过孔问题，且对构造故障与边界用例完全确定可复现。

### ADR-007：M1 丝印单真相源 2D 障碍物网格与两阶段候选位 + SA/局部搜索求解
- **背景**：早期丝印审计未考虑焊盘旋转角、`DEVICE → FOOTPRINT` 间接引用的安装孔（如 `SCREW1..4` 的 M3 孔）、EasyEDA `TPcbSinglePolygon` 矩形 `['R', x, y, w, h, rot, cornerRadius]` 的圆角板框以及板面独立 `STRING` 丝印；若审计与求解采用两套碰撞口径，容易出现“求解认为无冲突但落盘复审仍报冲突”或挪位压住安装孔/越过圆角板边的问题。
- **决策**：① 严格按官方 `lceda-pro doc format` 核实并修正 `'R'` 槽位（`sub[5]=rot`, `sub[6]=cornerRadius`）与 9 种 `EAlign` + `mirror` 锚点映射，在 `eprj3_loader.py` 补齐 `DEVICE → FOOTPRINT` 回退解析与 `STRING` 丝印加载；② `audit_silkscreen` 与 `optimize_silkscreen` 共享同一 `SilkscreenObstacleMap`（旋转焊盘 SAT + 圆形过孔 + 圆角/多边形板框内含 + 固定丝印），保证求解结果与落盘重载审计 100% 一致；③ 采用“静态硬可行过滤 + 多目标候选位评分（贴近所属器件、归属无歧义、避让本体、0°/90° 朝向与字高/线宽规范、已净位号最小扰动）→ MRV 贪心 + 确定性 SA（单项/双项交换）+ 1-opt/2-opt 局部修复 + 残余冲突活网扩展”的求解架构，且仅对完全无硬碰撞的解经 `Epcb2Writer` 原地更新 `ATTR`（保留 `groupID` 等原字段），不可解或锁定图元优雅跳过。
- **收益**：在全部 3 套真实板卡上实现丝印冲突 100% 归零（零字号缩水、中位距器件 `5.0 mil`、求解耗时 ~1s），写回全部通过 `lceda-pro format validate` 零新增 ERROR 门禁与无头打开复验。

### ADR-008：嘉立创 EDA 侧边栏采用「原生 IFrame 扩展 + 本机标准库 HTTP 桥接 + 单文件内联」架构
- **背景**：嘉立创 EDA 专业版扩展运行在受限沙箱中（禁止原生 `fetch()`，需经 `eda.sys_ClientUrl.request` 通信；右侧系统面板标签枚举 `ESYS_RightPanelTab` 为固定枚举，不支持第三方注入，而 `eda.sys_IFrame.openIFrame/modifyIFrame/hideIFrame/showIFrame` 支持按视口尺寸精确停靠在右侧）；同时项目需保持零 Node.js / 零第三方 Python 依赖约束（ADR-002）。
- **决策**：① 通过标准 `extension.json`（`headerMenus` 注册于 `home`/`sch`/`pcb`）与 `edaEsbuildExportName` IIFE 入口，结合 `eda.sys_Window.getViewportSize()` 将侧边栏精确停靠在编辑器右侧，并用 `hideIFrame`/`showIFrame` 切换显隐以保留多标签会话状态；② 后端由 `layout-polish serve` 提供纯标准库 `127.0.0.1` HTTP 桥接（严格校验 `Host` 与 JLCEDA/本地 `Origin` 防止跨站驱动写盘），前端自动优先走 `eda.sys_ClientUrl.request` 并回退 `fetch`，实现 EDA 侧边栏与独立浏览器预览共用一套代码；③ 写回类操作默认走 `dry_run=True` 预览 +「确认写回」二次确认，打开 `YOLO` 开关后直接写回（依然强制走 ADR-004 快照 + `format validate` 门禁）；④ `layout-polish build-extension` 用纯 Python `zipfile` 将静态资源内联进 `iframe/index.html` 生成标准 `.eext` 扩展包。
- **收益**：无需 Node.js 工具链即可一键产出 `.eext` 扩展包，既在嘉立创 EDA 内部无缝唤出侧边栏，也可在浏览器单独打开调试，且所有检测数值与 CLI 100% 一致。
