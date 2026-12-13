# 系统架构与技术决策（Architecture & ADRs）

本文档是 **LayoutPolish Agent** 的静态架构真相源，描述模块边界、核心数据流、内部模型契约以及关键架构决策记录（ADR）。

> 基线：2026-12-11 可靠性审计 Batch E 收口。计数类事实以代码为唯一事实源（MCP 工具数 `mcp_server.TOOL_DEFINITIONS`、模型预设 `llm_client.DEFAULT_VENDOR_PRESETS` 共 10 家、兼容矩阵 `bridge/lceda_cli.py`），`scripts/check_docs.py` 在 CI 中校验本文与 README/ACCEPTANCE 不漂移；声称证据等级见 [CLAIMS.md](./CLAIMS.md)。

---

## 1. 系统整体架构与数据流

```mermaid
flowchart TD
    IN1["本地 .eprj3 目录 (.esch2 + .epcb2)"] --> P["parser/eprj3_loader.py + parser/esch2_loader.py"]
    IN2["云端导出 .epro2 归档"] --> UN["parser/epro2_unpacker.py"] --> IN1

    P --> M["统一内存模型: Eprj3Project / PcbModel + SchematicModel"]

    M --> C2["checkers/right_angle.py (M2)"]
    M --> C3["checkers/decoupling.py (M3)"]
    M --> C4["checkers/diff_pair.py (M4)"]
    M --> C5["checkers/ground_plane.py (M5)"]
    M --> O1["optimizers/silkscreen.py + optimizers/pin_labels.py (M1)"]

    M --> AG["agent/llm_client.py + semantic.py + pin_semantics.py + domain_semantics.py (AI 语义增强层)"]
    AG -->|"隐式差分对 / 运放模拟对去误报"| C4
    AG -->|"DCDC/LDO 与模拟/功率域标注"| C5
    AG -->|"排针/接口功能丝印提炼"| O1

    O1 -->|"快照备份 + 写回 .epcb2"| WB["写回与门禁校验"]
    C2 -->|"安全 45° 自动倒角写回"| WB
    WB --> CLI["bridge/lceda_cli.py (format validate + open)"]
    CLI --> RPT["report/ (独立 SVG/HTML 红线与前后对比报告)"]
    SRV["server/app.py + live_snapshot.py + lifecycle.py (按需轻量本地桥接)"] <-->|"JSON / HTTP + Token (127.0.0.1:8765)"| EXT["extensions/layout-polish-eext/ (画布直连 Live Canvas + 浮动 Claudian 弹窗)"]
    SRV <-->|"HTTP /studio + /api/studio/* + pywebview"| STU["studio/ & studio/launcher.py (独立桌面工作台 Studio MVP)"]
    EXT <-->|"eda.sys_FileManager / pcb_Document / pcb_Primitive*"| CANVAS["嘉立创 EDA 实时 PCB 画布 (云端/本地通用 · Ctrl+Z 撤销)"]
    SRV --> AG
    SRV --> O1
    SRV --> C2
    SRV --> RPT
```

---

## 2. 模块边界与核心数据契约

### 2.1 `parser/`（格式与内存模型）
- `epro2_unpacker.py`：将 `.epro2` zip 中的 `.epru` 按 `DOCHEAD` 拆分为符合官方 `easyeda-eprj3-format` 规范的目录结构（`<name>.eprj3`、`sch/`、`pcb/`、`panel/`），按官方 `TYAxisDirection` 表仅对原理图族执行 Y 轴翻转，并在 `sanitize=True` 时清除用户信息与个人标题文本。
- `eprj3_loader.py`：合并多 `DOCHEAD` 增量日志（同 `(type, id)` 取最大 `ticket`，空内层视为删除），将封装内 `PAD` 局部坐标经镜像（底层）与旋转平移还原为世界坐标 `PadWorld`（含旋转角 `angle` 与 `DEVICE → FOOTPRINT` 安装孔回退解析），解析独立 `STRING` 丝印图元、走线/丝印 `locked`/`mirror` 状态、真实 `POURED` 实铺铜多边形（`10 mil` 缩放为 `mil` 含外环与挖空孔）、`REGION` 铜禁区（`CopperKeepout`）及物理铜层栈 `active_copper_layers`，并提供 9 种 `EAlign` 锚点与包围盒正反算；加载 `.eprj3` 时同步调用 `esch2_loader.py` 生成工程级 `SchematicModel`。
- `esch2_loader.py`：遵循官方 `easyeda-eprj3-format` 与 `TYAxisDirection` 规范解析 `.esch2` 原理图日志流（`SYMBOL` / `DEVICE` / `SCH_PAGE`），将原理图坐标统一归一化到笛卡尔 Y 向上（`10 mil` 单位），按位号自动合并多部件器件（如 `LM324PWRG.1..4`、`STM32F405RGT6.1..2`），通过并查集解析 `WIRE`/`LINE`、T 型节点、线标 `NET`、电源/地端口（`docType=17/18/19`）与短接符（`docType=22`）连通关系，并关联原理图 `RECT` + `TEXT` 功能区块标题，输出统一 `SchematicModel` 与 `(designator, pin_number) -> net_name` 映射表（支持多页合并 `merge_schematics`）。
- `epcb2_writer.py`：通用 `.epcb2` 增量安全写回器（`Epcb2Writer`），原样保留非 PCB 块与未修改记录（最小化 Diff、强制 LF 换行），维护单调递增 `ticket` / `firstTicket` 与唯一 16 位 hex ID，支持可选 `TEARDROP` 级联墓碑删除、写前字节级快照备份、原子写盘、`lceda-pro format validate` 零新增 ERROR 门禁（自动对比快照基线兼容旧工程历史告警）与校验失败自动回滚。
- **核心实体**：`Eprj3Project` → `PcbModel`（`components`、`tracks`、`vias`、`pours`（含 `filled_regions`）、`keepout_regions`、`active_copper_layers`、`silkscreen_texts`、`nets`、`board_outline`、`layers`）+ `SchematicModel`（`components: dict[str, SchComponent]`、`nets: dict[str, SchNet]`、`pin_net_map`、`block_annotations`、`power_ports`）。

### 2.2 `checkers/`（确定性只读体检层）
- **输入**：`PcbModel`（及可选的原理图/AI 语义标签）。
- **原则**：只读无副作用、零幻觉数学/图论计算、每条告警带精确坐标或器件/网络标识。
- **模块清单**：
  - `right_angle.py`（M2）：同层同网络线段端点拼接成图，向量点积识别锐角（`< 82°`）与非 T 型分支直角（`82°..95°`）。
  - `power_graph.py` & `decoupling.py`（M3）：构建电源网络精确切分铜线图（在焊盘/过孔/T 节点/交叉点处切分导线并桥接同网络铺铜），经三级物理电源源头识别（电源平面、两轮稳压/电感/接口递推、结构回退）与阻断 BFS 检测空间过远（`TOO_FAR`）、缺电容（`MISSING_CAP`）、未布线（`UNROUTED`）、先芯片后电容（`REVERSED_ORDER`）、多电容串联（`DAISY_CHAIN`）及 SMD 电容 GND 焊盘到最近同网络地过孔距离（`GND_VIA_TOO_FAR`/`MISSING_GND_VIA`）。
  - `diff_pair.py`（M4）：结合命名规则与 `.esch2`/LLM 语义层（`audit_diff_pairs` / `check_diff_pairs`），自动识别 `PA12`/`PA11`、`NET_1`/`NET_2` 等隐式命名 USB/CAN/RS485/ETH 差分对（含串联匹配电阻跨段追踪），精准剔除运放/电流检测放大器模拟输入（如 `IN+`/`IN-`）误报，并由确定性引擎汇总同网络走线段物理长度（`mil → mm`）计算高精度 Skew。
  - `copper_index.py` & `power_plane.py` & `ground_plane.py`（M5）：构建基于真实 `POURED` 多边形与 `REGION` 禁布区的 2D 空间哈希铜皮索引，结合 `agent/domain_semantics.py` 识别 `DCDC`/`LDO` 电源模块及 `ANALOG`/`POWER_SWITCHING`/`POWER_LINEAR` 功能域，核查芯片/功率电感/散热焊盘参考层 GND 覆盖率、输入→芯片→输出地回流连续性与就近地过孔，精确 2D 线段-多边形交点检出跨地分割沟槽与参考层缝隙走线，并检测显式多地漏单点汇接/多点地环路及统一地下的模拟/开关电源混排风险。

### 2.3 `optimizers/`（写回式版图优化层）
- `geometry2d.py`：纯 Python 标准库精确 2D 欧氏几何原语（点到线段、线段到线段/交点、线段到旋转矩形焊盘距离、旋转焊盘 SAT 碰撞、圆形过孔碰撞、EasyEDA 圆角矩形/圆形/多边形 `POUR` 与 `BOARD_OUTLINE` 解码、盒内含多边形检测与面积计算），供 M1/M2/M3/M5 复用。
- `chamfer.py`（M2）：安全 45° 自动倒角写回引擎（`chamfer_pcb`），内置拓扑安全守卫（跳过焊盘/过孔锚点、多分支 T 节点、非分割 T 节点、锁定走线、短线段）、精确 2D 异网铜皮（走线/焊盘/过孔）间距预检与自适应切边尺寸回退，经 `Epcb2Writer` 安全写回并输出真实落盘前后对比。
- `silkscreen_grid.py` / `silkscreen_candidates.py` / `silkscreen_solver.py` / `silkscreen.py`（M1）：共享单真相源 2D 空间哈希障碍物网格（旋转焊盘、圆形过孔、带圆角/多边形板框、独立 `STRING` 与锁定丝印、器件本体包络）+ 四层候选位多目标评分 + MRV 贪心/模拟退火（SA）/1-opt & 2-opt 局部搜索求解器，统一 0°/90° 朝向与嘉立创可读字高线宽规范，经 `Epcb2Writer` 安全写回并输出落盘前后量化对比。
- `pin_labels.py`（M1 排针/接口语义标脚）：结合 `.esch2` 与 `agent/pin_semantics.py` 语义标签，复用 `SilkscreenObstacleMap`（将全部已有可见位号与独立 `STRING` 纳入固定障碍物），针对单排/双排排针与接线端子自动择优对齐方向与 0°/90° 无碰撞空位（含幂等去重与无位优雅跳过），按官方 `TPcbString` 规范经 `Epcb2Writer` 写入 `STRING` 丝印并过快照 + `format validate` 门禁。
- `optimizers/canvas_ops.py`：确定性 Live Canvas 变更指令集（`live-canvas-ops-v1`）构造器与官方 `EAlign ↔ EPCB_PrimitiveStringAlignMode`（`1..9`）映射，为 M1 丝印重排（`modify_attributes`）、M1 排针标脚（`create_strings`）、M2 倒角（`modify_lines` + `create_lines` + `rebuild_pours`）统一输出数据原点（mil）实时操作清单。

### 2.4 `bridge/`（嘉立创 CLI 桥接层）
- `lceda_cli.py`：封装 `lceda-pro`（自动发现 PATH 与常见安装路径），统一通过 Python `subprocess.run` 规避 PowerShell 5.1 对 GUI 子系统 stdout 丢弃及 JSON 引号剥离问题。

### 2.5 `agent/`、`report/`、`server/` & `services.py`（语义层、可视化报告与按需弹窗桥接）
- `services.py`：面向 CLI Agent、弹窗工作台与 Agent Skill 的高层确定性服务编排层（`build_audit_report`、`run_report`、`run_silkscreen`、`run_pin_labels`、`run_chamfer`、`run_validate`、`run_doctor`、`discover_projects`）。
- `server/app.py` & `server/live_snapshot.py` & `server/lifecycle.py` & `server/static/`：按需轻量本地 HTTP 桥接、受控临时画布快照管理器（`LiveSnapshotManager`，支持 `.epro2` base64 解包与活跃 PCB 自动匹配、`getDocumentSource` + `getDocumentFootprintSources` + 器件焊盘回退组装、体积上限与 ZIP 炸弹拦截、停机自动清理）与类 Claudian 对话式/卡片式交互前端（零开机自启后台、零桌面分栏接管）。支持自然语言/斜杠命令路由（`agent/intent.py`）与确定性摘要（`agent/summarize.py`），全量端点强制 `Host` / `Origin` 白名单与 `X-LayoutPolish-Token` 恒定时间鉴权，打通 **Live Canvas 画布直连模式** 与本地 `.eprj3` 磁盘双模式下的 `audit`（含告警坐标点击画布定位）、`silkscreen`、`pin-labels`、`chamfer`、`report`（含直连前后快照对比与磁盘 `.epcb2.bak` 对比）、`advise`、10 家模型配置与 `eval-models` 横评矩阵。
- `eext_pack.py` & `extensions/layout-polish-eext/`：纯 Python 标准库 `.eext` 打包器与嘉立创 EDA 扩展入口（`v0.9.0`）。通过 `build_standalone_iframe_html()` 将 `server/static/` 内联进 `iframe/index.html` 兼容嘉立创 IndexedDB iframe 约束，并在 `dist/index.js` 注册 `eda.sys_MessageBus.rpcService` 私有 RPC 服务与 iframe 直调双通道，采用 `eda.sys_IFrame.openIFrame(..., { maximizeButton: true, minimizeButton: true })` 打开居中可调大小的独立浮动弹窗，集成基于嘉立创 EDA Pro 官方顶层丝印 `#FFCC00` 矢量笔画字体绘制的重叠 `R1`/`C1` 图标。
- `agent/llm_client.py`：基于 Python 标准库 `urllib` 的 OpenAI-Compatible 多厂商客户端（支持 10 家预设，案例默认推荐 `Google-Gemini / gemini-3.5-flash-lite`），支持 `.env` 自动加载、厂商别名解析、`GEMINI_MODEL`/`GEMINI_BASE_URL` 等按厂商覆写、本地服务探测 `probe_local_service()`、`redact_secrets()` 零密钥脱敏与 `test_endpoint()` 连通性检测。
- `agent/eval_tasks.py` & `agent/eval_matrix.py`（入口 `scripts/eval_models.py` / `cli.py eval-models`）：在同一 Git Commit 与固定 3 套真实 `.eprj3` 工程上构建 8 项结构化 JSON 评测任务（M1 排针语义标脚、M4 隐式差分对与运放去误报、M5 模拟/功率功能域标注、M3/M5 整改摘要）及确定性校验器（Schema 合法性、关键字段命中率、防幻觉校验、耗时统计），自动生成零密钥脱敏 JSON 日志与 Markdown 横评对比表。
- `agent/semantic.py`、`agent/pin_semantics.py` & `agent/domain_semantics.py`：AI 语义增强层（默认 `Google-Gemini` + 全量离线确定性原理图规则回退），分别负责 M4 隐式差分对发现/运放模拟对去误报、M1 排针/接口功能丝印提炼与 M5 `DCDC`/`LDO` 电源模块及模拟/功率功能域识别，所有 LLM 输出均经过严格真网表/真器件/ASCII 护栏校验。
- `report/svg_renderer.py` & `report/html_report.py`：零第三方依赖与零外部 CDN 的独立 SVG/HTML 红线诊断与前后对比报告生成器，按 PCB `(x, -y)` 坐标准确渲染板框、多层实铺铜（`fill-rule="evenodd"` 挖空）、走线、焊盘、过孔、丝印与 M1–M5 红线高亮，支持图层开关、滚轮缩放拖拽、M1/M2 `--compare-after` 前后双栏对比与整改清单筛选。
- `agent/recommender.py`：严格遵循 ADR-001 的确定性下一步动作推荐与零幻觉改板建议生成器（`layout-polish advise`），基于真实引擎数据可选调用 Gemini 或其他厂商输出逐脚中文整改步骤。

### 2.6 `studio/` & `src/layout_polish/studio/`（独立桌面工作台 Studio MVP，Phase 1）
- `studio/`：基于 Vite + React 18 + TypeScript + Tailwind CSS 构建的三栏专业 EDA 桌面端 SPA，构建产物输出至 `src/layout_polish/studio/web_dist/` 随包分发（零 Node 运行时依赖）。支持全屏交互式 PCB 画布缩放拖拽、M1–M5 红线高亮与平滑居中聚焦、**拉杆对比（Split Curtain）** / **同步双栏对比**、参数实时预演（Dry-Run 0.1s 出对比）、安全写回磁盘与 `.epcb2.bak` 快照时间线回溯、全窗 `.epro2` 拖放解包导入及 10 家模型配置弹窗。
- `src/layout_polish/studio/geometry.py`：`serialize_pcb_geometry`（严格遵守 PCB 数据原点 mil Y-up 与前端 `(x, -y)` 渲染约定）与 `apply_canvas_ops_to_geometry`（基于 `live-canvas-ops-v1` 在内存中即时构造预演后几何与位移矢量/增改差分清单）。
- `src/layout_polish/studio/workspace.py`：`StudioWorkspaceManager` 负责 `.epro2` base64 拖放安全解包（ZIP 炸弹/路径遍历/体积门禁）与工程级 `.epcb2.bak` 快照时间线列举及防越权解析。
- `src/layout_polish/studio/launcher.py`：`launch_studio`（`layout-polish studio` / `layout-polish-studio`）统一托管 `127.0.0.1:8765` 本地桥接并优先通过可选依赖 `pywebview`（Windows Edge WebView2）弹出原生桌面窗口，未安装时自动优雅降级为 Edge/Chrome `--app` 独立窗口。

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

### ADR-008（已演进至 ADR-011）：从强停靠侧边栏+自启后台演进为「居中浮动工作台 + 按需轻量桥接」
- **背景**：早期方案尝试将外置/内嵌面板强行停靠在右侧、自动关闭嘉立创原生面板并安装 Windows 登录开机自启脚本，带来了窗口遮挡与常驻后台负担。
- **决策**：彻底放弃强停靠与 Windows 开机自启脚本（不恢复 `desktop_dock.py` 与 `autostart.py`），在保留纯 CLI Agent 全部能力的基础上，于 `ADR-011` 中收敛为「嘉立创内部居中可调浮动 iframe 弹窗 + 按需轻量本地 HTTP 桥接」。

### ADR-011：类 Claudian 居中独立浮动弹窗 + 按需轻量本地桥接（v0.8.0）
- **背景**：纯 CLI 命令虽适合自动化 Agent 调用，但用户在嘉立创 EDA 图形界面画板时频繁切回 PowerShell 敲命令仍有割裂感；而 `eda.sys_IFrame.openIFrame` 在居中弹窗模式下既不会挤压/关闭嘉立创原生右侧面板，又能在编辑器内部直接交互。
- **决策**：① 在 `extensions/layout-polish-eext/` 中使用 `eda.sys_IFrame.openIFrame("/iframe/index.html", ..., { maximizeButton: true, minimizeButton: true })` 居中弹出类 Claudian 对话式/卡片式工作台（`name: "layout-polish-agent"`、`displayName: "LayoutPolish Agent"`、`version: "0.8.0"`），保留 `#FFCC00` 官方矢量笔画 `R1`/`C1` 图标；② 通过 `eext_pack.py` 将 `server/static/` 全部内联进 `iframe/index.html` 以满足嘉立创 IndexedDB 沙箱约束；③ 恢复并升级 `server/app.py`、`agent/intent.py`、`agent/summarize.py`，全量接入 M1–M5、排针标脚、SVG/HTML 对比报告、AI 改板建议、10 家模型设置与 T6 横评矩阵；④ 新增 `server/lifecycle.py` 与 `layout-polish bridge {start,stop,status}`，实现无自启脚本的按需轻量启停。
- **收益**：用户在嘉立创 EDA 内零切屏一键完成体检、写回、对比与改板建议，同时保持零常驻流氓后台与完整纯 CLI 能力。

### ADR-009：`.esch2` 原理图网表解析与「离线规则 + LLM 语义增强」双层护栏设计
- **背景**：仅依赖 PCB 网络名会面临两大结构性局限：① 隐式命名的高速差分对（如 `stm32f405_board` 上连至 Type-C `USB1` 的 `PA12`/`PA11`）无法靠命名后缀检出，而运放/电流检测模拟输入（如 `current_0_20ma_board` 上 `U5 INA199A1DCKR` 的 `IN+`/`IN-`）会被通用 `+`/`-` 规则误判为高速差分对；② 排针/接线端子常出现 `PA9`/`PA10`、`PA13`/`PA14` 或未命名网络 `$1N155`/`$1N130`，仅靠网络名无法直接标出 `SCL`/`SDA`/`SWDIO`/`SWCLK`/`IOUT`/`VIN` 等功能丝印。
- **决策**：① 在 `parser/esch2_loader.py` 中严格遵循 `TYAxisDirection` 规范统一原理图坐标至笛卡尔 Y 向上，通过并查集还原导线/T 节点/网络标签/电源端口/`Short-Symbol` 连通性并合并多部件器件及 `RECT`+`TEXT` 原理图功能框标题；与 PCB 联查时优先经 `(designator, pin_number) → PCB PAD_NET` 映射回填未命名自动网络（`$1N...`），确保线长计算精确无误。② 在 `agent/semantic.py` 与 `agent/pin_semantics.py` 中采用「离线确定性原理图规则底座 + 可选 LLM（默认 `Google-Gemini`）语义提炼 + 严格确定性护栏校验」架构：所有 LLM 输出必须通过真 PCB 网络存在性校验、电源/地防篡改保护与合法 ASCII 丝印字符过滤，无 Key 或网络异常时零中断回退离线规则。③ `optimizers/pin_labels.py` 将全部可见位号纳入 `SilkscreenObstacleMap` 固定障碍物，按官方 `TPcbString` 契约经 `Epcb2Writer` 安全写入 `STRING` 丝印并强制通过快照 + `lceda-pro format validate` 门禁。
- **收益**：3 套真实工程 `.esch2` 命名网表与 PCB 实测 100% 一致；M4 精准捕获隐式 USB 差分对并消除运放误报；M1 排针功能丝印在 3 套真实板上实现 62/62 引脚 100% 语义准确、零碰撞写回并通过官方格式校验与无头打开复验。

### ADR-010：M5 真实 `POURED` 实铺铜 2D 跨分割检出与零依赖 SVG/HTML 红线对比报告
- **背景**：仅靠 `POUR.path` 只能看到铺铜外框矩形（几乎覆盖整板），无法反映焊盘/过孔/非地走线/禁布区挖空后的实际铜皮沟槽与割裂；此外，在混合信号板（如 `current_0_20ma_board`）中若不加区分地建议“所有板子都割地”，反而会引入新的跨缝回流问题。
- **决策**：① 在 `eprj3_loader.py` 中解析 `.epcb2` 的真实 `POURED.pourFill`（实测存储单位为 `10 mil`，需在圆弧采样后乘以 `10.0` 还原为 `mil`，首环为外框、后续环为真实挖空洞）与 `REGION` 铜禁区，并在 `copper_index.py` 中构建 2D 空间哈希边索引，对拼接后的同网走线做精确线段-多边形交点检测；② 结合 `domain_semantics.py` 识别 DCDC/LDO 电源模块与模拟/功率域，在 `MULTI_GND` 下检出漏单点汇接与跨沟槽走线，在 `UNIFIED_GND` 下检出模拟链路与开关电源核心节点的近距混排风险并明确建议“保持统一地平面 + 物理分区拉距”，不盲目推荐割地；③ 在 `report/` 中纯标准库生成独立单文件 HTML5+SVG 报告（`layout-polish report`），支持单板红线排查与 `--compare-after` 前后可视化对比。
- **收益**：M5 在 3 套真实板上 0.5–1.2s 内精准还原电源参考层覆盖率与跨缝/混排坐标（全量测试 53/53 通过），报告零外部依赖离线双击即可交互查看。

### ADR-012：画布直连实时修改模式（Live Canvas Mode，v0.9.0）
- **背景**：在仅支持本地 `.eprj3` 磁盘写回的模式下，存在两类核心体验摩擦：① 大多数嘉立创 EDA 用户处于「全在线」云端模式，没有本地 `.eprj3` 目录，必须手工导出、解包、改盘再重新导入；② 即便在本地 `.eprj3` 模式下，直接写盘修改打开中的工程存在与编辑器内存状态冲突（`Ctrl+S` 覆盖写回结果）且需要关闭重开工程、无法用 `Ctrl+Z` 撤销的问题。
- **决策**：
  1. **API 实测核实与坐标基线**：经 `lceda-pro doc api` / `doc format` 与 JLCEDA Pro V4.1.123 真实无头实测确认：`.epcb2` 与 `eda.pcb_Primitive*` / `eda.pcb_Document.navigateToCoordinates` 均采用**数据原点（mil，无 Y 翻转）**，且 `.epcb2` 中的 `ATTR`/`LINE` `id` 与画布 `getState_PrimitiveId()` 完全一致；`beginCommandGroup(name)` 返回 `{ groupId }`，`commitCommandGroup(groupId)` / `rollbackCommandGroup(groupId)` 需传入 `groupId`；前端展示坐标可通过 `convertDataOriginToCanvasOrigin` 换算为画布原点坐标。
  2. **双通道实时抓取与降级容错**：扩展端在嘉立创内部提供置顶工程选项「当前画布（实时直连）」，优先调用 `eda.sys_FileManager.getProjectFile("", undefined, "epro2")` 抓取完整工程（含 `.esch2` + `.epcb2`）经 `X-LayoutPolish-Token` 鉴权的 `POST /api/live/snapshot` 上传至 `LiveSnapshotManager` 受控临时目录解包并按激活 PCB UUID/名称精确匹配目标板；当无下载权限导致 `getProjectFile` 抛错时自动降级为 `getDocumentSource()` + `getDocumentFootprintSources()`（封装源为空时再由 `pcb_PrimitiveComponent.getAllPinsByPrimitiveId()` 回退合成焊盘），确保 M1 丝印重排、M2 倒角、M3/M5 体检零门槛可用；iframe 通过直调 `window.eda` + `dist/index.js` 私有 `sys_MessageBus.rpcService` 双路径确保在 IndexedDB 沙箱中稳定运行。
  3. **确定性 `canvas_ops` 与原子命令组应用**：保持 ADR-001 确定性原则与零第三方依赖，M1 丝印重排、M1 排针标脚、M2 安全 45° 倒角均在预览结果中输出 `live-canvas-ops-v1` 结构化 `canvas_ops`（直连模式下 Python 端永不改盘，每份含 `batch_id` 与 `pcb_uuid`）。应用到画布前先执行“ID 优先 + 确定性位号/原端点几何容差兜底”全量预匹配（拒绝模糊误改与锁定图元，位号兜底与直接 ID 命中均校验原坐标），随后在单次 `beginCommandGroup` 内按序执行（M2 倒角严格先缩短原走线 `modify` 再创建 45° 斜边 `create` 以避免原生分割，并可选调用 `rebuildAllCopperRegions()` 自动重建铺铜），每次 `modify` 前重读目标复核坐标/锁定态；全部成功 `commitCommandGroup` 后逐项重读验证，仅验证通过才报告 `verified: true`，任一步异常立即 `rollbackCommandGroup` 并重读验证恢复——回滚失败、回滚验证未通过或提交后验证失败均标记 `STATE_UNKNOWN` 并冻结后续应用，绝不谎称“已自动回滚”。含 `create_vias` 的应用在解析阶段直接拒绝（`pcb_PrimitiveVia.create` 未经 `lceda-pro doc api` 核实，禁止凭记忆拼签名实现）。
  4. **应用后自动复抓对比与 Click-to-Jump**：应用成功后自动抓取应用后快照，直接复用 `services.run_report(..., compare_after=...)` 生成直连前后红线对比报告（快照抓取失败时标记 `APPLIED_UNVERIFIED` 并明确提示，不冒充已验证；对比报告入口在快照缺失时说明原因而非静默返回）；为 M1–M5 带坐标的明细项提供点击即调用 `eda.pcb_Document.navigateToCoordinates(x, y)` 居中定位能力；安全上对 `/api/live/*` 强制 `X-LayoutPolish-Token`、Origin 白名单、请求体体积上限（`413`）、`.epru` 解压炸弹拦截以及停机/LRU 自动清理（LRU 逐出跳过仍被 `pending_live_apply` 引用的快照）。同一份应用逻辑在 `server/static/app.js`、`extensions/layout-polish-eext/dist/index.js`、`extensions/layout-polish-eext/iframe/index.html`（由 `scripts/build_eext.py` 从 `app.js` 生成）三处同步维护，`tests/test_live_canvas_fix.py` 含三拷贝一致性门禁。
- **收益**：同时打通嘉立创「全在线」云端工程与本地工程的免关重开实时体验，实机 JLCEDA Pro V4.1.123 验证单命令组 M1+M2+铺铜重建应用与单步 `Ctrl+Z` 完全回退通过，零第三方依赖且完整保留原有磁盘 `.eprj3` 写回工作流。


### ADR-013：双轨协同独立桌面工作台 LayoutPolish Studio MVP（Phase 1）
- **背景**：嘉立创 `.eext` 内部弹窗受限于 IndexedDB 沙箱与有限视口面积，难以承载全屏多栏 CAD 图层控制、丝印/倒角参数实时调参、拉杆前后对比、快照时间线与长列表体检视图；而在同一参赛项目中以「独立桌面工作台为主端 + 保留 `.eext` Live Canvas 扩展」推进双轨协同，既符合「嘉立创EDA AI驱动硬件开发工具生态热身赛」规则，又能同时兼顾云端画布直连与桌面级工程体验。
- **决策**：
  1. **严守 ADR-002 零强制依赖边界**：`pyproject.toml` 核心 `dependencies = []` 保持不变；将 `pywebview>=5.0` 列为可选依赖 `[project.optional-dependencies] studio`，并在 `launcher.py` 惰性导入（未安装时自动降级为独立浏览器 `--app` 窗口）。
  2. **构建期静态嵌入 + 单进程托管**：`studio/`（React + TypeScript + Tailwind）构建产物直接输出到 `src/layout_polish/studio/web_dist/`，由 `server/app.py` 的 `/studio` 路由直接注入会话 `X-LayoutPolish-Token` 并零配置托管，终端用户运行 `python -m layout_polish.cli studio` 即可启动，无需 Node.js 环境。
  3. **结构化 `studio-geometry-v1` 与内存预演差分**：新增 `/api/studio/geometry`、`/api/studio/snapshots`、`/api/studio/import-epro2`、`/api/studio/preview`、`/api/studio/apply` 接口；所有 PCB 坐标在 Python 端保持数据原点 `mil`（Y 向上），仅在前端 SVG 视口映射 `(x, -y)`；`preview` 通过 `apply_canvas_ops_to_geometry` 复用确定性 `canvas_ops` 秒级生成拉杆前后对比而绝不改盘。
- **收益**：Phase 1 交付开箱即用的高颜值三栏独立工作台 MVP，后续 Phase 2（Desktop Studio ↔ `.eext` Live Canvas 双向联动）与 Phase 3（T7 焊接装配图 / 立创 SMT 基础库建议 / Windows 一键安装包）可平滑演进而不破坏现有架构与测试。

### ADR-014：轻量投板签核（`tapeout-check`）的三方对照边界与 `UNMEASURED` 语义
- **背景**：在打板前除 M1–M5 版图规则外，工程师常因原理图改版未同步到 PCB、BOM 漏导或贴片坐标（CPL）错位/旋转错误造成废板；但全量光绘 Gerber / Excellon RS-274X 矢量/光栅解析复杂度高，且本项目的定位是 `.eprj3` 中后期收尾助手，不应重造完整 CAM 光绘浏览器。
- **决策**：
  1. **严格复用既有解析底座**：`checkers/tapeout.py` 直接复用 `parser/eprj3_loader.py`、`parser/esch2_loader.py` 与 `optimizers/geometry2d.py`，绝不新增独立解析器、绝不解析 Gerber/Excellon 光绘文件。
  2. **仅做确定性三方对照**：① `.esch2` 与 `.epcb2` 器件位号集合一致性；② BOM（自动发现外部 BOM 或由 `.epcb2` 器件表导出）数量与位号一致性；③ CPL 贴片要素（若存在 CPL 文件，逐一核查位号存在性、坐标在板框内、坐标匹配对应器件焊盘包络及旋转角/顶底层一致性）。
  3. **诚实的三态退出码语义（`PASS=0` / `FAIL=1` / `UNMEASURED=2`）**：缺少外部 CPL 文件或缺少 `.esch2` 时判为 `UNMEASURED`（退出码 `2`），既不误报 `FAIL` 阻塞离线工程，也不在未测情况下伪装为 `PASS`；仅当存在确定性不一致或坐标/旋转越界时才判 `FAIL`（退出码 `1`）并输出首条失败原因 `first_failure`。
- **收益**：零第三方依赖下快速拦截投板前工程脱节风险，同时严格恪守“只报实测、不掩盖未测项”的工程边界。

### ADR-015：Studio ↔ 插件双向联动的桥接收件箱（Phase 2）

- **背景**：`lp_live_apply` 等 RPC 只在扩展 iframe 内可达（D-R3-03），Studio（桌面端）无法直接调用插件；反过来插件也无法直接调用 Studio。两端唯一的共同可达点是本地桥接（`127.0.0.1:8765`），且两端都已持有会话令牌。
- **决策**：
  1. **收件箱而非直连**：桥接新增 `/api/live/link/*` 信箱。Studio 发应用/定位请求入队，插件工作台每 2 秒轮询取回并在 EDA 内执行，回执再写回信箱，Studio 轮询回执。取回即标记已派发，派发后 120 秒无回执自动重新入队；请求与回执都按 `request_id` 幂等。
  2. **应用路径绝不重写**：插件侧收到 `apply` 请求后直接调用既有的 `liveApplyCanvasOps` / `applyCanvasOps`（预匹配、原子命令组、提交后重读验证、回滚、`STATE_UNKNOWN` 冻结、`batch_id` 幂等全是原来那套）；`locate` 调既有的 `navigateToCoordinates`。服务端对 `create_vias` 再拦一道（LC-01）。
  3. **收件箱持久化**：`live_link.json` 与 `live_state.json` 同目录原子写，桥接重启不丢未完成的请求；回执写入时 `batch_id` 同步记入服务端批次登记，`STATE_UNKNOWN` 时冻结该板。
  4. **桥接接管**：Studio 启动时先探 8765 端口，同版本且支持 Live Canvas 的桥接直接接管（读受限状态文件里的令牌），退出时不关；旧版走既有重启升级；无桥接才自己起一个。
  5. **诚实的状态**：Studio 只在回执 `state == APPLIED_VERIFIED` 时报成功；`APPLIED_UNVERIFIED` / `STATE_UNKNOWN` / 超时一律如实显示，不升格、不谎称。
- **收益**：Studio 里的调试修复真正落回真实画布并经重读验证，插件与桌面端共享同一套应用与验证逻辑，不引入第二条写回路径。
- **已知局限**：插件宿主与工作台 iframe 各跑一个轮询器，重复执行靠服务端派发标记 + `batch_id` 幂等兜底，未做长稳测试；插件宿主的新代码需重装 `.eext` 才生效（iframe 部分随桥接更新）。
- **修正（2026-12-10，D-S2-01/02/03，本地提交未推送）**：桥接重启不再丢快照——快照登记持久化到 `snapshots.json`（与 `live_link.json` 同款原子写+损坏备份），无登记文件的旧快照目录按单板启发式从磁盘重建；Windows 下桥接改走 WMI `Win32_Process.Create` 派生，逃出 sshd 作业对象、SSH 会话关闭后存活（失败回退原有 detached 派生）；`studio_preview` 对 live 工程复用与 `_respond` 同一套盖章（`_stamp_live_canvas_ops`），`canvas_ops.pcb_uuid` 由登记快照填入。WMI 存活本身只在离线验证了命令形状与回退逻辑，真机 SSH 会话关闭复测仍待做。

### ADR-016：原理图级检查（`schematic-check`）——原理图从数据源变成检查对象

- **背景**：M1–M5 与 `tapeout-check` 都把 `.esch2` 当语义数据源，原理图本身的错误（悬空脚、悬空网、改版未同步到 PCB、值写错格式）没有任何检查覆盖；这类脱节往往到投板/贴片才暴露，废板成本最高。
- **决策**：
  1. **纯函数检查器**：`checkers/schematic.py` 只读已解析的 `SchematicModel`/`PcbModel`，确定性、无磁盘写、无网络；每条发现带位号/引脚号/网名/坐标，可精确定位。CLI `schematic-check` + MCP `schematic_check` 共用服务层，按板配对原理图页（不读合并原理图）。
  2. **规则与判级**：S1 悬空引脚 WARN、S2 悬空网络 WARN、S3 引脚号集合与焊盘号集合不一致 ERROR、S4 引脚网名与焊盘网名不一致 ERROR（别名感知，跳过自动网名）、S5 电源型引脚落在非电源网络 WARN、S7 阻容感值不可解析 WARN。ERROR 只给“原理图与 PCB 已脱节”的确定性结论；意图类问题（悬空可能是故意 NC）只 WARN。
  3. **实测修正（2026-12-11）**：S3 比集合不比数量（连接器外壳/散热焊盘号重复，数量比对在 3 套样本上全部误报）；S5 只判已标注 Power 型且落在具名网络的引脚（VCAP 专用网、未命名网不猜，真板上检查数为 0，低收益如实记录）。
- **收益**：样本 S4 具名比对 621 次、林海 5 板 482 次 0 不一致无误报；BSD 板查出雷达模组 U7 原理图整排未接线。原理图错误在投板前被拦下，而不是贴片后。

### ADR-017：BOM 门禁（`bom-gate`）——缺外部 BOM 不许靠自洽放行

- **背景**：`tapeout-check` 的 BOM 一致性在缺外部 BOM 时回退到由 `.epcb2` 器件表导出的 BOM 自比自，永远 PASS——签核语义上这是假放行。且它只核对位号与数量，值写错、型号写错、DNP 件进 CPL 都拦不住。
- **决策**：
  1. **复用而非重写**：`checkers/bom_gate.py` 复用 `audit_tapeout()` 的三方对照做 G1 位号/G2 数量（DNP 行豁免），新增 G3 值（仅 R/C/L，数值比对）、G4 型号、G5 DNP 进 CPL 三项硬 FAIL，G6 贴片完整性 WARN（`--strict` 升级 FAIL，安装孔/测试点除外），G7 封装名 WARN（归一化比对，写法差异不硬拦）。
  2. **诚实的三态语义**：缺外部 BOM 判 `UNMEASURED`（退出码 2），`--require-bom` 升级 FAIL；缺 CPL 同理。两边都为空的值/型号不判 UNMEASURED（电感值常只在型号里），一边为空才判——否则完整 BOM 永远过不了门。LCSC 编号只做提示级警告，工程内无此数据不硬判。
  3. **入口**：CLI `bom-gate` + MCP `bom_gate`，与 `tapeout-check` 并存：签核回答“文件齐不齐、对不对得上”，门禁回答“这份 BOM 能不能拿去下单”。
- **收益**：变异测试逐项验证（删位号/改数量/改值/改型号/DNP 进 CPL 各触发对应 FAIL）；林海 5 板合成 BOM/CPL 八项全过无误报；原样跑（无外部文件）全部 UNMEASURED，不再假放行。

### ADR-018：多层板 M5 的参考面与模型边界

- **背景**：多层板需要按真实铜层物理次序识别相邻参考层，且对未知覆盖率/未知跨度过孔必须诚实输出未判定（`null` / D 类），同时防止弱模型建议篡改规则测量或编造改板步骤。
- **决策**：
  1. 已声明且受支持的多层板按铜层物理次序只检查相邻候选；两侧均有可用地铜时按层间介质厚度选取几何参考，等厚或信息不足则保留候选并标记 `REFERENCE_UNRESOLVED`（D 类，未测量模块覆盖率与回流保持 `null`）。电源模块仅查询自身地网实铺铜；2 层板保留旧几何路径（零回归）。
  2. 过孔跨度复用 `cross_layer.via_span`，声明跨度与按通孔类型推测分开记录；仅有 `unusedInnerLayers` 不视为可靠跨度；孔心同网实铜仅表示二维几何接触，未命中则报 `RETURN_VIA_UNVERIFIED`（D 类）。
  3. M5 信号分类和几何测量由本地确定性规则决定，模型域建议仅入 `model_review` 复核；M4 模型裁决改变差分集时，M5 重新取规则差分集；M5 专项建议仅接受前 12 项完整排列 JSON，拒绝自由文本或越界索引。
- **聚焦诊断联动（`agent/focus_diagnosis.py`）**：Studio 聊天支持零 LLM 单板器件/网络只读查询与追问，沿用当前板指纹校验的只读上下文，不调用模型且不触发写回令牌。
