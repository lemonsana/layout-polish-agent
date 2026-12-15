# 开发进度与会话交接日志（PROGRESS.md）

> **最新进度（2026-12-15 · 审查第三阶段工程化，本地开发版）**：① `services.py` 拆分完成：新增 `service_contracts.py`（`Refusal`、`TransactionOutcome`、`AuditFinishOutcome`、`AuditExitVerdict`、`SnapshotDecision` 等强类型状态 dataclass）、`write_transaction.py`（写回事务/状态快照/板框门禁）、`service_audit.py`、`service_report.py`、`service_writes.py`、`service_selective.py`、`service_tools.py`、`service_workflow.py`；`services.py` 保留兼容门面导出（4710 → 约 1490 行）。② MCP/LLM 写操作统一收口到服务端审批队列 `approvals.py`：模型只传 `operation_id`，禁止任意路径与 `yolo` 标记，预览必须带 execution_token，消费一次性；MCP 工具 20 → 21（新增 `approval_status`），CLI 新增 `approvals list/show/approve/reject/claim/finish`。③ 新增 `scripts/check_docs.py` 校验文档中的测试/模块/MCP 工具/预设计数；CI 增加 Python 3.10 兼容矩阵与 `lceda-pro` 集成 job（无 CLI 明确跳过），并加入 `--update` 生成计数。④ 新增 `tests/test_phase3_approvals_and_contracts.py`、`tests/test_phase3_hardening.py`（批准队列、契约、解析 fuzz、几何属性、并发租约/claim、故障注入）；全量离线 1125 项通过（skipped=77、expected failures=5），`check_docs` 通过。未做真机 GUI/EDA 复测；`video_project/` 保持未跟踪。

> **最新进度（2026-12-15 · 审查第二阶段修复，本地开发版）**：① 解包与路径安全：新增 `path_policy.py`（`ArchiveLimits` 默认单文件 100MiB/总量 300MiB/压缩比 200；`validate_relative_parts` 拒绝 `..`、保留名、尾点/空格；`inspect_archive` 拒绝符号链接/加密条目/重复规范化名并校验目录项；`safe_filename`/`child_path` 约束越界），`parser/epro2_unpacker.py`、`examples_fetch.py`、`studio/workspace.py`、`server/live_snapshot.py` 统一接入；`.epru` 中无 `||`、无 `DOCHEAD` 的坏行记入 degradation，manifest 恒含 degradation。② 统一解析降级：新增 `parser/degradation.py`（`Degradation`/`DegradationReport`，支持合并、`extend`、`from_dict`、`to_dict`、`max_severity`）；`parser/eprj3_loader.py`/`parser/esch2_loader.py` 记录坏行、非对象记录、无头记录等损失，PCB/原理图/工程模型携带 degradation，审计报告输出项目级与逐板 degradation；`geometry2d.open_out` 判板框未闭合时置 `board_outline_status="open"`，丝印/倒角/gnd-vias/pin-labels 等依赖板边的写操作及 selective 写回在写入前返回 `BOARD_OUTLINE_OPEN`（BLOCKED）。③ 优化器：`optimizers/silkscreen_solver.py` 回退后逐层复检、`optimizers/gnd_vias.py` 扇出整段在板内、`optimizers/silkscreen_candidates.py` 候选半径尊重配置且 180°/270° 保持同可读轴、`optimizers/geometry2d.py` 铺铜偶奇孔洞/面积对称性与 `aabb_overlap_area` 对称 margin；新增 `tests/test_phase2_optimizer_fixes.py` 14 项。④ Checker：M5 主地簇选择（通用 GND 优先/排除 PE-ISO 隔离簇/接地焊盘与铺铜计数）与铜禁布区降级为 `GROUND_ISOLATION_INTENT_UNKNOWN`；M4 删除跨层回退并新增 unmeasured/limitations/UNKNOWN 与无证据关系降级；bootstrap pin_map 选择器在多匹配歧义时 `CANNOT_JUDGE`；新增 `tests/test_phase2_checker_fixes.py` 14 项。⑤ `services.py` 退出码把 M4 coupling `UNKNOWN` 计入 warn；新增 `tests/test_phase2_path_and_parser.py` 12 项；全量离线 1107 项通过（skipped=77、expected failures=5）。未做真机 GUI/EDA 复测；`video_project/` 保持未跟踪。

> **最新进度（2026-12-15 · 审查第一阶段修复，已推送 `b655dae`）**：按审查结论修复 5 组问题。① HTTP/令牌：`execution_token.py` 改为 HMAC-SHA256 签名 + 服务端待执行操作登记 + nonce 原子消费，严格绑定比较、密钥与 TTL；`server/app.py` 精确 Origin（loopback 需同端口）、禁用 `*` 通配、EDA 精确白名单、Host 端口校验、握手仅限 loopback 且浏览器需携带 Origin（原生 `jlceda-eext` 除外），不再把令牌注入 HTML/Studio，并移除 yolo 授权通道；Studio dev URL 的令牌移到 URL fragment；`studio/src/api/client.ts` 支持 fragment 并重建 web_dist 与 frontend-manifest，插件 iframe 同步。② 结果状态机/退出码：`services.py` 全 BLOCKED/SKIPPED 判 `FAILED_NO_CHANGES`，`_audit_finish`/`_attach_state_snapshot` 同步 ok/`NO_WRITE`，M3 UNROUTED 计入 error、M4 嵌套 WARN 计入 warn，退出码覆盖 M6/SCH/BOM/CORR/DS/MODULE/PARSER。③ 审计/租约：HMAC v2 事件链 + 尾锚点 + fail-closed 校验 + 锁持有者校验；租约原子创建、损坏识别、`clear_reconciled_lease_and_claims` CAS 对账与 claim 原子发布。④ BOM/KiCad/编码：BOM FAIL 无明细不豁免、DNP 全解释才 PASS、`_lcsc_warnings` 缺列安全；KiCad 反向 `gr_rect` 归一 min/max；`epcb2_writer`/`eprj3_loader` 严格 UTF-8（BOM 可接受），非法序列抛 ValueError。⑤ 新增 `tests/test_phase1_regressions.py` 24 项；全量离线 1066 项通过（skipped=76、expected failures=5），前端构建与新鲜度通过。未做真机 GUI/EDA 实测；`video_project/` 保持未跟踪。

> **最新进度（2026-12-13 · Studio 审计日志入口）**：侧边栏新增「审计日志」页（`AuditLogPanel`，显示接线 only）。引擎 `AuditLog.list_events_for_project` 跨指纹文件合并当前工程事件（指纹按板内容哈希、写回后变化，历史碎片化——按 boards_before 板路径 / live uuid 归属合并，无关工程与 no-project 共享桶不入），逐文件哈希链校验、篡改明示 broken_at，读取时二次脱敏；服务端只读 `GET /api/studio/audit-log`（token 守卫，无写端点）。插件三份副本不加此 UI（Studio 显示面，避免第四维护面）。`tests/test_studio_audit_log.py` 7 项；GUI 点击流 pending-live。本地提交未推送。

> **最新进度（2026-12-12 · Stage 3-3 Live Sync 安全版，分支集成收口）**：`server/live_sync.py` 会话注册表 + 只读指令队列（仅 `navigate`/`capture_snapshot`；`apply_canvas_ops` 等写指令在 manager 层明确拒绝 `WRITE_COMMAND_REFUSED`）。`POST /api/live/sync/apply` 只委托既有 mailbox（预演登记批次 + payload hash + 执行令牌 + 冻结检查 + 审计 + 插件端确认），裸 command 预演后直写被拒；无旁路通道。Studio 工作区新增 LiveSyncPanel（连接状态/加载/重抓，无写按钮）；插件三份副本（dist 入口、server static、iframe 由 build_eext 同步）新增只读 sync 轮询，未知/写 kind 报失败绝不执行。分支的 Studio 直写接线（handleApplyToJlceda/定位按钮）与插件 apply 执行、铺铜警告降级均丢弃——今日 mailbox 联动与「要求重铺铜但 API 缺失即拒绝」为准。Live Sync 真机行为 pending-live（本环境无 GUI，未验证）。Stage 3 三步完成，本地提交未推送。

> **最新进度（2026-12-12 · Stage 3-2 Studio 前端接线）**：T7 工具进当前 Studio：图标栏新增「SMT 降本与装配图」页（`T7ToolsPanel`，显示接线 only，引擎走 `POST /api/studio/smt-cost` 与 `/api/studio/assembly-export`，导出落 report 目录经 `/reports/<token>` 预览/下载）；视口新增底面镜像（位号反补偿正向 + BOTTOM VIEW (MIRRORED) 徽标、光标/聚焦坐标镜像校正）与洋葱皮对比（旧丝印红灰/新丝印黄绿/位移矢量）。分支 web_dist 未采用，`npm run build`（tsc 干净）重建 + freshness manifest 更新。插件三份副本不加 T7 UI：SMT/装配图为 Studio 显示面，插件经 API 即可达，避免三份副本再增一面（维护规则）。Live Sync 安全版为下一步。

> **最新进度（2026-12-12 · Stage 3-1 T7 引擎提取）**：自 `feat/studio-sync-t7`（基线 2026-12-07）提取 SMT 基础库平替顾问（`checkers/smt_catalog.py` 静态目录快照 2026-12-07 + `smt_parse.py` 几何严校验 + `smt_cost.py`）与交互装配位号图（`report/assembly_{data,svg,html,drawing}.py`），适配当前 main：多板工程走 `board_select` 配对原理图、未配对只用 PCB 属性并标注`schematic_pairing`（不用 merged 原理图）；目录时效/provenance 进输出，条件组不计节省；装配图默认写当前目录、MCP 要求显式 `out`。CLI `smt-cost`/`assembly` + MCP `analyze_smt_cost`（只读）/`generate_assembly_drawing`（只写 out 文件），MCP 18→20。Studio 前端接线与 Live Sync 安全版为后续两步。

> **最新进度（2026-12-12 · 聊天范围）**：`codex/release-ready` 已在 `a395218` 整改队列上增加单板位号丝印范围、只读建议与预演确认。Windows 真机环境全套 820 项，749 通过、71 跳过，无失败。GitHub `main` 仍为 `2a6fb03`，下方暂停记录为历史状态。

> **最新交接（2026-12-12 · 整改队列，已暂停）**：GitHub `main` 已推至 `2a6fb03`，Windows / Ubuntu [CI 均通过](https://github.com/lemonsana/layout-polish-agent/actions/runs/48941517285)。后续整改队列仅在 `codex/release-ready` 本地提交，未发布。继续时请使用此工作树，不覆盖原工作区。`agent/recommender.py` 按风险排序、按差分对阈值给建议，单列耦合告警；`studio/geometry.py` 保留全部跨缝点，`studio/src/review.ts`、`ContextDrawer.tsx`、类型与构建产物支持分组和证据定位。`tests/test_review_queue.py` 与 `tests/test_real_boards.py` 覆盖回归，离线 811 项中 738 通过、73 跳过，前端构建和新鲜度检查通过。尚未做 GUI 联动复测，旧便携包不含本轮功能。等用户更新后再继续。

> **2026-12-12 交付复核**　基于远程 `9dcdfce` 恢复 13 个补丁，树哈希 `23b3c91bd8a14d5023b2f8047e765d1e12a41874`。Windows 交付修复和 M4 建议修正已在 `codex/release-ready` 提交，运行时基线 `748d4b6`。本轮未发布 GitHub Release。下方日期较早的记录仅供追溯。

> **当前状态（2026-12-11，Batch E 收口）**：MCP 工具 18 个；模型预设以代码为准共 **10 家**（已实测 2 家，其余 8 家未实测，多模型复测延期约一个月）——下文历史条目中「12 家预设」是当时记录、已被核实更正，勿当现状引用。兼容矩阵：`lceda-pro` 声称最低 V4.1.70，实机验证 V4.1.123/V4.1.128。6/8 层为 KiCad 离线首跑、无人工真值。声称—证据对照见 [CLAIMS.md](./CLAIMS.md)，证据包见 [../evidence/README.md](../evidence/README.md)。历史条目保留原样以便追溯，不回写。

> **新会话开场指令**：直接告诉 AI「先阅读 `docs/PROGRESS.md` 和 `docs/architecture.md`，然后开始推进下一个目标模块」。

---

## 1. 当前总体状态

- **当前版本**：`v0.9.0`（已完成 **Phase 1 · 双轨协同独立桌面工作台 `LayoutPolish Studio` MVP + Qoder 悬浮胶囊 / VS Code / Obsidian 极简 UI 重构 + 零黑框双击运行 Windows `.exe` 打包器**：`FloatingRail` 悬浮圆角胶囊导航 + 单一可折叠 `ContextDrawer` 工作区 + 浅色/Obsidian 深色双主题 + 原生文件夹/文件对话框 + `scripts/build_studio_exe.py` 一键生成 `dist/LayoutPolishStudio.exe`，完整保留 `.eext` 实时直连与 CLI/MCP 能力）
- **实测环境**：`JLCEDA Pro 4.1.123.e61f456f`（Windows，Python `3.13.4`）
- **仓库地址**：https://github.com/lemonsana/layout-polish-agent
- **赛事立项状态**：已在立创开源平台提交立项申请（当前状态：**审核中**）

---

## 2. 已完成里程碑

- 2026-12-12 在 Windows 上用全新 Git 检出验证 LF 与证据哈希，重建 Studio、插件和 wheel。USB HUB 的 `DP2/DM2` 线长差为 8.757 mm，按 2 mm 阈值报告超出 6.757 mm。未布线的网络单独提示确认连通。

- [x] **合并部署：插件窗口大小记忆 + D-STUDIO-EXE-01 + 快照去重/删除/按 active PCB 加载（2026-12-10 晚，用户 23:30 确认窗口可用后授权部署）**：三项离线已修、未推送的工作一次推上远程 `origin/main`（快照推送法，本地栈 `f757794`、`c6c733a`、`22edbd5`、`e697563`、`6dea99e`、`98eba10`、`70aad2f`、`ea44753`、`26d0fd7`、`0609d5b`、`e47b7c8`）：①插件工作台窗口大小记忆（`readWindowGeometry` 未 await 异步存储导致总回默认 765×655；三拷贝同修，29/29 新测试）；②D-STUDIO-EXE-01（计划任务启动时 `tempfile` 无可用临时目录致 WebView2 初始化失败；显式 `storage_path` + exe 目录回退；新 exe 7,222,121 字节，23:12 计划任务启动拉起 4–6 个 msedgewebview2 进程，用户 23:30 确认窗口正常）；③快照去重/删除/加载错板（内容指纹去重、启动自动合并、`DELETE /api/live/snapshots/<id>`、加载时缺省 `pcb_index` 改走快照 `active_pcb_index`，不再总开 0 号 USB 小板；16/16 新测试，全量离线 406 OK）。部署步骤：推远程 → Windows 拉取 → 重启桥接（启动合并 6 条电源板快照为 1 条）→ 重打 `.eext`（窗口大小 + 推送按钮忙态）并重装 → 重打 exe（含新前端）→ 真机验证（加载主控板显示 84 器件、去重、删除、窗口大小）。详见 `~/workspace/studio-phase2/COMBINED-DEPLOY.md`。
- [x] **Studio Phase 2 · 插件双向联动（2026-12-10，已推送，远程 HEAD `5ec0318a`）**：桌面端自动接管同版本本地桥接（`127.0.0.1:8765`，读受限状态文件令牌，退出不关接管的桥；旧版走 `start_bridge_background` 重启升级；无桥接才自起）；新增桥接收件箱 `/api/live/link/*`（`live_link.py`，`live_link.json` 原子持久化）：插件一键「推送到 Studio」（复用现有快照抓取+上传），Studio「Live Canvas 联动」区加载 `live:<snapshot_id>`、预演后点「应用到嘉立创画布」/「在嘉立创中定位」发请求入队，插件工作台 2 秒轮询取回并调既有 `liveApplyCanvasOps` / `navigateToCoordinates` 执行（不重写应用路径；服务端再拦 `create_vias`；`STATE_UNKNOWN` 冻结；回执 `APPLIED_VERIFIED` 才报成功）。详见 `~/workspace/studio-phase2/REPORT.md`。新套件 `tests/test_studio_phase2_link.py` 26/26，`test_live_canvas_fix` 18/18（含三拷贝门禁扩展），demo 16.197s 全 true，快速离线 359 tests OK，全量离线（待填）。回归修一真 bug：link 测试多重 `mock.patch` 同目标时 `tearDown` 须倒序停用，否则残留 mock 会让后续套件误认裸 socket 为健康桥接。**真机验证已做**（2026-12-10，详见 `~/workspace/studio-phase2/VERIFY-WINDOWS.md`）：画布一圈走通（推送→加载→预演→应用 `APPLIED_VERIFIED` 33/33），收件箱一圈未闭合（旧版 `.eext` 无轮询器，需重装）；发现 D-S2-01/02/03，修复见下一条。
- [x] **Studio Phase 2 缺陷修复 D-S2-01/02/03（2026-12-10，已推送，远程 HEAD `62baae9`）**：D-S2-01（P2）Windows 下 `start_bridge_background` 改走 WMI `Win32_Process.Create`（PowerShell `-EncodedCommand`，UTF-16LE base64，避免含中文路径的脚本文件被 GBK 误读；不传会话令牌，桥接自生成令牌进受限状态文件），逃出 sshd 作业对象、会话关闭后存活，WMI 失败或需固定令牌时回退原有 detached `Popen` 并在结果里报 `wmi_fallback_reason`，日志进 `bridge_<port>.log`；D-S2-02（P2）快照登记持久化到 `snapshots.json`（与 `live_link.json` 同款原子写+损坏备份），重启后恢复同一批 snapshot id，无登记文件的旧快照目录按单板启发式从磁盘重建；D-S2-03（P3）`studio_preview` 对 live 工程复用与 `_respond` 同一套盖章（`_stamp_live_canvas_ops` 抽出共用）：`canvas_ops.pcb_uuid`/`batch_id`/`payload_hash` 由登记快照填入并注册批次、挂起时 pin 快照，预演 ops 可直接提交进收件箱。未改 M1–M5 与 `samples/`。新套件 `tests/test_studio_phase2_fixes_s2.py` 11/11，demo 16.522s 全 true（3/3 板，M1 13→0/19→0/29→0，标脚 40/40、14/14、8/8），快速离线 370 tests OK（skipped=55）；2 层板输出与 `bd24eac` 基线逐值一致、HTML 报告除路径/时间戳外逐字节一致。详见 `~/workspace/studio-phase2/FIXES-S2.md`。**已验证（2026-12-10 真机复测，详见 `~/workspace/studio-phase2/U-S2-01-RETEST.md`）**：U-S2-01 两次确认存活——`bridge start`（`spawn_method: wmi`）后断开 SSH 再连回，pid 35140 与重启后的 pid 46776 均原样存活、health 200（WMI 起的 cmd 包装进程与 pythonw 服务进程均在会话 0）；D-S2-02 真机确认——重启前后 7 个快照 id 逐项相同，`snapshots.json` 磁盘文件已生成。**D-S2-03 真机复测亦已验证（2026-12-10，详见 `~/workspace/studio-phase2/D-S2-03-RETEST.md`）**：Windows（HEAD `62baae9`，桥接 pid 46776）上对隔离板快照 `live_20261210_194753_43ae5a45` 调 `POST /api/studio/preview`，`canvas_ops.pcb_uuid` 为 `612215aa12c7da22`（与快照一致）、`batch_id` 为新 32 位 hex `24188aa5…7713`、`payload_hash` 为 64 位 hex、`modify_attributes` 33 条、冲突 29→0；提交 `POST /api/live/link/apply` 返回 `status: "queued"`（请求 `1c7fafc6…03c9a9`，复查仍为 queued、result null，未认领未执行）；收件箱一圈仍待用户重装新版 `.eext` 后由轮询器自主闭合。
- [x] **Studio .exe 重打包（2026-12-10 晚，未推送）**：用户问新版 Studio 在哪——此前只有 12 月 6 日旧版 exe（`dist\LayoutPolishStudio\LayoutPolishStudio.exe`，7,077,451 字节），Phase 2 代码已入库但无人重打。本次在 Windows 上跑 `python scripts\build_studio_exe.py --skip-frontend-build`（Python 3.13.4，PyInstaller 6.22.3，约 60 秒，退出码 0，PE Subsystem=2 GUI），新 exe **7,215,388 字节，2026/12/10 21:14**，原地替换旧版（旧版未保留；旧版便携 ZIP 未重打）；`_internal` 内新版 web_dist 与 `WebView2Loader.dll`（x64/arm64/x86）均在。桥接（pid 46776）全程健康，`/api/health` 200（`studio_ui_ready: true`）、`/studio` 200。**新缺陷 D-STUDIO-EXE-01（P1）**：打包好的 exe 在交互式会话中启动后进程存活、无窗口、2–3 分钟内 0 个新增 msedgewebview2 进程（两次复现）；同一台机器用源码跑 `launch_studio(use_browser=False)`，1 秒内拉起 6 个 msedgewebview2 进程。最可能根因：冻结环境下 pywebview 窗口路径抛错/阻塞后静默降级，进程停在浏览器等待循环里（窗口化 exe 无 stderr，失败不可见；Edge 在装但 `--app` 窗口也未出现）。12 月 6 日冒烟只验了 HTTP 面，未验证窗口，该缺陷可能首版即有，非 Phase 2 回归。下一步：给 exe 加控制台调试构建或把 except 分支异常写日志文件后再验证，勿凭猜测改打包参数。详见 `~/workspace/studio-phase2/STUDIO-EXE-BUILD.md`。另记：`Start-Process` 从 SSH 启动该 exe 会卡住 5 分钟以上无输出（两次），`cmd /c start` 与计划任务 `/it` 可绕过。
- [x] **D-STUDIO-EXE-01 修复（2026-12-10 晚，未推送）**：根因两层，均有实证——①计划任务启动时 Python `tempfile` 找不到任何可用临时目录（调试版控制台原样打印 `[Errno 2] No usable temporary directory found in [...Temp, ...Temp, ...Temp, C:\WINDOWS\Temp, c:\temp, c:\tmp, \temp, \tmp, C:\WINDOWS\system32]`；触发点 pywebview 6.2.1 `winforms.py:757` 的 `tempfile.TemporaryDirectory().name`；不是 ACL 问题，`icacls` 显示用户账户对 Temp 有完全控制、SSH 会话里可写；为何冻结 exe 用不了 Temp 尚未定论，火绒拦截与计划任务令牌无 profile 均只是候选解释，勿当事实），②降级用的独立无框 Edge/Chrome 窗口同样不出现（用户确认；整个 fallback 运行期间从未见 `msedge.exe` 进程）。修复：`diag.py`（新，文件日志 + 可写性探针 + exe 目录回退）、`launcher.py`（显式 WebView2 `storage_path`，先探测 `%LOCALAPPDATA%\LayoutPolish\webview2-data` 再 `<exe 目录>\webview2-data`，均不可写才沿用旧行为；`tempfile.gettempdir()` 抛错时回退 `<exe 目录>\.layout_polish_tmp`；`webview.start()` 20s/60s 看门狗写主线程栈——停在 `thread.Join` 即窗口正常打开；fallback 加命令/pid/存活日志）、`build_studio_exe.py` 加 `--console` 调试构建；新套件 `tests/test_studio_exe_diag.py` 14/14。**验证（2026-12-10 23:12，计划任务）**：新 exe **7,222,121 字节，2026/12/10 23:09:21**；diag 日志证实 Temp 回退与 exe 目录 `webview2-data` 生效，23:12:02–03 拉起 4–6 个 msedgewebview2 进程（此前失败运行为 0 个），主线程停在 `winforms.py:834` 的 `thread.Join(500)`（消息循环运行中 = 窗口已打开的正常状态），exe pid 37972 留待用户目视确认——**窗口肉眼可见与否仍待用户本人确认，勿以进程状态代替**。另：用户 22:34 双击同一 exe 已确认窗口可用（缺陷与启动上下文有关，非 exe 本身坏）；`MainWindowHandle` 不是窗口指标（用户可用的 pid 35776 同样为 0）。详见 `~/workspace/studio-phase2/STUDIO-EXE-WINDOW-FIX.md`。本地提交 `6dea99e`、`98eba10`、`70aad2f`、`ea44753`、`26d0fd7`，未推送；火绒对探针 `schedule-temp-probe.ps1` 的 Worm/DTStealer.B 报警已核查为误报（已逐字读过脚本，仅建计划任务跑 temp 探针），探针脚本与计划任务已全部清理并核查，今后探针内联执行、不留文件。
- [x] **选择性修复（`selective.py` + `services.run_selective_fix`，2026-12-10，未推送）**：每条 M1–M5 检查结果有稳定 `finding_id`（对象 ID 派生，不靠自然语言）；`list_findings` / `run_selective_fix` 为 CLI、Studio/Bridge、MCP 的唯一统一入口；执行前重读预检（PCB 指纹变化整批阻止、目标存在/变化/锁定/依赖与冲突逐项核对）；仅执行已选项（优化器 allowlist + 纵深防御授权断言 + 修复后重读对账，未选中问题无故消失即报授权违规）；逐项状态 `APPLIED_VERIFIED / APPLIED_UNVERIFIED / FAILED / BLOCKED / SKIPPED`；`request_id` 幂等（重复提交返回 `replayed: true`）；`cancel_after` 中途取消；一键修复原样保留；Live Canvas JS 零改动。新增 `tests/test_selective_fix.py` 18 测试覆盖任务书 12 项；demo 16.643s 全 true，fast offline 175 测试 226.341s OK，full offline 175 测试 307.763s OK。本地提交尚未推送（`git push` 无凭据，connector `push-files` 审批超时，远端 head 仍为 `1806038`，待用户批准后重试）；**真 EDA 重验尚未做**（用户电脑已关机，待开机后补做：Live 多批 canvas_ops 端到端、`lceda-pro format validate` 门禁等）。详见 `~/workspace/selective-fix/REPORT.md`。
- [x] **CLI 桥接层（`bridge/lceda_cli.py`）**：打通 `doctor`、`mode query`、`session list`、`format validate`、`open --headless`、`session close --destroy`、`invoke`。
- [x] **格式解包与安全读写层（`parser/`）**：
  - 完成符合官方 `TYAxisDirection` 规范的 `.epro2 → .eprj3` 解包器与自动脱敏；
  - 完成 `.eprj3` 多 `DOCHEAD` 最终一致性 `ticket` 合并解析、封装世界坐标焊盘计算（含旋转角 `PadWorld.angle`、`DEVICE → FOOTPRINT` 安装孔回退解析、独立 `STRING` 丝印与走线/丝印锁定状态 `locked`）；
  - 完成通用 `.epcb2` 安全增量写回器 `Epcb2Writer`（`parser/epcb2_writer.py`）：原样保留非 PCB 块与未改行、递增 `ticket` 并保留 `firstTicket`、唯一 16 位 hex ID 分配、可选 `TEARDROP` 级联墓碑删除、写前字节级快照备份 + 原子 LF 落盘 + `lceda-pro format validate` 零新增 ERROR 门禁 + 校验失败自动回滚；
  - 完成 `.esch2` 原理图网表解析器（`parser/esch2_loader.py`）：遵循官方 `easyeda-eprj3-format` 与 `TYAxisDirection` 规范解析 `SYMBOL`/`DEVICE`/`SCH_PAGE`、合并多部件器件（如 `LM324PWRG.1..4`、`STM32F405RGT6.1..2`）、并查集还原导线/T 节点/网络标签/电源端口/`Short-Symbol` 连通关系与 `RECT`+`TEXT` 原理图功能框注释；3 套真实工程命名网表与 PCB `PAD_NET` 100% 一致；
  - 导出并脱敏 3 套真实公开测试工程（`stm32f405_board`、`current_0_20ma_board`、`usb_hub_board`，隐私扫描 0 残留），实测无头打开/关闭通过。
- [x] **v0.1 体检基线 + M1/M2 写回优化 + M3 拓扑体检（`checkers/` & `optimizers/`）**：
  - **M1 丝印 2D 碰撞扫描 + 全局无碰撞自动排版求解器与安全写回**（`optimizers/silkscreen_grid.py` + `optimizers/silkscreen_candidates.py` + `optimizers/silkscreen_solver.py` + `optimizers/silkscreen.py` + `cli.py silkscreen` 子命令）：统一 2D 障碍物空间哈希网格（旋转焊盘精确 SAT、圆形过孔、圆角/多边形板框内含检测、独立 `STRING` 固定丝印、锁定丝印与器件本体包络），多目标候选位评分（贴近所属器件、归属无歧义、避让其他器件本体、0°/90° 朝向与嘉立创字高/线宽规范、安全余量与最小扰动）+ MRV 贪心初始化 + 模拟退火（SA）+ 1-opt/2-opt 局部修复与残余冲突活网扩展，经 `Epcb2Writer` 走快照备份 + `lceda-pro format validate` 零新增 ERROR 门禁写回；3 套真实工程冲突总数全部归零（下降 **100%**），并通过实机 `lceda-pro open --headless` 复验；
  - **M1 排针/接口功能丝印自动生成与安全写回**（`agent/pin_semantics.py` + `optimizers/pin_labels.py` + `cli.py pin-labels` 子命令）：结合 `.esch2` 器件型号/对端芯片引脚/原理图功能框标题与可选 LLM（默认 `Google-Gemini`，无 Key 自动离线回退）提炼简洁功能丝印（如 `GND`/`3V3`/`5V`/`SCL`/`SDA`/`SWDIO`/`SWCLK`/`IOUT`/`VIN`），复用 `SilkscreenObstacleMap` 避让焊盘/过孔/板框/已有位号与丝印，按 `TPcbString` 规范经 `Epcb2Writer` 写入 `STRING` 丝印并过快照 + `format validate` 门禁；3 套真实板共 62/62 排针引脚 100% 准确无碰撞写回并通过无头打开复验；
  - M2 直角/锐角走线精准检测 + **安全 45° 自动倒角写回**（`optimizers/geometry2d.py` + `optimizers/chamfer.py` + `cli.py chamfer` 子命令）：精确 2D 线段/旋转焊盘/过孔间距预检、自适应回退切边尺寸搜索、串联拐点实时坐标联动、自动跳过焊盘/过孔锚点/多分支 T 节点/锁定走线/短线/狭窄冲突区并输出结构化原因；已在 `usb_hub_board` 真实工程和注入故障矩阵上通过 `lceda-pro format validate` 与无头打开复验；
  - M3 **IC 去耦电容空间距离 + BFS 铜线图拓扑防串接 + GND 过孔距离检查**（`checkers/power_graph.py` + `checkers/decoupling.py` + `cli.py audit --max-gnd-via-mm`）：构建焊盘/过孔/T 节点/交叉点精确切分铜线图与铺铜桥接、三级物理电源源头自动识别（内层/大面积电源平面、两轮递推稳压/电感/接口源头、连通分量结构回退 + `power_source_hints`）、基于阻断 BFS 的「电源主干→IC 引脚→电容」顺序反转检测（`REVERSED_ORDER`）与多电容串联检测（`DAISY_CHAIN`，放行并联星型与 4 层独立电源平面过孔）、同网络电容 GND 焊盘到最近地过孔距离检查（`GND_VIA_TOO_FAR` / `MISSING_GND_VIA`，自动区分 `AGND`/`DGND` 并豁免通孔电容），同时修正 `USB*` 连接器误判为 IC 及 LDO 输出脚误判为负载脚的问题；
  - M4 **规则 + `.esch2`/AI 语义隐式差分对识别、运放模拟对去误报与物理线长差（Skew）精确核算**（`agent/semantic.py` + `checkers/diff_pair.py`）：自动识别 `PA12`/`PA11`、`NET_1`/`NET_2` 等隐式命名 USB/CAN/RS485/ETH 差分对（含串联匹配电阻跨段追踪），精准剔除 `current_0_20ma_board` 运放/电流检测放大器 `IN+`/`IN-` 误报，实测识别 `stm32f405_board` 隐藏 USB 差分对 `PA12/PA11`（26.439mm / 26.452mm，Skew 0.013mm），构造矩阵识别率 100%、线长差误差 <0.01mm；
  - M5 **多地系统与 DCDC/LDO 电源模块地回流平面 2D 几何体检**（`checkers/copper_index.py` + `checkers/power_plane.py` + `checkers/ground_plane.py` + `agent/domain_semantics.py`）：解析 `.epcb2` 真实 `POURED`（`10 mil` 单位实铺铜多边形与挖空洞）及 `REGION` 铜禁区，构建空间哈希 2D 铜皮索引；自动识别 DCDC（`SY8089AAAC`/`MT3608B` 等）与 LDO（`TLV75733PDBVR`/`LP5907MFX-3.3` 等）及其功率电感、续流二极管、输入/输出电容与散热焊盘，核算参考层 GND 覆盖率、输入→芯片→输出地回流连续性与就近 GND 过孔；精确线段-多边形交点检出跨地分割缝（`AGND`/`DGND`/`PGND`）与参考层缝隙走线，并在统一地混合信号板（如 `current_0_20ma_board`）中检出模拟链路与开关电源混排风险且明确提示“保持统一地而非盲目割地”；
  - **独立可视化 SVG/HTML 红线诊断与前后对比报告**（`report/svg_renderer.py` + `report/html_report.py` + `cli.py report`）：纯 Python 标准库零外部 CDN 生成独立 HTML5+SVG 报告，渲染真实板框/挖槽/禁布区/多层实铺铜/走线/焊盘/过孔/丝印与 M1–M5 红线高亮，支持图层开关、滚轮缩放拖拽、`--compare-after` 双栏前后对比视图（含 M1 挪位/标脚与 M2 倒角变化高亮）及逐项整改清单。
- [x] **CLI Agent 编排与多厂商模型接入（`services.py`、`agent/llm_client.py`、`agent/recommender.py`、`cli.py`）**：
  - 保留 `services.py` 确定性高层编排与 `agent/recommender.py` 零幻觉整改建议生成器；
  - 将 `Google-Gemini`（默认 `gemini-3.5-flash-lite`，兼容 `GEMINI_API_KEY` / `GOOGLE_API_KEY` 及可选 `GEMINI_MODEL` / `GEMINI_BASE_URL` 覆写）设为默认推荐案例模型，并在 CLI 提供 `layout-polish test-model` 与 `layout-polish advise` 命令；
  - 升级 `agent/llm_client.py` 扩展至 **12 家**兼容 OpenAI 接口厂商预设（`Google-Gemini`、`DeepSeek`、`Alibaba-Qwen`、`Zhipu-GLM`、`Moonshot-Kimi`、`ByteDance-Doubao`、`MiniMax`、`SiliconFlow`、`OpenRouter`、`OpenAI`、`Groq`、`Ollama-Local`），新增厂商别名、本地服务快探 `probe_local_service()` 与全链路 `redact_secrets()` 零密钥脱敏；
  - 新增 `agent/eval_tasks.py`、`agent/eval_matrix.py`、`scripts/eval_models.py` 与 CLI `layout-polish eval-models` 子命令：在同一 Git Commit 与固定 3 套 `.eprj3` 真实工程上构建 8 项结构化 JSON 评测任务及确定性校验器，自动生成零密钥脱敏日志（`docs/benchmarks/multi_model_eval_log.json`）与 Markdown 对比表（`docs/benchmarks/multi_model_eval.md`）；
  - 新增 `eext_pack.py`、`scripts/build_eext.py`、`cli.py build-eext`、`cli.py serve`、`cli.py bridge {start,stop,status}`、`server/app.py`、`server/lifecycle.py`、`server/static/`、`agent/intent.py`、`agent/summarize.py` 与 `extensions/layout-polish-eext/`（v0.8.0 居中独立浮动类 Claudian 弹窗工作台 + 按需轻量本地桥接，无开机自启后台、无桌面强分栏，集成官方顶层丝印 `#FFCC00` 矢量笔画字体绘制的重叠 `R1`/`C1` 图标，全量接入 M1–M5、标脚、SVG/HTML 对比报告、AI 改板建议、12 家模型配置与 T6 横评展示）。
- [x] **代码审计与工程化改良（P0 / P1 / P2 全部落地，全量测试 96/96 通过）**：
  - **P0 · 安全加固、写回防覆盖与工程卫生**：本地桥接随机 `session_token` 与 `X-LayoutPolish-Token` 恒定时间鉴权、移除 `Origin: null`/`file://` 无条件放行与受限状态文件；`Epcb2Writer` 新增活跃 EDA 会话检测与 M2 倒角重建铺铜提醒并联动前端醒目展示；移除 `lceda_cli.py` 硬编码本机路径改为环境变量 + 注册表 + 跨平台探测；清理 `samples/` 残留备份并还原测试脏文件。
  - **P1 · PCB 物理建模补全与 M1/M2/M4 引擎深化**：`eprj3_loader.py` 补全铜层 `ARC` 弧线走线解析（弧长 + 折线离散）与 `FOOTPRINT` 封装丝印/装配外框解析；`silkscreen_grid.py` 改用真实封装外框包络、比例字符宽度估算与阻焊/安装孔余量；`diff_pair.py` 清理死代码 `DIFF_PATTERNS`，落地协议分级 Skew 阈值、源到终主路径/跨串联电阻测长与并行耦合度检测，并在 `svg_renderer.py` 高亮解耦分叉段与铜层圆弧；`chamfer.py` 引入 2D 空间哈希、异网 `POURED`/板框/禁布区预检并输出 `affected_pours`。
  - **P2 · MCP Server 生态化、多步编排与模块化重构**：新增零依赖标准 stdio JSON-RPC 2.0 `mcp_server.py`（`layout-polish mcp` / `layout-polish-mcp`，暴露 9 项标准工具，写回默认 `dry_run=True`）；`intent.py` 与 `services.py` 新增多步工作流规划/流水线执行与多 PCB 工程分板/汇总报告支持；`checkers/power_plane.py`（934 行）按职责拆分为 `power_plane_models.py`、`power_module_audit.py`、`split_plane_audit.py`、`domain_mixing_audit.py` 并保持兼容聚合导出；新增 `tests/test_mcp_server.py` 与 4 层高密板基准测试 `tests/test_four_layer_benchmark.py`（全量 M1–M5 实测 96.5 ms）。
- [x] **v0.9.0 画布直连实时修改模式（Live Canvas Mode）**：
  - 经 `lceda-pro doc api` / `doc format` 与 JLCEDA Pro V4.1.123 无头实机逐项核实全部 `eda.*` 接口签名、数据原点坐标系、`EAlign ↔ EPCB_PrimitiveStringAlignMode`（`1..9`）映射与 `beginCommandGroup(name) → { groupId }` / `commitCommandGroup(groupId)` / `rollbackCommandGroup(groupId)` 契约；
  - 新增 `src/layout_polish/optimizers/canvas_ops.py` 并在 M1 `silkscreen`、M1 `pin-labels`、M2 `chamfer` 中输出确定性 `live-canvas-ops-v1` 结构化 `canvas_ops` 清单（含 ID + 位号/原端点几何兜底标识与 `rebuild_pours` 标志），同时为 M1 碰撞明细补充精确 `(x_mil, y_mil)` 坐标；
  - 新增 `src/layout_polish/server/live_snapshot.py`（`LiveSnapshotManager`）与受 `X-LayoutPolish-Token` / Origin 白名单 / 体积上限（`413`）/ `.epru` 解压炸弹门禁保护的 `/api/live/snapshot`、`/api/live/snapshots`、`/api/live/cleanup` 接口：支持 `.epro2` base64 受控临时目录解包 + 活跃 PCB UUID/名称精确匹配、`getDocumentSource` + `getDocumentFootprintSources`（及空封装时组件焊盘回退合成）降级组装，并在桥接停机与 LRU 淘汰时自动清理临时目录；
  - 升级 `extensions/layout-polish-eext/dist/index.js` 与 `src/layout_polish/server/static/`（`index.html`、`style.css`、`renderers.js`、`app.js`）：提供置顶选项「当前画布（实时直连）」（完整保留本地 `.eprj3` 磁盘模式）、iframe 直调 + `sys_MessageBus.rpcService` 双通道容错、单命令组原子应用（支持 `Ctrl+Z` 撤销、异常自动回滚、M2 可选自动 `rebuildAllCopperRegions()`）、应用后自动复抓支持一键生成前后红线对比报告，以及 M1–M5 告警明细点击即调用 `navigateToCoordinates(x, y)` 居中跳转画布；
  - 升级版本至 `v0.9.0` 并打包生成 `dist/layout-polish-agent_v0.9.0.eext`（同步 `extensions/layout-polish-eext/iframe/index.html`），新增 `tests/test_live_canvas.py` 并补充 `tests/test_bridge_and_ui.py` / `tests/test_eext_extension.py`，全量测试全部通过且经 JLCEDA Pro V4.1.123 实机闭环验证单命令组 M1+M2+铺铜重建与单步 `Ctrl+Z` 完整撤销。
- [x] **Live Canvas 红队修复（2026-12-09，LC-01~LC-14）**：针对 2026-12-08 红队审计的 14 个已确认缺陷（2 P0 + 8 P1 + 4 P2）做修复，审计时 Node 故障注入 18 项仅 5 通过 / 13 失败；修复后重跑同一套故障注入（`live-canvas-fix-verify/`，驱动真实提取的 `dist/index.js` 的 `liveApplyCanvasOps`）**18/18 通过**，Python 红队服务端契约 11/11 通过（改写为断言修复后行为）：
  - **P0 · LC-01 过孔静默丢弃**：三处实现解析阶段遇 `create_vias` 直接抛错拒绝（“当前 Live Canvas 不支持实时创建过孔，请改用磁盘写回”），绝不 `ok:true`、绝不静默丢弃；`pcb_PrimitiveVia.create` 是否存在、签名如何尚未经 `lceda-pro doc api` 核实，禁止凭记忆拼签名实现，待 Windows 端核实后再补实现循环并计入 `counts.created_vias`；
  - **P0 · LC-02 回滚失败被吞**：回滚返回值/异常全部捕获并重读验证（仅校验本批实际修改过的目标与新建图元是否恢复/删除）；失败或无法确认时抛错标记 `STATE_UNKNOWN` 并冻结后续应用，绝不输出“已自动回滚”；
  - **P1 · LC-03** `poursRebuilt` 改为 `counts.rebuilt_pours > 0` 才为真，`rebuild_pours=true` 但 API 缺失时直接抛错拒绝提交；**LC-04** 锁定丝印解析阶段抛错 abort 整批（与锁定走线一致）；**LC-05** 直接 ID 命中与位号兜底均校验旧坐标（复用走线 `ptDist` 容差），不符即拒绝误改；**LC-06** 每次 `modify` 前重读复核目标坐标/锁定态，不一致 abort 整批并回滚；**LC-07** `canvas_ops` 带 `pcb_uuid`（Bridge 从快照 `active_pcb_uuid` 盖章），应用时 `begin` 前后两次比对，`_match_active_pcb()` 多板无精确匹配时抛错而非默认首板；**LC-08** 每份 `canvas_ops` 带 `batch_id`（UUID），重试同一批次在解析前直接返回首次结果（`replayedFromBatch: true`），画布扫描按（文本、坐标、层）/（net、端点、层）去重跳过已存在项并计入 `skipped`；**LC-09** 提交后逐项重读验证全部 `primitiveId`（坐标/角度/存在性）与新建数量，仅通过才返回 `ok:true` + `verified:true` + `state: APPLIED_VERIFIED`，不符即 `STATE_UNKNOWN` 冻结后续应用（不自动回滚可能已提交的组）；**LC-10** RPC 超时/响应丢失标记 `STATE_UNKNOWN`、禁止自动重试，须先只读对账（以 `batch_id` 为对账键）再决定；
  - **P2 · LC-11** 应用后快照失败时 `live_applied="unverified"` + `live_apply_state=APPLIED_UNVERIFIED`，UI 明确提示“已提交但未验证”，对比报告入口在快照缺失时说明原因；**LC-12** `LiveSnapshotManager` 增加快照钉住（`pin_snapshot`/`unpin_snapshot`），Bridge 在 `pending_live_apply` 时钉住 before 快照，逐出跳过被钉住的快照；**LC-13** 三处实现同步修改（iframe 由 `scripts/build_eext.py` 从 `app.js` 重新生成并做归一化一致性校验），新增 `tests/test_live_canvas_fix.py`（8 项）含三拷贝一致性门禁；**LC-14** 应用调用链传入 `AbortSignal`（每次 `await` 后检查），取消时尝试回滚并报告 `STATE_UNKNOWN`，工作台加 `beforeunload` 提示；
  - **验证实测（Linux VM，离线）**：`scripts/run_demo.py` 16.301s，`all_cases_verified` / `contrast_verified` / `tapeout_verified` 全 true；Fast offline（`LAYOUT_POLISH_OFFLINE_ONLY=1 LAYOUT_POLISH_FAST=1`）133 项 119.516s 全部通过（skipped=24）；Full offline 133 项 186.351s 全部通过（skipped=2）；`tests/test_live_canvas.py` 7/7 与新增 `tests/test_live_canvas_fix.py` 8/8 全部通过；`git diff --check` 干净。**Mock 通过不等于真实 EDA 可靠**：R-01~R-10（铺铜重建是否真在事务内、`modify` 是否静默 no-op、commit 各阶段失败形态、并发 `begin`、Bridge 停机残留组等）与 LC-01 的 `pcb_PrimitiveVia.create` 存在性仍需 Windows + JLCEDA Pro V4.1.123 真实验证。
- [x] **双轨协同独立桌面工作台 Phase 1 & 极简 UI / 零黑框 `.exe`（`studio/`、`src/layout_polish/studio/`、`scripts/build_studio_exe.py`）**：
  - 完成 `studio/`（Vite + React 18 + TypeScript + Tailwind CSS）重构为 **Qoder 悬浮胶囊侧边栏 + VS Code / Obsidian 极简风格**（`FloatingRail.tsx` + 单一可折叠 `ContextDrawer.tsx` + 面包屑 `TopBar.tsx` + Qoder 浅色/Obsidian 深色双主题），构建产物随包输出至 `src/layout_polish/studio/web_dist/`；
  - 新增 `src/layout_polish/studio/`（`geometry.py`、`workspace.py`、`launcher.py`、`__main__.py`）与 `server/app.py` 路由 `/studio`、`/api/studio/{geometry,snapshots,import-epro2,preview,apply}` 及 `StudioJsApi` 原生系统对话框、`SO_REUSEADDR` 端口冲突自动避让与 CLI 子命令 `layout-polish studio` / `layout-polish-studio`；
  - 新增 `scripts/build_studio_exe.py`（纯标准库 PNG 转 ICO + `--windowed --noconsole --onefile`），生成双击即跑的零黑框桌面可执行文件 `dist/LayoutPolishStudio.exe`（PE Subsystem=2 GUI，内置 3 套脱敏测试板，绝不包含 `_raw_epro2`）；
  - 新增 `tests/test_studio_phase1.py`，全量测试 **112/112** 通过。
- [x] **工程化基础设施**：`tests/` 共 14 个自动化测试套件（全量通过）、`.gitattributes` 强制 LF 换行、完整分层 `AGENTS.md` 规则、4 个按需 `.agents/skills/` 技能及 `docs/` 真相源文档。

---

## 3. 下一阶段任务队列（按推荐实现顺序）

优先复测本轮便携包与插件的配套联动，核对桥接实际运行的版本。下一项独立任务是建立带正反例、人工判据和输入哈希的 PCB 基准集，先从 `examples/faulty-vs-fixed` 开始。

以下为此前队列，每次会话聚焦一个独立任务。

1. **[Studio Phase 2 · 插件双向联动]** ✅ 已完成（2026-12-10，未推送；真机一圈验证待 Windows，见 `~/workspace/studio-phase2/REPORT.md` U-2P1）。
2. **[Studio Phase 3 · 独有高阶功能 & 一键安装包（独立会话 3）]** 落地 T7（交互式焊接装配位号图 SVG/PDF + 立创 SMT 扩展库阻容基础库替换建议）、可视化 T6 12 家模型横评看板、丝印人工锁定与微调闭环，并配置 Windows 单文件/安装包打包（`PyInstaller + pywebview` 或 `Tauri`），单独提交 Commit。
3. **[P1 · T6 补全实测厂商]** 补齐其余厂商 API Key / 本地 Ollama 后复跑 `python scripts/eval_models.py`（当前已落地完整 12 家框架与 2 家本机实测，达 ≥8 家实测通过即可将 T6 置为 ✅ 已完成）。
4. **[P2 · 后续前端模块化]** 在 P0 稳定后，视需将 `server/static/app.js` 与 `style.css` 按功能模块拆分以进一步贴合单文件精简规范。

---

## 4. 已知问题与待优化细节

- 当前候选包仍标为 v0.9.0。旧桥接同版本运行时可能复用旧服务。新 EXE 的图形界面、新版插件重导入和收件箱联动尚待单独复测。未测外部工程不计为通过。

- `samples/current_0_20ma_board/pcb/PCB1.epcb2` 存在 1 条原云端历史工程自带的悬空泪滴引用（`TEARDROP.refs` 指向已删除图元），解包器未改动原数据；后续可考虑在 `validate` 或清理模式下提供可选修复提示。

---

## 5. 历史会话交接摘要（2026-12-10 · 选择性修复：按项选择 + 预检 + 逐项验证）

本地提交尚未推送（见下）。工作环境为 Linux 云端 VM（无 `lceda-pro`），全部离线验证；用户电脑已关机，未做任何 Windows / Tailscale / SSH / 真机 EDA 验证。

- **本次会话完成**：新增 `src/layout_polish/selective.py`（`Finding` / `FindingCollection` / `Selection` / `precheck_selection` / 依赖组 / allowlist；finding_id 由对象 ID 确定性派生，不靠自然语言）与 `services.list_findings()` / `services.run_selective_fix()`（CLI、Studio/Bridge、MCP 的唯一统一入口；依赖序分批 chamfer → gnd-vias → silkscreen；修复后逐项重读验证，状态 `APPLIED_VERIFIED / APPLIED_UNVERIFIED / FAILED / BLOCKED / SKIPPED`；`request_id` 幂等；`cancel_after` 中途取消；纵深防御授权断言——未选中问题无故消失即报 `authorization_violation`）；优化器加可选 allowlist 参数（`None` = 旧整板行为）；CLI 新增 `findings` / `selective-fix`，MCP 新增 `list_findings` / `run_selective_fix`（工具数 14 → 16），Bridge 新增两分支；Live Canvas JS 零改动。新增 `tests/test_selective_fix.py` 18 测试，覆盖任务书 12 项 + 身份稳定性 + 未知/不可修复 + 三入口。
- **验证状态（本 VM 实测）**：新套件 18/18 通过（95.026s）；demo 16.643s 全 true；fast offline 175 测试 226.341s OK（skipped=28，基线 157 测试 128.437s）；full offline 175 测试 307.763s OK（skipped=2）。测试中发现并修复 3 个实现 bug：取消误标已启动批次、幂等注册表 key 含指纹、地过孔验证取错 `"applied"` 键（实为 `"placed"`）；另修正 `test_mcp_server.py` 工具数断言 14 → 16。
- **推送阻塞（需用户批准）**：`git push` 在本机无凭据；改走 GitHub connector `push-files` 快照推送时写出审批超时（`approval_expired`，未执行任何写出，远端 head 仍为 `1806038`）。待用户批准后重试：`github push-files --owner lemonsana --repo layout-polish-agent --branch main --message "<本地提交信息>" --source-dir /home/hatch/workspace/live-canvas-fix3 --paths-file <NUL 分隔的 12 文件清单>`，成功后追加 `~/workspace/live-canvas-fix3.muse-github-snapshot-sync.json` 记录并 `git fetch origin && git reset --hard origin/main` 对齐。详见 `~/workspace/selective-fix/REPORT.md`。
- **遗留与待真机验证**：Live 多批 `canvas_ops` 端到端应用（需工作台 JS 循环，尚未做）；`lceda-pro format validate` 门禁（离线自动跳过）；M2 `primitiveLock` 离线模型缺失；M1 `UNDERSIZED_TEXT` 单项修复不支持；`gnd-vias` Live 批次含 `create_vias`（LC-01 拒绝）；幂等注册表为进程内内存；`selective.py` 606 行超出 PLAN ≤400 行目标。

### 上一次会话交接摘要（2026-12-08 · 阶段五：重复去重 + 大函数拆分 + 离线加速）

本地 patch，未推送。工作环境为 Linux 云端 VM（无 `lceda-pro`、无 API Key），全部离线完成；live 层仍需 Windows + `lceda-pro` 复验。

- **5.1 重复代码去重**：新增 `src/layout_polish/common.py`（`escape_html`、`is_power_or_gnd_net`、`pt_key`、`seg_param`），8 个文件改为复用（`report/svg_renderer.py`、`report/html_report.py` 的 `_esc`；`agent/semantic.py`、`checkers/diff_pair.py` 的 `_is_power_or_gnd_net`；`checkers/copper_index.py`、`checkers/right_angle.py` 的 `_pt_key`；`checkers/power_graph.py`、`checkers/diff_pair.py` 的 `_seg_param`）；静态扫描确认无其他 ≥120 字符完全重复体；对外接口与行为不变。
- **5.2 大函数拆分（不改行为）**：`parser/eprj3_loader.py::load_pcb_file`（391 行 → 约 16 行，15 个 `_on_pcb_*` 处理器 + `_PcbLoadState`）；`report/svg_renderer.py::render_board_svg`（434 行 → 12 个 `_render_svg_*` helper）；`report/html_report.py::generate_html_report`（418 行 → 5 个 `_build_*` helper + `_render_report_document`）；`checkers/decoupling.py::audit_decoupling`（344 行 → `_collect_*` / `_prepare_net_context` / `_audit_single_load_pin`（再拆为 presence/distance 与 topology 两段）/ `_audit_cap_gnd_vias`）；`server/app.py::make_handler`（Handler 类提为模块级 `_BridgeRequestHandler`，`make_handler` 改为按会话生成绑定子类；另抽出 `_handle_studio_geometry` / `_handle_studio_snapshots` / `_post_routes` / `_parse_json_body`）。三板 SVG 逐字节一致、HTML（除生成时间戳外）逐字节一致；`point_in_polygon` 等价重构经 18 万次随机对照 0 差异。
  - 拆分期发现并修复 3 处回归：`scripts/run_demo.py` 上轮插入的 `LCEDA_NOT_FOUND` 分支位置错误导致 `SyntaxError`（已移至 `try/except` 之后）；SVG 拆分漏传 `vx/vy/vw/vh` 致空板分支 `NameError`（已补参数）；loader 拆分漏改 `state.board_record_*` / `state.layer11_segments` 与 `comp.comp_id` 引用（已补）。
- **5.3 快速离线加速（目标 <60s，未达成，如实记录）**：① `parse_log_documents` 增加按（路径、大小、mtime_ns）键控的只读内存缓存（上限 64 条，线程锁保护；调用方均已审计为只读消费；附 `clear_parse_cache()` 与回归测试 `test_parse_log_documents_cache_hit_and_invalidation`），单板解析 `0.110s → 0.0002s`、整板加载 `0.30s → 0.12s`；② `services.py` 抽出 `build_audit_report_for_project()`，`agent/eval_tasks.py` 的固定评测套件复用已加载工程，不再对同一板重复解析；③ `optimizers/geometry2d.py::point_in_polygon` 等价微优化（margin 分支外提 + 复用上一顶点），同规模基准 `1.176s → 0.762s`（-35%）。本 VM 实测：快速离线层 `161.667s → 117.082s`（125 tests，102 passed，23 skipped，-27.6%）；`<60s` 在本 VM（共享 1.5 核）上未达成——Windows 基线本身为 `100.53s`，剩余耗时主要为真实的重复审计/求解工作量（MCP 多板测试、评测套件、丝印求解），未放宽任何断言、未跳过任何离线校验。
- **5.4 收尾验收（本 VM 实测）**：
  - `python scripts/run_demo.py`：`total_elapsed_s 16.644`，`{"all_cases_verified": true, "contrast_verified": true, "tapeout_verified": true, "boards_verified": 3, "reports_generated": 3, "lceda_available": false}`，5 处 validate 均为 `SKIPPED_NO_LCEDA`，M1 `13→0 / 19→0 / 29→0`、标脚 `40/40、14/14、8/8` 与 README 一致；
  - 快速离线层：`125 tests in 117.082s`，`OK (skipped=23)`；
  - 全量离线层：`124 tests in 179.448s`，`OK (skipped=2)`（本 VM 无阶段五前全量基线；文档中的 `173.47s` 为 Windows 数值，不可直接对比）。
- **5.5 遗留与待 Windows 复验**：`validate`（`lceda-pro format validate`）、写回落盘校验门禁、124 测试全量实机层（文档值 `215.49s`）均需 Windows + `lceda-pro` V4.1.123 复验；`tests/test_writeback_and_chamfer.py` 单独跑时存在循环 import（`right_angle → optimizers/__init__ → chamfer → right_angle`），经 `git stash` 验证为 HEAD 预存问题、非阶段五引入，全量运行时不受影响。

### 上一次会话交接摘要（2026-12-08 · 阶段四：P0/P1 快赢 + 正确性）

- **4.1 口径同步与作废说明**：
  - 明确作废旧 M1 冲突口径（`stm32 33`、`current 34`、`usb_hub 28`）：原因是在后来的规则更新中**移除了“丝印压小过孔”重叠判定**（详见 `optimizers/silkscreen.py`）；当前代码在 3 板上的实测基线为 `stm32f405_board 13→0`、`current_0_20ma_board 19→0`、`usb_hub_board 29→0`，已同步更新 `README.md` 并全部可在 `scripts/run_demo.py` 输出中找到对应项（含 `pin-labels --vendor rules`：`40/40`、`14/14`、`8/8`）。
- **4.2 缺 `lceda-pro` 错误处理与回滚加固**：
  - `services.py`（`run_doctor` / `run_validate`）、`cli.py`（`doctor` / `validate` / 写回命令）与 `mcp_server.py`（`validate_project`）在找不到 `lceda-pro` 时返回结构化 JSON（`{"ok": false, "code": "LCEDA_NOT_FOUND", "error": ..., "hint": ...}`）与非零退出码，不再抛未捕获 `FileNotFoundError` traceback；
  - `Epcb2Writer.commit()` 与 `server/app.py`（Studio `/api/studio/apply`）在缺失 `lceda-pro` 时自动回滚到快照并输出 HTTP `422` 结构化 JSON（`rolled_back=true`、原因与安装提示），不再返回 `500` + traceback。
- **4.3 测试分层与精确耗时**：
  - 新增 `tests/_test_helpers.py`（`requires_lceda` / `slow_test`）及 `tests/test_phase4_resilience.py`；
  - **快速离线层**（`LAYOUT_POLISH_OFFLINE_ONLY=1 LAYOUT_POLISH_FAST=1`）：`124 tests` 中 `101 passed, 23 skipped`（`100.53s`）；
  - **全量离线层**（`LAYOUT_POLISH_OFFLINE_ONLY=1`）：`124 tests` 中 `122 passed, 2 skipped`（`173.47s`，无 `lceda-pro` 零失败零报错）；
  - **全量实机层**（本机 `lceda-pro` 就绪）：`124/124 passed`（`215.49s`）。
- **4.4 默认规则模式**：`cli.py` 与 `services.py` 中 `pin-labels` 与 `advise` 默认 `--vendor` 均改为 `rules`，传 `--vendor llm` 才调用大模型（超时 35s，失败回退 `rules`）。
- **4.5 随机报告 Token**：`server/app.py` `_register_report` 改用 `secrets.token_urlsafe(16)` 随机 token，保留鉴权与路径穿越防御并补测试。
- **4.6 误报抽查**：新增 [docs/benchmarks/false_positive_audit.md](./benchmarks/false_positive_audit.md)，M2/M3/M5 各抽查 10 条实测告警：M2 误报率 `20.0%`（`8` 真阳性 / `2` 铺铜十字重复误报）、M3 `0.0%`（`10/10`）、M5 `0.0%`（`10/10`），均 `<= 30%`，未改核心阈值。
- **4.7 平台边界**：已在 `README.md` 明确 Studio / `.eext` 需 Windows + 嘉立创 EDA V4.1.70+，CLI 核心可 Linux 离线跑、`validate`/写回落盘需 `lceda-pro`。

---

### 上一次会话交接摘要（2026-12-08 · 阶段三：P1 轻量投板签核 `tapeout-check`）

- **新增 `src/layout_polish/checkers/tapeout.py`（复用 `eprj3_loader.py` / `esch2_loader.py` / `geometry2d.py`，不做 Gerber 光绘解析）**：
  - 实现三方对照：① `.esch2`/`.epcb2` 器件位号集合一致；② BOM（自动发现外部表或由 `.epcb2` 导出）数量/位号一致；③ CPL 要素（有贴片文件时核查位号/板框内/焊盘包络/旋转角，缺 CPL 判为 `UNMEASURED` 而非 `FAIL`）。
  - 输出结构化 JSON 含 `summary.passed/failed/unmeasured` 与 `first_failure`，三态退出码 `PASS=0 / FAIL=1 / UNMEASURED=2`。
- **CLI & MCP & 一键复现接入**：
  - `cli.py` 新增 `tapeout-check` 子命令，`services.py` 新增 `run_tapeout_check`，`mcp_server.py` 新增只读工具 `tapeout_check`（MCP 工具总数 `13 → 14`）；
  - `scripts/run_demo.py` 末尾接入 3 板 + `fixed` 对照板的 `tapeout-check` 并纳入总表与 `tapeout_verified`。
- **测试与文档**：新增 `tests/test_tapeout_check.py`（覆盖 3 板 + `fixed` 缺 CPL 判 `UNMEASURED`、删 BOM 位号/删 PCB 器件变异板判 `FAIL`、合法 CPL 判 `PASS`、越界/偏位/错角 CPL 判 `FAIL` 及 CLI 三态退出码），更新 `tests/test_mcp_server.py`、`docs/architecture.md`（追加 ADR-014）与 `README.md`。

---

### 上一次会话交接摘要（2026-12-08 · 阶段二：Faulty/Fixed 对照板 + MCP 9→13 对齐 + README 诚实化）

- **对照板 `examples/faulty-vs-fixed/`**：基于 `samples/stm32f405_board` 派生 `fixed/` 与 `faulty/`（不改 `samples/` 原板），两者均通过 `lceda-pro format validate` 0 ERROR；`faulty` 埋入 M1 丝印压焊盘（`1`）、M3 先芯片后电容（`REVERSED_ORDER=1`）、M4 隐式 `PA12/PA11` 超差（`3.935mm`）、M5 高速线跨 L2 GND 缝（`2` 处），`audit` 判定 `passed=false`；`fixed` 4 项注入故障归零（`passed=true`），两侧保留 M5 `GROUND_ISOLATION_INTENT_UNKNOWN` D 类禁布区人工复核项（不计为故障，不宣称 clean）；已接入 `scripts/run_demo.py` 自动断言。
- **MCP 与 CLI 对齐（9 → 13 工具）**：在 `src/layout_polish/mcp_server.py` 复用现有函数新增 `unpack_project`（默认 `sanitize=True`）、`add_ground_vias`（默认 `dry_run=True`）、`test_model`（只读连通性探测，不回传 Key）与 `eval_models`（只读脱敏横评报告），并补充 `tests/test_mcp_server.py` 用例。
- **README 诚实化**：第一屏与评测章节统一明确「12 家预设，已实测 2 家：Gemini 8/8 PASS、DeepSeek 7/8 PARTIAL」，`ACCEPTANCE.md` T6 保持 🟡 未完成状态。

---

### 上一次会话交接摘要（2026-12-08 · 阶段一：P0 仓库卫生核查 + 一键复现脚本 `scripts/run_demo.py`）

### 5.1 仓库卫生与打包产物核查记录

| 检查项 | 结果 | 处理 |
| :--- | :--- | :--- |
| `.env` 是否被 Git 追踪 | 未追踪（`git ls-files` 0 命中） | 保持由 `.gitignore` 忽略；本地检测到真实 Key 变量存在但未打印、未入库 |
| `.env` 是否进过历史提交 | 未进过历史（`git log --all --name-only` 仅含 `.env.example`；`git log --all -S` 对两枚 Key 均 0 命中） | 无需重写历史，确认 Git 仓库无密钥泄露 |
| 工作区 `dist/`、`build/`、`studio/node_modules/`、`samples/_raw_epro2/` | 仅存在于本地工作区，均未被 Git 追踪（合理入库的 `extensions/layout-polish-eext/dist/index.js` 与 `src/layout_polish/studio/web_dist/` 保留） | 已确认 `.gitignore` 覆盖 `/dist/`、`build/`、`studio/node_modules/`、`samples/_raw_epro2/`、`output/` |
| 打包产物（`dist/*.eext`、`dist/LayoutPolishStudio/`、`dist/LayoutPolishStudio-win64-portable.zip`）敏感扫描 | 0 命中（不含 `.env`、`_raw_epro2`、`node_modules` 或密钥内容） | 通过，无泄露风险 |
| `.gitignore` 覆盖 `out/` | 原未包含 `out/` | 已在 `.gitignore` 补充 `out/`，覆盖 `scripts/run_demo.py` 默认输出目录 `out/demo/` |
| 干净归档与干净克隆验证（`git archive HEAD` + 临时目录 `git clone`） | 通过（0 违规项：克隆/归档后均不出现 `.env`、`dist/`、`build/`、`studio/node_modules/`、`samples/_raw_epro2/`、`output/`、`out/`） | 验证通过，无需额外清理 |

### 5.2 本次新增与修改

- 新增 `scripts/run_demo.py`：一键对 3 套真实脱敏样本板依次执行 `validate`、离线 `audit --vendor rules`、`silkscreen --dry-run`、交互式 HTML/SVG `report`（输出到 `out/demo/`），打印总表并写出 `out/demo/demo_summary.json`，终端最后一行固定输出单行 JSON 总 verdict，失败时返回非零退出码并列明失败板卡与模块（不修改 `samples/` 原始基线，带 SHA-256 只读守卫）。
- 更新 `README.md`：在第二屏新增一键复现命令与 `run_demo.py` 实测总表，并将案例表中的 M1 冲突数字同步为当前口径（`13→0`、`19→0`、`29→0`，旧口径 `33/34/28` 为早先包含小过孔重叠规则的旧基线）。
- 更新 `.gitignore`：新增 `out/`。

---

### 上一次会话交接摘要（2026-12-06 · Studio 极简 UI 重构 & 零黑框双击 `.exe` 交付）

- **本次会话完成**：
  - **UI 极简重构（Qoder 悬浮胶囊侧边栏 + VS Code / Obsidian 风格）**：新增 `studio/src/components/FloatingRail.tsx`（左侧圆角悬浮胶囊导航 + 顶部 `+` 快速导入菜单 + 底部设置/主题/在线状态徽标）与单一可折叠 `ContextDrawer.tsx`（`工作区与快照`、`体检 M1–M5`、`调优与写回`、`图层`、`AI 副驾驶`、`诊断报告`），精简 `TopBar.tsx` 面包屑与居中视图切换，支持 Qoder 浅色（默认）与 Obsidian 深色一键切换，点击当前 Rail 图标即可折叠抽屉释放 ~95% 全屏画布；
  - **冻结桌面端加固与原生对话框**：在 `src/layout_polish/studio/workspace.py` 与 `launcher.py` 中新增 `get_bundle_root()`、`default_samples_dirs()`、`StudioJsApi`（通过 `window.pywebview.api` 调起 Windows 原生文件夹/文件选择器）、`_ensure_std_streams()`（兼容 `--noconsole` 无控制台流）以及 `_is_tcp_port_open` 主动探测（彻底解决 Windows `SO_REUSEADDR` 导致 8765 被占用时静默撞车问题）；
  - **零黑框 Windows 单文件 `.exe` 构建器**：新增 `scripts/build_studio_exe.py`（纯 Python 将 `logo.png` 封入 `.ico` 图标并检查 PE `Subsystem=2` GUI），成功构建 `dist/LayoutPolishStudio.exe`（19.3 MB，零黑框），实机启动验证 `/api/health`、`studio_ui_ready: true`、`/studio` 与内置 3 套公开板卡加载通过。
- **验证状态**：
  - `studio/` 前端构建 `tsc --noEmit && vite build` 通过；
  - `python scripts/build_studio_exe.py --skip-frontend-build` 输出 `dist/LayoutPolishStudio.exe`（19.3 MB，PE Subsystem=2 GUI）并完成实机启动冒烟；
  - `PYTHONPATH=src python -m unittest discover -s tests -v` **112/112 全部通过（OK）**。

---

### 上一次会话交接摘要（2026-12-06 · Studio Phase 1 独立桌面工作台 MVP）

- **本次会话完成**：
  - **规则核查与双轨协同确立**：核实嘉立创 EDA「AI驱动硬件开发工具生态热身赛」官方规则，确认在单一参赛项目内采用「独立桌面工作台为主端 + 保留 `.eext` Live Canvas 扩展」的双轨协同方案完全合规。
  - **后端 Studio 包与 HTTP/CLI 集成**：新增 `src/layout_polish/studio/`（`__init__.py`、`geometry.py`、`workspace.py`、`launcher.py`、`__main__.py`），扩展 `src/layout_polish/server/app.py` 提供 `/studio` SPA 托管与 `/api/studio/{geometry,snapshots,import-epro2,preview,apply}` 接口，新增 `layout-polish studio` / `layout-polish-studio` 启动命令及可选依赖 `pywebview>=5.0`（核心 `dependencies = []` 保持零强制依赖）。
  - **现代三栏前端工作台**：新建 `studio/`（Vite + React 18 + TypeScript + Tailwind CSS），实现全屏交互式 PCB 画布、M1–M5 红线居中脉冲聚焦、Dry-Run 参数调参 + 拉杆对比（Split Curtain）与同步双栏对比、安全写回磁盘与 `.epcb2.bak` 快照时间线对比、`.epro2` 拖放解包导入与 12 家模型配置弹窗，并将构建产物内置到 `src/layout_polish/studio/web_dist/`。
  - **新增测试与文档**：新增 `tests/test_studio_phase1.py`，同步更新 `docs/architecture.md`（追加 ADR-013）、`docs/PROGRESS.md`、`pyproject.toml` 与 `.gitignore`。
- **验证状态**：
  - `studio/` 前端构建 `tsc --noEmit && vite build` 通过；
  - `PYTHONPATH=src python -m unittest discover -s tests -v` **110/110 全部通过（OK）**；
  - 实测 `/studio` 与 `/api/studio/geometry`（`stm32f405_board`）冒烟通过。
- **下一会话（Session 2 · Studio Phase 2）推荐开场指令**：
  > 「先阅读 `docs/PROGRESS.md` 和 `docs/architecture.md`，开始推进 **Studio Phase 2（插件双向联动：Desktop Studio ↔ `.eext` Live Canvas）**：让桌面端自动接管本地桥接，实现 `.eext` 一键推送当前在线画布到 Studio，并在 Studio 内触发远程 `canvas_ops` 应用（含 `Ctrl+Z` 撤销）与坐标居中跳转，完成后单独提交 Phase 2 Commit。」
- **后续会话（Session 3 · Studio Phase 3）推荐开场指令**：
  > 「先阅读 `docs/PROGRESS.md` 和 `docs/architecture.md`，开始推进 **Studio Phase 3（独有高阶功能 & 一键安装包）**：在 Studio 中落地 T7（交互式焊接装配位号图 SVG/PDF + 立创 SMT 扩展库阻容基础库替换建议）、可视化 T6 横评看板、丝印人工锁定微调与 Windows 安装包打包（`PyInstaller + pywebview`），完成后单独提交 Phase 3 Commit。」

---

### 上一次会话交接摘要（2026-12-06 · v0.9.0 画布直连实时修改模式 Live Canvas Mode）

- **本次会话完成**：
  - **前置 API 核实（遵循红线 #5）**：通过本机 `lceda-pro doc api`、`doc format` 及 JLCEDA Pro V4.1.123 临时无头探针实测核实 `SYS_FileManager`、`DMT_Pcb`、`DMT_SelectControl`、`DMT_Project`、`PCB_Document`、`PCB_PrimitiveAttribute`、`PCB_PrimitiveString`、`PCB_PrimitiveLine`、`PCB_PrimitivePour`、`SYS_MessageBus` 全部签名与数据原点坐标约定；
  - **确定性 `canvas_ops` 与直连快照底座**：新增 `optimizers/canvas_ops.py` 与 `server/live_snapshot.py`，升级 `silkscreen.py`、`pin_labels.py`、`chamfer.py`、`services.py` 与 `server/app.py`，落地 `/api/live/snapshot`（`.epro2` base64 解包与活跃 PCB 匹配 + `getDocumentSource`/`getDocumentFootprintSources`/焊盘回退合成）、`/api/live/snapshots`、`/api/live/cleanup` 与 P0 鉴权/Origin/413 体积上限/zip-bomb/停机自动清理防线；
  - **扩展与前端工作台升级（v0.9.0）**：在 `extensions/layout-polish-eext/dist/index.js` 注册 `sys_MessageBus.rpcService` 实时服务，在 `server/static/` 实现置顶「当前画布（实时直连）」模式、原子命令组实时应用（`Ctrl+Z` 一键撤销 + 异常回滚 + 可选自动重建铺铜）、应用后自动抓取支持前后对比红线报告，以及 M1–M5 告警明细 Click-to-Jump 坐标居中定位；
  - **打包与测试**：同步升级版本至 `v0.9.0`，重新生成 `dist/layout-polish-agent_v0.9.0.eext` 并同步 `extensions/layout-polish-eext/iframe/index.html`；新增 `tests/test_live_canvas.py` 并扩展 `tests/test_bridge_and_ui.py`、`tests/test_eext_extension.py`，同时在 JLCEDA Pro V4.1.123 实机完成 M1+M2+铺铜重建与单步 `Ctrl+Z` 回退闭环验证。
- **验证状态**：`PYTHONPATH=src python -m unittest discover -s tests -v` **102/102 全部通过（OK）**，`samples/` 干净无残留。

---

### 上一次会话交接摘要（2026-12-06 · P0 安全加固 + P1 物理建模深化 + P2 MCP Server 与模块化重构）

- **本次并行三路完成内容**：
  - **P0（安全加固、写回防覆盖与工程卫生）**：为 `server/app.py`、`server/lifecycle.py`、前端 `server/static/` 与 `extensions/layout-polish-eext/` 落地 `X-LayoutPolish-Token` 鉴权与 `Origin` 收紧（阻断 `null`/`file://` 本地 CSRF）；为 `epcb2_writer.py` 与前端增加活跃 EDA 会话检测和 M2 重建铺铜告警；改造 `bridge/lceda_cli.py` 为环境变量 + 注册表 + 跨平台探测；清理 `samples/` 备份残留并还原脏文件；重打包 `.eext` 并补充安全与生命周期测试。
  - **P1（PCB 物理建模补全与 M1/M2/M4 核心引擎深化）**：解析铜层 `ARC` 走线与 `FOOTPRINT` 真实外框并升级 `silkscreen_grid.py` 器件包络与比例字符宽估算；升级 `diff_pair.py` 实现协议分级 Skew、去抽头/跨串联电阻主路径测长与并行耦合度检测并在 `svg_renderer.py` 高亮分叉段与铜层弧线；升级 `chamfer.py` 引入 2D 空间哈希与异网 `POURED`/板框/禁布区预检并报告 `affected_pours`。
  - **P2（MCP Server、多步编排与大文件重构）**：新增纯标准库 stdio `mcp_server.py`（注册 `layout-polish mcp` / `layout-polish-mcp`）；扩展 `intent.py` 与 `services.py` 支持多步工作流规划/执行与多 PCB 报告；将 `checkers/power_plane.py` 拆分为 4 个高内聚子模块并保持向后兼容；新增 `tests/test_mcp_server.py` 与 `tests/test_four_layer_benchmark.py`（4 层 85 器件高密板 M1–M5 合计 96.5 ms）。
- **验证状态**：`PYTHONPATH=src python -m unittest discover -s tests -v` **96/96 全部通过（OK）**；P0 / P1 / P2 已按模块分批提交并推送。
- **推荐下一会话开场**：
  > 「先看 `docs/PROGRESS.md`、`docs/architecture.md` 和 `ACCEPTANCE.md`，如已补充更多厂商环境变量可运行 `python scripts/eval_models.py` 刷齐 T6 ≥8 家实测；随后推进 P1 · T7：导出高清焊接装配位号图（SVG/PDF）或立创 SMT 扩展库阻容基础库替换建议。」

---

### 上一次会话交接摘要（2026-12-05 · 类 Claudian 居中浮动工作台 + 按需轻量本地桥接 + v0.8.0 扩展打包）

- **本次会话完成（升级类 Claudian 弹窗工作台 + 按需本地桥接 + 全量 v0.8.0 能力对齐）**：
  - 恢复并升级 `src/layout_polish/server/app.py`、`src/layout_polish/server/lifecycle.py`、`src/layout_polish/agent/intent.py`、`src/layout_polish/agent/summarize.py` 与 `src/layout_polish/server/static/`（`index.html`、`style.css`、`renderers.js`、`app.js`）：
    - 在 Claudian 对话/卡片式交互 UI 中全量接入 `audit`（含 `.esch2` 网表与 M1–M5）、`silkscreen`（M1 全局无碰撞重排）、`pin-labels`（M1 排针/接口功能丝印写回）、`chamfer`（M2 安全 45° 倒角）、`report`（M5 SVG/HTML 红线与写回快照 `.epcb2.bak` 前后对比报告生成及 `/reports/` 安全预览打开）、`advise`（M2–M5 逐脚 AI 改板方案）、12 家 OpenAI 兼容模型 `.env` 配置 + `/api/models/test`，以及 `eval-models` T6 12 家横评矩阵展示与一键复跑；
    - 实现按需轻量启停（`layout-polish bridge start | status | stop` 与 `layout-polish serve [--background]`），不安装任何 Windows 开机自启后台或强行接管桌面分栏；断连时在弹窗内直接展示可复制拉起命令与「重新探测」引导；
  - 升级 `extensions/layout-polish-eext/`（`extension.json`、`dist/index.js`、`iframe/index.html`）与 `src/layout_polish/eext_pack.py`、`scripts/build_eext.py`、`src/layout_polish/cli.py`：
    - 保持 `name: "layout-polish-agent"`、`displayName: "LayoutPolish Agent"`、`uuid: "7c4e8a2f1d9b4e30a6f5c2d8b1e490a3"`、`version: "0.8.0"`，保留 `#FFCC00` 重叠 `R1`/`C1` 嘉立创官方矢量笔画丝印图标；
    - 通过 `eda.sys_IFrame.openIFrame(..., { maximizeButton: true, minimizeButton: true })` 打开嘉立创内部居中独立可调浮动弹窗（Alt+Shift+L 呼出），绝不强行关闭原生右侧面板；通过 `eext_pack.py` 内联全部前端资源打进 `dist/layout-polish-agent_v0.8.0.eext`（兼容 IndexedDB iframe 沙箱）；
  - 修复 `services.py` 与 `cli.py` 中的重复函数定义并扩展 `resolve_project_models` 兼容 `.epcb2.bak` 写回前快照以支持一键生成前后对比报告；
  - 升级 `tests/test_eext_extension.py` 并新增 `tests/test_bridge_and_ui.py`（全量测试覆盖全部 11 条命令路由、CORS/Host 安全门禁、chunked POST、12 家模型、`.esch2` + M1–M5 端到端写回与 `.epcb2.bak` 对比报告服务、及 `bridge status`/`stop` 生命周期），同步更新 `README.md`、`docs/architecture.md`（新增 ADR-011）与 `docs/PROGRESS.md`。
- **验证状态**：`PYTHONPATH=src python -m unittest discover -s tests -v` 全量通过；`python scripts/build_eext.py` 打包生成 `dist/layout-polish-agent_v0.8.0.eext`；本地桥接启动实测 `/api/health` 返回 `ok: true, version: "0.8.0"`。
- **推荐下一会话开场**：
  > 「先看 `docs/PROGRESS.md`、`docs/architecture.md` 和 `ACCEPTANCE.md`，如已补充更多厂商环境变量可运行 `python scripts/eval_models.py` 刷齐 T6 ≥8 家实测；随后推进队列第 2 项（P1 · T7）：导出高清焊接装配位号图（SVG/PDF）或立创 SMT 扩展库阻容基础库替换建议。」

---

### 上一次会话交接摘要（2026-12-05 · P1 T6 多厂商大模型横向兼容评测矩阵落地）

- **本次会话完成（12 家 OpenAI 兼容预设 + 8 项确定性 JSON 横评套件 + 脱敏日志/对比表 + 离线回归）**：
  - 升级 `src/layout_polish/agent/llm_client.py` 与 `src/layout_polish/agent/semantic.py`：
    - 将 `DEFAULT_VENDOR_PRESETS` 扩展至 **12 家**兼容 OpenAI 接口厂商（新增 `SiliconFlow`、`OpenRouter`、`Groq`，连同 `Google-Gemini`、`DeepSeek`、`Alibaba-Qwen`、`Zhipu-GLM`、`Moonshot-Kimi`、`ByteDance-Doubao`、`MiniMax`、`OpenAI`、`Ollama-Local`），新增 `VENDOR_ALIASES` 别名解析、`probe_local_service()` 本地 Ollama 2 秒快探、`describe_endpoint_status()`、`redact_secrets()` 全链路零密钥脱敏，并在 `extract_json_object` 中支持剥离 `<think>...</think>` 推理块；
  - 新增 `src/layout_polish/agent/eval_tasks.py`：基于固定 3 套真实 `.eprj3` 工程（`stm32f405_board`、`current_0_20ma_board`、`usb_hub_board`）动态构建 **8 项结构化 JSON 评测任务**（`m1_pin_labels_current`、`m1_pin_labels_usbhub`、`m4_implicit_diff_stm32`、`m4_analog_excl_current`、`m5_domains_current`、`m5_domains_usbhub`、`m3_remediation_stm32`、`m5_remediation_current`）及确定性校验器（Schema 合法性、关键字段命中率、真网表/真位号/电源防篡改/统一地防盲目割地防幻觉校验）；
  - 新增 `src/layout_polish/agent/eval_matrix.py`、`scripts/eval_models.py` 并在 `src/layout_polish/cli.py` 接入 `layout-polish eval-models` 子命令：记录统一 Git Commit 与 3 套工程指纹，自动跳过未配 Key 或不可达本地服务并明确标出待配环境变量，生成零密钥脱敏 JSON 日志（`docs/benchmarks/multi_model_eval_log.json`）与 Markdown 对比表（`docs/benchmarks/multi_model_eval.md`）；
  - 本机实测（基于 `.env` 已配置的 `GEMINI_API_KEY` 与 `DEEPSEEK_API_KEY`）：
    - `Google-Gemini`（`gemini-3.5-flash-lite`）：**8/8 PASS**（Schema 100%、平均关键字段命中率 96.9%、防幻觉 100%、平均耗时 `5840 ms`）；
    - `DeepSeek`（`deepseek-chat`）：**7/8 PARTIAL**（Schema 100%、平均关键字段命中率 98.2%、防幻觉 88%、平均耗时 `1369 ms`，其中 `m5_domains_usbhub` 因将电源轨 `VBUS1/VBUS2` 误标入 `analog_nets` 被防幻觉校验拦截）；
    - 其余 10 家（`Alibaba-Qwen`、`Zhipu-GLM`、`Moonshot-Kimi`、`ByteDance-Doubao`、`MiniMax`、`SiliconFlow`、`OpenRouter`、`OpenAI`、`Groq`、`Ollama-Local`）均精准标出待配环境变量 / 本地 Ollama 服务状态；
  - 新增 `tests/test_multi_model_eval.py`（5 项离线回归测试覆盖 12 家预设与别名、密钥脱敏与 `<think>` 解析、8 项正反/幻觉边界校验、12 家全量 mock 矩阵端到端与 `scripts/eval_models.py`/`cli.py eval-models` 闭环），同步更新 `README.md`、`ACCEPTANCE.md`、`docs/architecture.md` 与 `docs/PROGRESS.md`。
- **验证状态**：`PYTHONPATH=src python -m unittest discover -s tests -v` **58/58 全部通过**（`53` 项基线 + `5` 项 T6 离线测试），`python scripts/eval_models.py` 实测生成零密钥脱敏对比报告。
- **推荐下一会话开场**：
  > 「先看 `docs/PROGRESS.md`、`docs/architecture.md` 和 `ACCEPTANCE.md`，如已补充更多厂商环境变量可先运行 `python scripts/eval_models.py` 刷齐 T6 ≥8 家实测；随后推进队列第 2 项（P1 · T7）：导出高清焊接装配位号图（SVG/PDF）或立创 SMT 扩展库阻容基础库替换建议。」

---

### 上一次会话交接摘要（2026-12-05 · P0 T5 完成）

- **本次会话完成（M5 电源模块地回流平面 2D 体检 + 跨分割/模拟功率混排 + 独立 SVG/HTML 红线对比报告）**：
  - 升级 `src/layout_polish/optimizers/geometry2d.py` 与 `src/layout_polish/parser/eprj3_loader.py`：新增 `decode_poured_fill_regions`（按 `.epcb2` 实测 `10 mil` 单位乘以 `10.0` 解码真实 `POURED.pourFill` 外环与内孔挖空）、`CopperKeepout`（解析 `REGION` `PROHIBIT`/`COPPER` 禁布区）及物理层栈 `active_copper_layers`；
  - 新增 `src/layout_polish/checkers/copper_index.py`：实现 `CopperLayerIndex`（空间哈希边格栅 + 区域格栅 + `POURED` 去重）、精确 2D 线段-多边形交点与连续铜皮/空洞分段 `segment_copper_runs` / `polyline_copper_runs`，以及度为 2 同网走线拼接 `stitch_net_tracks_to_polylines`；
  - 新增 `src/layout_polish/agent/domain_semantics.py`：实现 `.esch2` + PCB 焊盘拓扑确定性规则 + 可选 LLM（带防幻觉护栏与离线回退）的 DCDC（`SY8089`/`MT3608` 等）与 LDO（`TLV75733`/`LP5907` 等）电源模块识别（自动关联功率电感、续流二极管、输入/输出电容及散热焊盘）及 `POWER_SWITCHING`/`POWER_LINEAR`/`ANALOG`/`DIGITAL` 功能域分类；
  - 新增 `src/layout_polish/checkers/power_plane.py` 并升级 `src/layout_polish/checkers/ground_plane.py` 与 `agent/recommender.py`：
    - 核算芯片/功率电感/散热焊盘参考层 GND 覆盖率、参考层穿入非地走线、输入地→芯片地→输出地走廊连续性与同网 GND 过孔距离；
    - 精确 2D 跨分割检出（`CROSS_GROUND_DOMAIN`、`SW_NODE_SPLIT_CROSSING`、`REF_PLANE_SLOT_CROSSING`）并输出精准坐标与缝隙宽度；
    - 检出显式多地（`AGND`/`DGND`/`PGND`）漏单点汇接及多点地环路；并在统一地混排场景明确给出“保持统一地平面、拉开物理分区间距而非盲目割地”的可落地建议；
  - 新增 `src/layout_polish/report/`（`svg_renderer.py` + `html_report.py`）并接入 `services.py` 与 `cli.py`（新增 `layout-polish report <project> --out report.html [--compare-after ...]`）：纯标准库零 CDN 生成独立交互式 HTML5+SVG 报告，支持图层开关、滚轮缩放拖拽、M1–M5 红线高亮与整改前后对比视图；
  - 3 套真实工程实测：
    - `stm32f405_board`（`SY8089AAAC` BUCK + `L1`）：芯片参考层 GND `100.0%`、电感 `L1` 下方 GND `82.7%`（检出 `+3V3` 穿入）、`C1` 地过孔 `3.12mm`、`50` 处跨参考缝隙（含 `PA12`/`PA11`/`USB_D-`）、模拟混排 `0` 误报；
    - `current_0_20ma_board`（`MT3608B` BOOST + `TLV75733PDBVR` LDO）：检出 `U1` 电容地过孔偏远（最远 `5.95mm`）、`U2` LDO 下方 GND `66.7%`（`VBUS` 穿入）及回流割裂/远地过孔（`4.42mm`），检出 `4` 处模拟链路（`PA5` 距 `D1` `4.12mm`、`D4` 距 `C3` `5.17mm` 等）与 `MT3608B` 混排并给出不盲目割地建议；
    - `usb_hub_board`（`LP5907MFX-3.3/NOPB` LDO）：检出 `U2` 下方 GND `44.4%`（`+3V3`/`VIN` 穿入）与 `70` 处跨缝（含 `DP2`/`DM2`/`USB_D+`），无 DCDC 混排误报；
  - 新增 `tests/test_m5_ground_and_report.py`（9 项测试覆盖 3 套真实工程回归、显式 `AGND`/`DGND` 漏桥接/跨沟槽/多点地环路、电源缺地铜皮与开关节点跨缝、统一地混排与 LLM mock/离线回退、空板边界及单板/M1/M2 前后对比 HTML+SVG 生成校验），同步更新 `docs/PROGRESS.md`、`docs/architecture.md`（追加 ADR-010）、`ACCEPTANCE.md`（T5 置为已完成）与 `README.md`。
- **验证状态**：`PYTHONPATH=src python -m unittest discover -s tests -v` **53/53 全部通过**（含 3 套真实工程无头验证与 CLI `audit`/`report` 实测）。
- **推荐下一会话开场**：
  > 「先看 `docs/PROGRESS.md`、`docs/architecture.md` 和 `ACCEPTANCE.md`，我们推进队列第 1 项（P1 · T6）：实现 `eval_models.py` 多厂商大模型横评脚本（覆盖 ≥8 家主流兼容 OpenAI 接口厂商），跑通统一测试集评测并输出脱敏对比报告。」

---

### 上一次会话交接摘要（2026-12-05 · P0 T2 & T4 完成）

- **本次会话完成（`.esch2` 原理图网表解析 + AI 语义增强层 + M1 排针语义标脚写回 + M4 隐式差分对与运放去误报）**：
  - 新增 `src/layout_polish/parser/esch2_loader.py` 并集成至 `eprj3_loader.py` / `parser/__init__.py`：按官方 `easyeda-eprj3-format` 与 `TYAxisDirection` 规范解析 `.esch2`（`SYMBOL`/`DEVICE`/`SCH_PAGE`），统一 Y 向上坐标、合并多部件器件（`U4 STM32F405RGT6` 64 脚、`U4 LM324PWRG` 14 脚）、并查集还原导线/T 节点/线标 `NET`/电源端口/`Short-Symbol` 连通关系与 `RECT`+`TEXT` 原理图功能框注释，3 套真实工程命名网表与 PCB `PAD_NET` 达 **100%** 一致（`stm32f405_board` `248/248`、`current_0_20ma_board` `168/168`、`usb_hub_board` `220/220`）；
  - 新增 `src/layout_polish/agent/semantic.py` 与 `src/layout_polish/agent/pin_semantics.py`：构建「离线确定性原理图规则 + 可选 LLM（默认 `Google-Gemini` via `llm_client.py`）+ 严格零幻觉/防篡改护栏」双层语义架构，无 API Key 或断网时零中断回退离线规则；
  - 升级 `src/layout_polish/checkers/diff_pair.py`（新增 `audit_diff_pairs` 与 `DiffPairAuditResult`，保持 `check_diff_pairs` 向后兼容）：在 `stm32f405_board` 上成功捕获隐藏隐式 USB 差分对 `PA12`/`PA11`（`26.439mm`/`26.452mm`，Skew `0.013mm`）；在 `current_0_20ma_board` 上精准排除 `U5(INA199A1DCKR)` 模拟输入 `IN+`/`IN-` 误报；构造 USB/CAN/RS485/ETH 隐式矩阵识别率 **100%**（≥90%）、物理线长差误差 `<0.01mm`（<0.1mm），且不误判单端 `CAN_TX`/`CAN_RX` 与 `UART_TX`/`UART_RX`；
  - 新增 `src/layout_polish/optimizers/pin_labels.py` 并接入 `services.py` 与 `cli.py`（新增 `layout-polish pin-labels` 子命令、升级 `layout-polish audit --vendor`）：结合 `.esch2` 与 AI 语义为排针/接口自动生成简洁功能丝印（如 `GND`/`3V3`/`5V`/`SCL`/`SDA`/`SWDIO`/`SWCLK`/`IOUT`/`VIN`），复用 `SilkscreenObstacleMap` 无碰撞选位与 `Epcb2Writer` 写入 `TPcbString` 规范 `STRING` 图元（快照 + LF + `format validate` 零新增 ERROR 门禁 + 幂等去重）；3 套真实板实测 **100% 语义准确率（≥95%）**、**62/62 引脚全部零碰撞落盘**（`stm32f405_board` 40/40、`current_0_20ma_board` 14/14、`usb_hub_board` 8/8），全部通过 `lceda-pro format validate` 与实机 `open --headless` / `session close --destroy` 复验；
  - 新增 `tests/test_esch2_and_semantics.py`（9 项测试覆盖 3 套真实板网表一致性、Y 轴翻转/T 节点/多页合并、M4 隐式差分矩阵与运放去误报、M1 标脚准确率与 3 板真实写回/无头打开、LLM mock 护栏与离线回退），同步更新 `docs/PROGRESS.md`、`docs/architecture.md`（追加 ADR-009）、`ACCEPTANCE.md`（T2 & T4 置为已完成）与 `README.md`。
- **验证状态**：`PYTHONPATH=src python -m unittest discover -s tests -v` **44/44 全部通过**（含实机 `JLCEDA Pro 4.1.123.e61f456f` 格式校验与 3 套真实板无头打开/销毁闭环）。
- **推荐下一会话开场**：
  > 「先看 `docs/PROGRESS.md`、`docs/architecture.md` 和 `ACCEPTANCE.md`，我们推进队列第 1 项（P0 · T5）：实现 M5 常见电源模块（DCDC/LDO 等）地回流平面跨分割与模拟/功率混排 2D 几何检测，并生成可视化 SVG/HTML 前后对比诊断报告，补充真实工程与构造测试。」

---

### 上一次会话交接摘要（2026-12-05 · 纯 CLI Agent + Gemini 接入）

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

## 交接摘要（2026-12-12 · Windows 交付复验）

- 分支 `codex/release-ready`。13 个补丁按顺序恢复，作者显示名采用 GitHub 用户名。保留原始补丁包，未更改原工作区的源码或发布远端。
- `93c15b6` 涉及 `.gitattributes`、CI、`scripts/build_studio_exe.py`、`scripts/check_wheel.py`、`cli.py` 和 Windows/示例下载测试。`748d4b6` 修正 `agent/recommender.py` 和 `tests/test_real_boards.py` 的差分建议。`d3db538` 隔离 wheel 安装，统一 `tests/_test_helpers.py` 与三组写回测试的临时会话打开、回收和断言。
- `README.md`、`ACCEPTANCE.md` 与 `docs/CLAIMS.md` 已同步本次测量和限制。全新克隆离线 735 通过、73 跳过，真机环境全套 737 通过、71 跳过，两轮均无失败。证据、前端和文档检查通过。Windows CLI 管道读取 JSON 时可用 `python -X utf8 -m layout_polish.cli` 明确输出编码。
- 下一会话先核对现有桥接，确认不会打断使用中的服务，再验证本轮 Studio 与插件联动。随后从故障板和整改板开始冻结工程基准，区分板级人工真值、注入案例与未覆盖项。未运行付费模型或远程 CI。

## 最新交接摘要（2026-12-12 · Studio 限定位号整改）

- `agent/chat_scope.py` 解析本次中文限定要求，`parser/eprj3_loader.py` 保留器件锁，`server/app.py` 在聊天路由前解析位号并复核预演操作，`services.py` 为批量预演绑定目标文件路径摘要。范围仅覆盖单板位号丝印，未实现跨轮继承、区域或位号范围表达式。
- `studio/src/App.tsx`、`components/ContextDrawer.tsx`、`types/studio.ts` 和前端构建产物已同步。每条聊天预演使用自己的令牌，旧消息无法借用新预演确认。浏览器已验证 USB HUB 双位号预演、逐项差异和无效位号拒绝。
- `tests/test_chat_scope.py` 的 9 项测试及全量套件已运行。临时副本实际写回通过格式校验，验证结果见 `ACCEPTANCE.md`。已重建本地便携 ZIP，未替换使用中的旧桥接或上传发布包。
- 后续建议优先做按网络或器件限定的只读诊断与追问，保持跨轮写回默认不授权。继续使用 `codex/release-ready`，不要覆盖原工作区。

## 分支集成 Stage 1（2026-12-12 · feat/docs-skill-ci 提取，本地提交未推送）

- 基线：本地 `main` `084caed`（`origin/main` `8265253` + web_dist 新鲜度修复）。优先级规则：今天 main 内容为基线，分支冲突时 main 胜出，分支件适配或丢弃并记录。
- 提取自 `origin/feat/docs-skill-ci`（tip `367ecda`，base `4ba3214`）：用户态 `SKILL.md` + `skills/layout-polish/SKILL.md`、`src/layout_polish/mcp_config.py`、`tests/test_mcp_config.py`（4 测试）、`docs/images/` 4 张 PNG；`mcp-config` 子命令按当前 `cli.py` 结构接入（`cmd_mcp` 后、`mcp` parser 后）。
- SKILL 两份已按当前 main 重写且保持一致：MCP 9 工具更正为 18 工具全表（参数对齐 `TOOL_DEFINITIONS` schema），新增选择性修复（只修选中、D 类永不可修）、执行令牌绑定预演→执行、egress 确认（默认离线、未确认回退 rules 并出清单；onsite 默认零外联）、Finding A/B/C/D 分级、第三方示例板 opt-in 默认不下载、Studio 聊天范围限定；声称不超出 `docs/CLAIMS.md` 口径。
- README 仅增量：首屏加回 6/8 层证据限定一行（离线首跑、无人工真值）+ SKILL/mcp-config 入口；引用 Studio 实机图与 M1 前后对比、M5 红线图（样本口径标注）。`architecture_overview.png` 图内仍写「9 Tools」已过期，文件保留但暂不引用，待重绘后再入 README。
- 丢弃记录：分支 `ci.yml`（main CI 更新）；分支 `README.md` 整版（main 为今天版本，仅取增量）；`tests/test_mcp_server.py` 的 `discover_executable` mock（main 已有同等 mock）；`tests/test_esch2_and_semantics.py` 的无 CLI 跳过断言改动（弱化 `format_ok`/无头打开断言，与今天语义冲突，丢弃；如后续 CI 需要无 `lceda-pro` 环境再单独评估）。
- `mcp-config` 实测：claude/codex/cursor/generic 四 client 输出均为合法 JSON，`command`/`args`/`env.PYTHONPATH`/`PYTHONUTF8` 指向当前包，codex 附 TOML 片段，`--lceda-bin` 全局参数位置正确。
- 验证：三道 gate（`check_docs` / `check_evidence` / `check_frontend_freshness`）通过；全量套件 824 项 OK（skipped=17；基线 820 + 新增 test_mcp_config 4 项，新鲜度失败已由 `084caed` 修复）。PNG 为二进制，本地提交可，snapshot 推送法无法携带，推送时需另行处理。

## 分支集成 Stage 2(a)（2026-12-12 · feat/drc-gate-eval-t6 样本+评测文档，本地提交未推送）

- 基线 `3dc137d`（824 测试 OK，skipped=17，三 gate 过）。优先级：今天 main 胜出。
- RA6E2 入仓 `samples/official_ref/ra6e2_eprj3/`（Apache-2.0 核实，repo-only 例外：不入 wheel、不进 examples_manifest bundled/downloadable，6 块 opt-in 政策不变）；脱敏复核通过（owner/user 字段全空、无个人路径）；`evidence/manifest.json` 新增 `official-ref-ra6e2` 条目（PCB1.epcb2 SHA-256 `95e445c1…ebfb8e`），policy 句同步注明唯一例外。
- `eprj3_example` **未入仓**：上游 `easyeda/easyeda-eprj3-format` 无 LICENSE，分支 NOTICE 的 MIT 声称无依据已更正；`samples/official_ref/NOTICE.md` 改为引用条目（上游 URL、未核实状态、手动获取法）。
- 评测文档入仓并降口径：`official_boards_eval.md`、`ablation_g0_vs_g2.{md,json}` 顶部加口径横幅（分支历史实测/单模型 3 自研板/G2 真值引擎自算 100% 为构造必然、不得单独作标题）；CLAIMS.md 登记 3 行。
- `agent/ablation.py` + `scripts/run_ablation.py` 适配今天代码：接 egress manifest 门禁（非本地未授权零请求、不写报告，`--allow-cloud-egress` 显式授权）；`response_format` 参数丢弃（main 唯一网络出口无此参）。
- `eval_tasks.py` 仅取 analog_nets 护栏提示词增量。
- 丢弃记录：`multi_model_eval.{md,json}` 分支版（预设 12→10 倒退、Gemini 0/8 为网络 502 故障跑、DeepSeek 8/8 与 main 已登记口径冲突，main 版保留）；`llm_client.py` 分支全部改动（早于 egress 门禁：dedicated key env / NO_PROXY 改写 / response_format 降级重试均不移植）；`eval_matrix.py` 分支改动（`--all-presets` 依赖被丢的 llm_client 件，且报告模板含 `.env` 明文命令示例，不取）。

## 分支集成 Stage 2(b)（2026-12-12 · 4 类误报修复 hunk 级移植，本地提交未推送）

- Stage 2(a) 验证：`92c1b1d` 全量 826 测试 OK（skipped=17），三 gate 过。
- 四修复在 main 均不存在（非已演进），全部移植到今天代码，保留 A/B/C/D 与 dedupe 语义，无阈值改动：
  1. 反焊盘洞（`split_plane_audit._is_via_antipad_void`：gap≤1.8mm + 过孔/通孔焊盘 + 两侧 28/44mil 同网铜连续才豁免；2.54mm 真槽缝保留）+ 同域直流电源轨（GENERAL+POWER_NET_RE，适配补 `VBUS` 子串判据与 ground_plane 对齐）不报跨分割。
  2. 逻辑门/负载开关误报 DCDC（`_REGULATOR_EXCLUDE_RE` 增 SN74/74HC/74LVC/CD74/TPS229/AP228/RT974 + 「负载开关/逻辑门」描述词）；附带 LDO 位号召回（`LDO\d+` 位号 + 无型号文本）。
  3. VBUS/电源轨误归 HIGH_SPEED（`ground_plane` 过滤 POWER_NET_RE 与含 VBUS 网络）。
  4. 晶振差分误配（XTAL/OSC/X\d* 前缀屏蔽）+ GPIO/SCL/SDA/UART/BOOT/RST/EN 数字网归类 + analog_nets 电源网护栏（提示词 + `_NON_ANALOG_POWER_NET_RE` 拒绝，保留今天 adjudication 结构）。
- 真板数字前后（引擎直查 `check_ground_system`，非报告截断 25 条口径；前=92c1b1d，后=本批）：
  stm32 跨分割 48→40（ERROR 18→15）；current 54→46（14→13）；usb_hub 70→51（29→23）；
  RA6E2 PCB1 22→20（4→3，3V3 电源轨误报消除）且电源模块 0→LDO1(LDO) 检出。
  M4 差分对四板不变。减少项均为电源轨/反焊盘误报，未见真信号跨分割被吞（槽缝单测护栏）。
- 测试：`tests/test_official_boards_and_ablation.py` 适配版 8 项（删 eprj3_example 入仓断言与 llm_client 硬化测试，新增逻辑门/负载开关与 VBUS 轨两项）。
- 钉住数字更新（同批）：林海主控 findings 76→68、电源板 12→10、电源板 m5_issues 7→5、USB 跨分割 70→51；均为上述误报消除，测试注释已标注来源，非放宽检查。

## 分支集成 Stage 2(c)（2026-12-12 · 原生 DRC 门禁 + CI 退出码，本地提交未推送）

- Stage 2(b) 验证：`660042f` 全量 834 测试 OK（skipped=17），三 gate 过（首跑 4 项钉住数字失败已按误报消除更新并 amend 重跑全绿）。
- `bridge/drc_gate.py`（617 行）拆为 `drc_gate.py`(354) + `drc_models.py` + `drc_probe.py`（JS 探针）。隔离临时副本执行、只关自己建的 headless session、不碰 GUI、不停/重启 lceda-pro。
- 接入今天写回系统：`run_chamfer/run_gnd_vias/run_silkscreen/run_pin_labels` 在执行令牌门禁+审计 begin+写租约之后捕获写前 DRC 基线，写后比对；`verify_drc` 进令牌 binding（预演绑定）；失败恢复 writeback 快照并 SHA-256 校验（与现有 transaction rollback 同一快照机制，不重复造回滚），`error_code=DRC_GATE_FAILED`、回滚失败 `STATE_UNKNOWN`；审计 `execution_finished` 事件记录 drc_gate 摘要。
- verification_scope：通过仅升级 `drc` 一项为 verified，连通性/电气功能恒 not_verified，代码/CLI/文档无「电气已验证」声称。离线/未就绪诚实 `OFFLINE_SKIPPED`（passed=null，不阻断也不冒充通过）。
- `LcedaCli.invoke_code_file` 恢复但保留今天 experimental gate（`LAYOUT_POLISH_ENABLE_EXPERIMENTAL_CLI=1` 才可达 open/invoke/close）；本 VM 无 lceda-pro，live DRC **pending-live**，`test_drc_and_rollback.py` 9 项 mock 测试过、1 项 live 整测 skip。
- CLI：四写回命令 `--verify-drc`（门禁失败退出 1）；`audit --fail-on none/error/warn` + 退出码 0/1/2（参数/环境）/3（解析失败），默认行为不变。
- 未接：selective-fix 多批次事务未接 DRC 门禁（需单独设计批次级快照语义），列为后续；MCP/Studio 未暴露 `--verify-drc`。

## 可信度计划（2026-12-13 夜 · 本地提交未推送）

- 起点 `30f1e9a`（856 tests OK skipped=18）→ 终点 `8fd8e4b` + 本综合提交（951 tests，skipped=19，expected failures=5）。提交链：`e51c08c` manifest 扩至 29 板（4L×10/6L×10/8L×9，下载校验、许可核查、层数直读，全部 default_download=false，零设计文件入仓）→ `a8206e7` KiCad numeric-net 解析修复（19 板语义层打开：M3 0→102、M4 0→152、层 UNKNOWN 28/110→3/110；无声明 id 报 D 类不猜名；KiCad 丝印未转换 D 类明示）→ `a41f3b6` headline 刷新 → `473b802` L0–L4 验证等级注册表 + check_docs gate → `a2fba1e` UNKNOWN 四处静默修复（空板/无丝印/无板框 D 类、DNP token）→ `91af384` taxonomy 43 例（DEF-TAX-01..05 xfail 钉住）+ 多层不变量 11 例 + corpus pins → `b9d6220` DEF-ECO-01 磁盘 diff 修复 → `9a41e82` DEF-BOM-01 空文件 vacuous PASS 修复 → `8fd8e4b` DEF-COH-01 域混排注册 + FINDING-COHERENCE 文档。
- 索引：`docs/CREDIBILITY-PROGRAM.md`；等级全表 `docs/VERIFICATION-LEVELS.md`（35 行）；协议 `docs/FINDING-COHERENCE.md`。A–E 五份交付物（审计/覆盖率/缺陷/修改记录/下一阶段建议）在仓库外工作区，不入仓避免双维护。
- 诚实边界不变：无逐 finding 真值集（P/R 不可测、语料计数≠准确率）、6/8L 无人工角色真值、BOM 无真实工厂样本、ECO 未真机、11 项 pending-live + DRC + 插件 D 类未清账。未修缺陷：DEF-TAX-01..05、DEF-COH-02/03、PCB10 伪影、M5 U3 误分类、zone 多层缺口（watchy/hslink-pro）、M6c 无消费者、无 --multilayer-config、STM32 约束单未收录、USB 镜像丝印、architecture_overview.png 待重绘。
- 待用户：本地领先 origin/main 17+ 提交推送（含 PNG/RA6E2 二进制，需本地 git push）、删除 local-work-20261212 分支、Windows 重打包 .eext、一次 GUI 会话清 pending-live、CI 首跑。
