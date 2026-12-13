# 声称—证据对照表（Claim-to-Evidence）

规则：README / ACCEPTANCE / architecture 中每条关键声称必须能在此表找到证据等级。
等级：**真机**（嘉立创 GUI/CLI 实机轮次）/ **真板离线**（外部真板离线审计）/
**样本**（仓内 3 套脱敏样本，口径限于样本）/ **离线首跑**（无人工真值）/
**自动测试**（离线套件/CI）/ **未实现·待验证**。百分比只在样本口径内成立，
不声称 Precision/Recall/泛化准确率。真板输入哈希与复现命令见
[../evidence/manifest.json](../evidence/manifest.json)，待实机清单见
[../evidence/real-machine-checklist.md](../evidence/real-machine-checklist.md)。
模块级验证等级（L0–L4）登记见 [VERIFICATION-LEVELS.md](./VERIFICATION-LEVELS.md)。

| 声称 | 证据等级 | 依据 |
| :--- | :--- | :--- |
| MCP 工具 20 个 | 自动测试 | 代码 `mcp_server.TOOL_DEFINITIONS`，`scripts/check_docs.py` 校验文档计数 |
| 模型预设 10 家、已实测 2 家（Gemini 8/8、DeepSeek 7/8），其余 8 家未实测 | 样本（固定 3 板 8 任务） | `docs/benchmarks/multi_model_eval_log.json`（哈希入 evidence manifest）；缺省只测当前 `.env` 单 endpoint |
| `lceda-pro` 声称最低 V4.1.70；实机验证 V4.1.123 / V4.1.128；其余未验证 | 真机（两版本） | `bridge/lceda_cli.py` 兼容矩阵单一事实源；低于最低版写回拒绝，未验证版警告放行 |
| 扩展 `engines.eda ^3.2.0` 与 EDA 产品版本是两条轴 | 自动测试 | extension manifest + doctor 兼容矩阵输出 |
| M1 丝印冲突 13→0 / 19→0 / 29→0、标脚 40/40、14/14、8/8 | 样本 | `scripts/run_demo.py` 3 板断言；62/62 为样本内人工核对，非泛化准确率 |
| M2/M3/M4/M5 检出计数（demo 表） | 样本 | demo 输出；注入故障矩阵见 faulty-vs-fixed 对照板 |
| 选择性修复只修选中项、逐项验证、未选中零改动 | 真机（隔离板）+ 自动测试 | 第 5 轮真机；执行令牌绑定批准集（Batch A P0-1） |
| Live Canvas 回滚/锁拦截/`STATE_UNKNOWN` 不谎报 | 真机 | 第 4 轮；`primitiveLock` 官方答复 by design，代码侧拦截为唯一保护 |
| Studio↔插件联动 apply 33/33 `APPLIED_VERIFIED` | 真机（隔离板，2026-12-10） | 第 7 轮；收件箱一圈需重导入新版 `.eext` 后复测 |
| 4 层叠层/角色/换层与真机一致（林海主控板） | 真机 + 真板离线 | 第 6 轮；输入哈希见 evidence manifest（第三方板不整包入仓） |
| 与嘉立创标准叠层模板自动比对 | **未实现** | 工具只解析工程内叠层；第 6 轮为人工核对一致 |
| 6/8 层角色/事件/缝合数字 | 离线首跑，无人工真值 | KiCad 板（antmicro 6L、pinguz97 8L）哈希入 manifest；数字钉在 `tests/test_kicad_6l8l.py`；29 板语料逐板 headline 钉在 `tests/corpus_pins_v2.json`（引擎 a8206e7，opt-in 复跑比对） |
| KiCad ≤7 numeric-net 板语义检查（M3/M4/M5/层角色/缝合） | 离线逐板测量，无人工真值 | `(net <id>)` 按文件声明名解析（a8206e7）；无声明/冲突 id 以合成身份保留并报 PARSER D 类，不猜名；KiCad 丝印未转换，M1 不适用并报 PARSER D 类，M1=0 不等于无冲突 |
| BSD 板回流不完整（LDO 断开、buck 跨分割） | 真板离线 | 外部真板审计；M5 计数含 FAR_CAP 逐电容拆分口径 |
| ECO Diff 视图 | 自动测试，未真机 | 只渲染本次修复 op-log（live canvas_ops / 磁盘 applied_actions），不读第二版板子、不做跨版本对象匹配（跨版本语义 diff 为 L0 明确不做）；`POST /api/studio/diff`，已接 preview/apply 内嵌呈现，provenance 链接板指纹/快照/写回哈希，未真机核对 |
| 约束单 3 张试点（MP1584EN/AMS1117-3.3/ME6210） | 自动测试 + datasheet 出处 | schema v2 出处等级；STM32 单待人工复核未收录 |
| 原理图检查/BOM 门禁判级 | 样本 + 真板离线 + 变异测试 | 林海 5 板 0 发现、BSD U7 脱节；缺外部 BOM 判 UNMEASURED |
| wheel 安装可用（static/web_dist/SOP/约束单齐全） | 自动测试（CI venv 冒烟） | `scripts/check_wheel.py`；Windows GUI 打开待实机 |
| 前端三份副本与 web_dist 新鲜度 | 自动测试 | `scripts/check_frontend_freshness.py` + mutant 测试 |
| Windows 候选包 v0.9.0 | 本机构建与包内资源核对 | `748d4b6` 运行时源码。Studio 与插件前端逐文件比对，干净 venv 安装 wheel 后读取便携包三板。新 GUI 与插件联动待测。 |
| USB HUB 差分建议 | 样本 + 异常边界测试 | `tests/test_real_boards.py` 实测 DP2/DM2 长度差 8.757 mm，阈值 2 mm，超出 6.757 mm。未布线项单列。 |
| demo video | **未录制** | 仅脚本 `docs/demo-video-script.md` |
| 自动更新 | **无** | 侧载 `.eext` 手动重导入，见 `docs/UPGRADE.md`；`check-update` 只比对版本 |
| 官方参考板 RA6E2（Apache-2.0，repo-only 入仓）体检数字 | 真板离线（入仓样本）+ 分支历史原生 DRC | `samples/official_ref/NOTICE.md`；哈希入 evidence manifest（`official-ref-ra6e2`）；原生 DRC 0 违例为分支机器历史记录，待实机复核；不入 wheel、不在示例板 opt-in 清单 |
| `eprj3_example` 官方格式示例 | **未入仓·许可未核实** | 上游无 LICENSE；仅引用条目见 `samples/official_ref/NOTICE.md`，分支期数字本仓不可复现 |
| G0 vs G2 消融 Macro-F1（G2=100%） | 样本（单模型、3 自研板、真值引擎自算） | `docs/benchmarks/ablation_g0_vs_g2.md` 口径横幅；构造必然，非独立真值准确率，不得单独作标题 |
| 原生 DRC 门禁 `--verify-drc`（chamfer/gnd-vias/silkscreen/pin-labels） | 自动测试（mock）+ **待实机** | 隔离临时副本 `PCB_Drc.checkDetailed()` 前后比对、零新增违例、失败快照回滚+SHA-256 校验；仅升级 verification_scope 的 `drc` 一项，连通性/电气功能仍未验证；实机通道需 `LAYOUT_POLISH_ENABLE_EXPERIMENTAL_CLI=1`，本 VM 无 lceda-pro 未实测；selective-fix 未接此门禁 |
| audit CI 门禁 `--fail-on error/warn` 退出码 0/1/2/3 | 自动测试 | 默认 none 恒 0；2=参数/环境错误，3=解析失败 |
| SMT 基础库平替节省估算（`smt-cost`/`analyze_smt_cost`） | 样本 + 自动测试 | 3 样本实测：stm32/current 各 1 组可直替（估算省 ¥20/组）、usb 0 组；目录为 2026-12-07 静态快照、非实时立创数据，输出含 `catalog_snapshot_date`/provenance；条件组不计节省；换料前人工核实库别/封装/引脚 |
| 焊接装配位号图（`assembly`/`generate_assembly_drawing`） | 自动测试 | 离线零外链 SVG/HTML、底面镜像位号正向、1 脚标记、分组清单；可视化辅助，非生产签核，未真机打印验证 |
| Live Sync 只读队列 + 写回委托 mailbox | 自动测试，**真机待验证** | `tests/test_studio_live_sync.py`：写指令 manager/HTTP 双层拒绝、裸 command 拒绝、未登记批次/无令牌拒绝、登记批次+令牌只进 mailbox 队列；插件三份副本无 sync-apply 执行路径。真机联动（推送→状态→重抓）未在本环境验证 |
| M5 多层参考、过孔与模型排序 | 构造多层板 + 样本真实板 + 模拟错误响应 | `tests/test_m5_reference_rules.py`；不会把未知覆盖率写为 0%，不代表已完成 SI/PI 或真实小模型评测 |
| Studio 对象级只读聚焦诊断 | 样本 + 自动测试 | `tests/test_focus_diagnosis.py`；零 LLM 本地确定性查询、跨板/改版隔离校验与双侧高亮，几何证据不等于 SI/EMC 仿真 |
