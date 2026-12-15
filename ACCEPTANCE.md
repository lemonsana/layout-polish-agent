# 目标验收表（LayoutPolish Agent）

> **第三阶段工程化（2026-12-15，本地开发版）**：`python -m unittest discover -s tests -v` 全量离线 1125 项通过（skipped=77、expected failures=5）。新增 `tests/test_phase3_approvals_and_contracts.py`（8 项）与 `tests/test_phase3_hardening.py`（10 项），覆盖：服务端审批队列生命周期/防重放/过期/拒绝终态/禁止嵌套 yolo 与任意参数、强类型契约、解析器随机 malformed 流 fuzz、几何对称/无重叠/板框包含属性、并发租约与操作 claim 单赢家、执行器异常故障注入。`services.py` 已拆分出 `service_contracts.py`/`write_transaction.py`/`service_audit.py`/`service_report.py`/`service_writes.py`/`service_selective.py`/`service_tools.py`/`service_workflow.py`；MCP 写操作统一走 `approvals.py`，模型只能引用 `operation_id`；`scripts/check_docs.py` 校验文档计数；CI 增加 Python 3.10 矩阵与 `lceda-pro` 集成 job（无 CLI 跳过）。未进行真机 GUI/EDA 复测。

> **第二阶段审查修复（2026-12-15，本地开发版）**：`python -m unittest discover -s tests -v` 全量离线 1107 项通过（skipped=77、expected failures=5）。新增 `tests/test_phase2_path_and_parser.py` 12 项、`tests/test_phase2_optimizer_fixes.py` 14 项、`tests/test_phase2_checker_fixes.py` 14 项，覆盖：解包路径策略（zip-slip/符号链接/加密/重复名/大小与压缩比）、解析统一 degradation 与板框未闭合写操作拒绝、M1 回溯复检、gnd-vias 扇出边界、候选半径配置、R 几何与面积对称、180°/270° 重写、M5 主地与铜禁布区降级、M4 跨层回退移除与无证据降级、bootstrap pin_map 歧义处理。未进行真机 GUI/EDA 复测。

> **第一阶段审查修复（2026-12-15，本地开发版）**：`python -m unittest discover -s tests -v` 全量离线 1066 项通过（skipped=76、expected failures=5），前端构建与 `check_frontend_freshness.py` 通过。新增 `tests/test_phase1_regressions.py` 24 项，覆盖：HTTP 精确 Origin/同端口握手/HTML 不再注入令牌/yolo 通道移除；HMAC 执行令牌、严格绑定与一次性原子消费；审计 HMAC 链与尾锚点 fail-closed、租约 CAS 对账与并发 claim；全 BLOCKED/SKIPPED 与零写盘不再显示成功、退出码汇总；BOM 缺列与空明细判定、KiCad 反向 `gr_rect` 归一化、严格 UTF-8 读取。未进行真机 GUI/EDA 复测。

> **T1/T2 · 限定位号整改（本地开发版）**：`python -m unittest tests.test_chat_scope -v` 共 9 项通过。USB HUB 临时副本只写回 R1、C1 丝印，快照与原文件相同，重载后其余位号丝印、走线和过孔保持不变，嘉立创格式校验通过。Studio 浏览器界面验证了两条差异与错误位号使旧预演失效。此项不代表电气 DRC、云端模型理解率或插件联动测试。

> **整改队列（2026-12-12，本地开发版）**：USB HUB 的 70 个跨缝位置全部保留；Studio 支持同网络、走线层、参考层与地网的跨缝分组及逐点定位。差分等长与耦合告警分开处理。`python -m unittest tests.test_review_queue tests.test_real_boards` 通过 8 项，前端构建通过，GUI 点选与新版安装包待复验。

本验收表与赛事报名立项目标严格对齐，用于开发过程里程碑追踪与终评逐项核验。核心 P0 目标占总权重 **85%**，进阶 P1 目标占 **15%**。百分比声称必须绑定样本与判定口径（见 [docs/CLAIMS.md](./docs/CLAIMS.md)）；无人工真值集的检出率一律写为目标而非已验证结论。

| 编号 | 级别 | 验收目标 | 量化验收标准 | 权重 | 当前状态 |
| :---: | :---: | :--- | :--- | :---: | :---: |
| **T1** | P0 | 嘉立创 `.eprj3` 读写、安全备份与 CLI 联调 | 成功解析 ≥3 套真实 `.eprj3` 工程（含 `.epro2 → .eprj3` 无损解包），修改前自动快照备份，通过 `lceda-pro format validate` 与 `lceda-pro open` 实测验证 | 15% | ✅ 已完成（解析/解包/`Epcb2Writer` 快照回滚/`format validate`/无头打开全链路通过） |
| **T2** | P0 | PCB 丝印全局无碰撞自动排版 + AI 语义标脚 | 丝印压焊盘/压过孔/互叠冲突总数下降 ≥90%（目标；3 套样本内实测归零，样本口径见 CLAIMS），朝向统一 0°/90°，AI 读原理图自动生成排针/接口功能丝印准确率 ≥95%（目标；样本内 62/62 人工核对一致，非泛化准确率），真实写回 `.epcb2` | 25% | ✅ 已完成（样本口径：M1 全局无碰撞排版 3 套样本板冲突全部归零 13→0/19→0/29→0；`.esch2` + AI 语义标脚 3 套样本板 62/62 引脚人工核对一致、无碰撞写回 `STRING` 并通过 `format validate` 与无头打开复验；不声称泛化准确率） |
| **T3** | P0 | 直角/锐角走线检测 + 安全 45° 自动倒角修复 | 真实及注入直角/锐角检出（注入矩阵内全部检出，样本口径见 CLAIMS；不声称泛化检出率）；安全区域自动倒 45° 角写回且不引入新 DRC 违例，危险狭窄区自动跳过并提示原因 | 15% | ✅ 已完成（真实样本+注入故障矩阵测试全部通过，支持自适应缩尺/冲突跳过/CLI 一键写回验证；铺铜重建未验证时状态降级 `APPLIED_UNVERIFIED`） |
| **T4** | P0 | 去耦电容拓扑 + AI 隐藏差分对体检 | 对“去耦过远 / 先芯片后电容 / 串联布线”检出率 ≥95%（目标，无人工真值集未验证）；对常见隐式命名 USB/CAN/RS485 差分引脚识别率 ≥90%（目标，同上），物理线长差核算与逐段求和一致（样本内误差 <0.01mm） | 15% | ✅ 已完成（M3 空间+BFS 拓扑+GND 过孔已通过真实+故障矩阵测试；M4 已接入 `.esch2` + AI 语义层，实测识别 `stm32f405_board` 隐式 USB `PA12/PA11`、消除 `current_0_20ma_board` 运放 `IN+/IN-` 误报，构造矩阵内全部识别、样本内线长差误差 <0.01mm（矩阵/样本口径，非泛化识别率）） |
| **T5** | P0 | 多地系统（AGND/DGND/PGND）与电源模块地回流平面体检 | 检出多地漏单点汇接、信号跨地分割缝、DCDC/LDO 等常见电源模块下方 GND 回流铺铜割裂及模拟/功率混排，生成可视化 SVG/HTML 红线诊断图 | 15% | ✅ 已完成（基于真实 `POURED`+`REGION` 2D 索引检出 3 板 `SY8089`/`MT3608B`/`TLV75733`/`LP5907` 覆盖率、回流割裂与跨缝坐标；检出 `current_0_20ma_board` 模拟/功率混排与统一地建议；构造矩阵覆盖 `AGND`/`DGND` 漏桥接/跨沟槽/地环路；支持零依赖 `layout-polish report` SVG/HTML 红线与 `--compare-after` 对比报告） |
| **T6** | P1 | 多厂商大模型横向兼容评测矩阵 | 使用同一作品版本和同一组测试工程，实测通过 ≥8 家（目标 10+ 家）大模型厂商，公开可复现运行命令与脱敏日志 | 10% | 🟡 评测矩阵与 10 家预设已落地（代码 `DEFAULT_VENDOR_PRESETS` 为唯一事实源；`scripts/eval_models.py` & `eval-models`，缺省只测当前 `.env` 单 endpoint），本机实测 `Google-Gemini` 8/8 PASS、`DeepSeek` 7/8 PARTIAL（详见 [multi_model_eval.md](./docs/benchmarks/multi_model_eval.md)）；其余 8 家未实测、不计入兼容结论，多模型复测延期约一个月；离线 mock 回归只证明管线可跑 |
| **T7** | P1 | 出板附加优化（弹性加分） | 导出高清焊接装配位号图（SVG/PDF）或立创 SMT 扩展库阻容基础库替换建议 | 5% | ⚪ 待实现 |
| **T8** | P1 | 原理图级检查 + BOM 门禁（立项后新增，原权重不变） | 原理图悬空脚/悬空网/引脚号集合/网名一致性（别名感知）/电源脚/值格式检查，3 套样本 0 误报；BOM 值/型号/DNP 硬门禁，缺外部 BOM 判 `UNMEASURED` 不靠自洽放行；变异测试逐项验证 FAIL 判级；真实板（林海 5 板 + BSD）复核无误报 | 新增 | ✅ 已完成（样本 S4 具名比对 621 次 0 不一致；林海 5 板原理图 0 发现、合成 BOM/CPL 门禁 8 项全过；BSD 查出 U7 原理图未接线；新增 31 项测试） |

## 2026-12-12 Windows 交付复验

本轮使用 Python 3.13.4 和嘉立创 EDA 专业版 4.1.128。表内权重用于项目自评，赛事最终评分权重以官方公告为准。

| 核验 | 结果 | 复现及限制 |
|---|---|---|
| 全新检出，离线 | 808 项中 735 通过、73 跳过、0 失败 | `748d4b6`，按 README 第五节 2B。与真机层相比另跳过 2 项 CLI 测试。 |
| 全量真机环境 | 808 项中 737 通过、71 跳过、0 失败 | `d3db538`，按 README 第五节 2C。69 项缺外部工程，2 项缺 6/8 层数据处理授权。临时副本覆盖丝印与标脚写回、USB HUB 倒角、格式检查、失败回滚和无头重开。 |
| 三板与故障对照 | 3/3 样板、2/2 对照板满足脚本断言 | `python scripts/run_demo.py --require-lceda`。三块样板缺少 CPL，无法完成贴装签核。对照板验证 M1、M3、M4、M5 指定故障，未评估全部电气规则。 |
| T4 差分线长建议 | USB HUB DP2/DM2 长度差 8.757 mm，阈值 2 mm，超出 6.757 mm | `tests/test_real_boards.py` 另测不同阈值、未布线对。 |
| 打包交付 | wheel 独立安装检查通过，Studio ZIP 与插件资源校验通过 | `python scripts/check_wheel.py`，再按 README 第三节构建。CLI 读取包内样板，丝印冲突数为 13、19、29。GUI 实际启动、插件重导入和双向联动仍待验收。 |
