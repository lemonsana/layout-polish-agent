# LayoutPolish Agent｜嘉立创 EDA 打板前审查与丝印整改

> AI Agent 赛道 · `#嘉立创EDA AI生态热身赛` · [CI 运行记录](https://github.com/lemonsana/layout-polish-agent/actions/workflows/ci.yml)

在已有的 `.eprj3` 工程里，定位丝印冲突、去耦拓扑、差分线长和参考地跨缝问题。Studio 把整改建议按风险排序，点击证据可回到板上对应位置。写回前可以逐项核对变化。每条工程判断都标注证据等级与验证边界——凭什么相信它，可以逐项查。

[三板实测](#demo-results) · [故障与整改对照](./examples/faulty-vs-fixed/README.md) · [验收表](./ACCEPTANCE.md) · [能力与证据](./docs/CLAIMS.md) · [验证等级 L0–L4](./docs/VERIFICATION-LEVELS.md) · [示例板（29 块可选下载）](./examples/README.md)

可通过 Studio、嘉立创插件、CLI 或 **21 个 MCP 工具**使用。模型评测、版本兼容与多层板验证范围见下文。其中 6/8 层角色/事件/缝合数字为 KiCad 板离线首跑、无人工真值，不是真机验证结论（证据等级见 [docs/CLAIMS.md](./docs/CLAIMS.md)）。

在 Claude Code / Codex / Cursor 等 AI 宿主里用：`python -m layout_polish.cli mcp-config --client claude --skill-path` 导出可直接粘贴的 MCP 配置，配合用户态 Skill [SKILL.md](./SKILL.md)（或 [skills/layout-polish/SKILL.md](./skills/layout-polish/SKILL.md)）零额外 API Key 挂载，默认离线 rules、dry_run 预演后才写回。

---

## 一、项目简介与解决的核心痛点

面向高校电子类学生与初中级硬件工程师在 **PCB 布局布线完成 → 打板前** 的中后期收尾痛点，**LayoutPolish Agent** 提供「**1 大自动美化 + 4 大隐性布局布线体检**」的确定性工程引擎 + AI Agent 闭环：

1. **M1 · PCB 丝印全局无碰撞智能排版 + AI 语义标脚（美化主菜）**：
   - 解决原生「属性位置」大面积压焊盘/压过孔/互叠、「自动裁剪丝印」切残文字的痛点；
   - 自动消除压焊盘、压过孔、丝印互叠、出板框与不规范倒字（统一 0°/90°），结合原理图 `.esch2` 与 AI 自动为排针/电源/通信接口生成功能丝印（如 `5V/GND/TX/RX`）并安全写回 `.epcb2`。
2. **M2 · 直角/锐角走线检测 + 安全 45° 自动倒角修复**：
   - 精准定位 $\le 90^\circ$ 走线拐点（酸蚀陷阱与高频反射风险），在碰撞预检安全区域自动倒 45° 斜角并安全写回工程。
3. **M3 · 芯片去耦电容布局与“防串接”拓扑体检**：
   - 检出普通 DRC 无法发现的新手误区：去耦电容距 IC 电源脚过远、走线顺序反了（先过芯片再接电容）、多电容错误串联及电容 GND 过孔偏远。
4. **M4 · AI 隐藏差分引脚识别 + 差分线等长/并行体检**：
   - 规则 + 大模型双引擎识别 USB / CAN / RS485 / 以太网等差分对（即使网络名随意命名，也能结合芯片引脚定义识别），精确计算物理线长差（Skew）。
5. **M5 · 多地系统（AGND/DGND/PGND）识别 + DCDC/LDO 电源模块地回流平面 2D 体检与红线报告**：
   - 解析真实 `POURED` 实铺铜与禁布区，自动识别 `SY8089`/`MT3608`/`TLV75733`/`LP5907` 等电源模块及模拟/功率功能域，检查参考层 GND 覆盖率、输入→芯片→输出回流连续性、就近地过孔、多地漏单点汇接、2D 跨分割走线及统一地下的模拟/开关电源混排风险，并生成零依赖交互式 SVG/HTML 红线与前后对比报告。

### 新增：多层板叠层感知（2–8 层）与 KiCad 支持

6. **叠层解析**：直接读取工程文件里的 `LAYER_PHYS` 与 `PREFERENCE.preferenceConfig`，还原真实叠层（铜层顺序、介质厚度、材料），不再靠层号猜。注：与嘉立创标准叠层模板（如 `JLC04161H-7628`）的自动比对尚未实现——真机轮次中是人工核对叠层一致，工具本身只解析并报告工程内叠层。
7. **每层功能识别**：不按层数套规则，而是识别每一层的功能——信号层、地平面、电源层、混合层。判断依据是铺铜网络 + 覆盖率 + 连通性 + 走线统计，线宽与铺铜大小只作佐证，不单独定性。每层角色附证据与置信度。
8. **跨层连接**：还原过孔类型（通孔 / 盲孔 / 埋孔）与跨层范围，记录每一次换层事件（哪根线、从哪层到哪层、参考层是否变化）。真机实测：林海飞控主控板 86 个换层事件、85 个换层过孔，USB DP/DM 各换层 2 次，坐标逐项核对一致。
9. **人为确定 + 机器检查**：使用者可以直接指定某一层就是电源层（写 JSON 标注文件），机器仍会跑自己的推断，两边不一致时报出 disagreement、两边证据都摆出来；标注不存在的层会被直接拒绝，不会悄悄忽略。
10. **KiCad 只读解析**：纯标准库解析 `.kicad_pcb`，可直接读 KiCad 板子跑同一套角色识别与换层分析。实测 ErdemA33 STM32F405 飞控板：角色与手工核对一致，USB 两根线各换层 2 次。KiCad ≤7 的数字网络格式（`(net <id>)`）按文件内声明名解析——此前 19 块这类板曾被静默降级（M3/M4 全零、「无地铺铜」误报且无提示），修复后层 UNKNOWN 28/110 → 3/110；无声明/冲突 id 报 PARSER D 类不猜名，KiCad 丝印未转换时 M1 明示不适用，`M1=0` 不等于无冲突。
11. **支持范围门禁**：2 / 4 / 6 / 8 层支持，10 层及以上明确报“不支持、无法判断”，不硬猜。2 层板输出与旧版逐字节一致，零回归。

### 在 Studio 里限定丝印修改范围

打开 `samples/usb_hub_board`，在「AI 副驾驶」输入：

> 先检查，只改 R1、C1 的丝印，不动走线，其他问题只给建议

本地规则在模型路由前识别这类指令。预演只允许调整当前板的 R1、C1 位号丝印，其他问题按优先级给出建议，不加入写回。样板预演中有 2 处位号调整，全板丝印冲突从 29 处降至 27 处。展开「逐项差异」核对坐标后，再从这条消息确认。发送新指令或切板后，旧消息不能再确认。

- `只检查丝印，不要修改走线`：执行只读体检，不生成写回操作。
- `只改丝印，不动走线`：限当前板可移动的位号丝印，排除隐藏、锁定和重复位号。丝印重排可能调整位置、朝向、字号与线宽，不新增标脚。
- 指定位号时请逐个列出，例如 `只改 R1、C1 的丝印`。范围写法（如 `R1-R5`）、模糊区域和冲突要求不执行。此处的限制仅针对本次聊天指令，不是跨轮记忆或整个工程的永久设置。

### 新增：选择性修复（只修你点的）

- 体检结果按条列出，每条有稳定 `finding_id`；你单选、多选或全选，只修选中的，没选中的绝不动。
- 每条修复执行前重读真实工程状态做预检（基线变了就拒绝），执行后逐条验证：`APPLIED_VERIFIED` / `APPLIED_UNVERIFIED` / `FAILED` / `BLOCKED` / `SKIPPED`，一键修复只是你主动选的批量操作，不是默认行为。
- 真机实测（隔离板）：146 条发现中 34 条可修，选中 3 条全部 `APPLIED_VERIFIED`，未选中项经全量快照对比确认未被改动；M3 去耦类无写回通道的仍被明确拒绝，不静默丢弃。
- 修复双模式（后端，`repair_modes` 白名单写死）：手动四开关（AGND/DGND 连接/地网合并/未确认铺铜/参考层，显式授权写入审计日志）与自动三档（保守=丝印/倒角/落同网地平面地过孔/缝合孔；均衡加铺铜/参考层须 `--verify-drc` 前后对比；激进加布局移动须过布局判断门）。地过孔必须落同网地平面才计已修复，无平面可落降级标注「仅缩短距离未接平面」且不打孔；缝合孔仅在证据充分（确定缺桥接、双侧连续地平面、同名地网）时打。未授权动作被拒并指明缺的开关/档位。布局判断门（`layout_gate`）：去耦/回流发现修复前先分级——布线级（补落平面孔/缝合孔）与布局级（电容离引脚过远、无落平面位置、回流断裂需移器件、分区重叠）；布局级只出影响面评估（移动器件数、波及网络、预计收益、风险，见 `findings` 的 `layout_gate_assessments`），用户以评估哈希（`--layout-gate-approved-hash`，绑定评估与板指纹、写入执行令牌与审计）确认后才进修复，未确认不执行任何布局级动作，旧布尔标志不单独放行。布局移动修复器为后续阶段，确认评估不等于已修复。Studio 已接修复模式 UI（手动四开关/自动三档/权限四模式选择、自动审查未解锁时显示人工决定 x/30 进度，设置透传 selective-fix）与 finding 右侧 AI 证据侧边栏：点 finding 打开，三类问题（为什么报/为什么这么修/不修会怎样）由后端 `POST /api/studio/evidence-qa` 组装证据包（finding 证据、规则 ID/依据、before/after、未验证项，finding 服务端重收集防伪造）；有模型时回答强制引用证据编号+规则 ID，引用校验不过整答拒绝并明示不知道，无模型/egress 未确认降级结构化证据展示、绝不虚构。侧边栏与模式 UI 未真机点击验证（pending-live）。权限四模式（`permission_modes`，`--permission-mode`）：只读模式零写（仅预演）/ 授权更改逐项审批（默认，批量批准不计经验）/ 自动审查（人工决定满 30 次且跨 ≥3 会话或 ≥2 板解锁；经验桶=动作×风险×对象类，Beta 后验下界 low n≥10/≥0.85、medium n≥20/≥0.90，低置信回退逐项并标注理由；只记人工决定不喂自动执行，一次拒绝冻结桶）/ 完全权限（保留事务回滚/状态重读/审计）。硬清单永不自动永不学习：AGND/DGND 连接、地网合并、参考层、改电容值/电源网、REVIEW/UNKNOWN，完全权限下仍需手动开关。经验存 `~/.layout_polish/repair_experience.json`（`--experience-store` 可注入），`permission-experience show/clear/pause/unpause/unfreeze` 可查看、清零、分桶暂停/解冻；判断依据（basis）写入审计哈希链。Studio 模式 UI 已接线（见上），真机点击待验证。

### 新增：ECO Diff 视图（只看本次修复改了什么）

- 修复做完，Diff 视图按 `finding_id` 分组展示本次修复会话自己的操作日志：改了什么、改前值、改后值、逐条验证状态，一目了然。
- 只渲染本次修复的操作日志；FAILED / BLOCKED / SKIPPED 的项永远不会看起来像已应用；你在嘉立创里手动改的东西不在这份 Diff 里，覆盖范围如实说明。
- 不读第二版板子、不做跨版本对象匹配，算法与 eprj3-lens 的状态匹配语义 Diff 完全不同；**跨版本语义 Diff 为 L0、明确不做**，ECO Diff 只有本次修复的 op-log / 前后记录，不得混称。通过 `POST /api/studio/diff` 提供，并已内嵌 Studio preview/apply 呈现；磁盘选择性修复的 Diff 由本次会话记录的 applied_actions 渲染，带板指纹/快照/写回哈希链接。未真机核对。

### 新增：数据手册约束单（按芯片查手册，不靠记忆）

- 每颗芯片一张约束单：只收与体检有关的约束（引脚定义、极限值、推荐工作条件、典型应用、布局要求），每个值都读自真实数据手册并标注来源章节，拒绝凭记忆填数。
- 随仓库发布 3 张试点约束单：MP1584EN（buck，12 条）、AMS1117-3.3（LDO，8 条）、ME6210（LDO，6 条）。另有 STM32F405 的约束单已生成，待人工复核后决定是否收录。
- 约束单 schema v2：每条约束带出处等级 A/B/C（C 级永不是数据手册要求）、原文引用、MANDATORY / RECOMMENDED / ADVISORY 三档、能否验证、置信度、人工确认、修复权限、启用开关；来源页码缺失时必须如实标注“已查无页码”，不能编造。
- M3 / M5 默认关闭约束单检查，开启后用 `--constraint-sheets bundled` 接入；DS 类发现只给建议、不自动修（没有对应的修复器，`AUTO_FIX_ALLOWED` 也只是建议元数据，Finding 层硬门禁）。覆盖缺口不静默：`audit` 报告恒带 `datasheet_coverage`（默认关闭时 `enabled: false` 并逐芯片报 `sheets_not_loaded`；开启后逐芯片报已覆盖（含数据手册 revision / 约束单版本）或缺口原因——型号未知、无匹配单子、单子无启用约束、仅 C 级证据），`findings` 对未覆盖芯片产 `DS_COVERAGE_GAP`（UNKNOWN、人工复核、不可自动修复）；同器件不同数据手册版本在加载时大声拒绝。约束单无过期日期字段，版本新旧靠 revision 明示 + 人工核对。管理命令：`layout-polish constraint-sheets sheets/show/edit/delete/enable/disable/import/export/conflicts/resolve/user-add/user-list`（12 个）。
- 现场生成管线：对一块新板，先识别芯片清单（按板配对各自的原理图，型号来自原理图/BOM，未知不猜），再下载数据手册（ST、TI 直链；LCSC 只能打开产品页，型号搜索走不通），最后按五站法抽约束并过校验门。没有公开数据手册的芯片如实报 `not_found`，不编一张假的。
- 诚实边界：真实 PCB 元器件不带 Value / 型号属性，电容电感值只在原理图里，所以 M3 的值检查需要原理图值，没有就判 `CANNOT_JUDGE`，不硬判。

### 新增：多层板 Phase 4（回流风险分级 + 6/8 层离线首跑）

- M5 回流风险按半边分级：输入半边（输入电容 → 芯片地）与输出半边（芯片地 → 输出电容）各判一档——A 确定（通或断，都是确定的）、B 潜在风险、C 无法判断。B/C 永远不标为“违规”，也不输出“电气安全”结论。
- 多层板配置与分派分离：严格 JSON 配置（默认值就是当前常量），按角色表分派到 M3/M4/M5；M6c 缝合规则（只认“跨接”不认“靠近”）已接入检查链：多层板 `audit` 的 `M6_multilayer.stitching`（含按证据依据分解的 `reason_counts`）、`findings --include-m6` 的 `STITCHING_*` 统一 Finding（B=潜在风险/REVIEW、C=无法判定/UNKNOWN，永不判违规、不可自动修复）与跨模块证据关联。参考平面角色不可确认（UNKNOWN/UNUSED_DECLARED）时判 C 待人工标注，不以“缺桥接”报 B。
- BSD 板回流验证（摩托车盲区监测板，MP1584EN + AMS1117-3.3，外部真板离线审计，非嘉立创 GUI 真机轮次）：M5“完整回流”的主张在这块板上**不成立**——LDO 回流确实断开（2.04 mm 地缺口），buck 电感压在参考平面分割线上（66.7%）；顺带定位并修复了 3 个引擎缺陷（带续流二极管的 buck 被误判成 boost、约束单型号匹配漏了真实 BOM 后缀、雷达模组焊盘在源文件里就偏了 7200 mil，不是解析器 bug）。修复后重审：PCB1_1 0 条 DS 发现，15 项 DS 实测全部通过，这次是真的 0，不是检查没跑起来。
- 6/8 层 KiCad 板引擎离线首跑（2026-12-11，用户批准后首次运行；无人工层功能真值、无嘉立创 6/8 层真板验证）：6 层 STM32H7 板角色表与模板一致（SIG/GND/SIG/SIG/PWR/SIG），309 个换层事件，缝合 A 85 / B 224 / C 0；8 层 Zynq 板 1 层 UNKNOWN、3 层 UNUSED_DECLARED，471 个换层事件，缝合 A 0 / B 405 / C 66。数字为 2026-12-11 首跑口径并钉进 `tests/test_kicad_6l8l.py` 精确断言；此后 M6c 证据分级修正（参考侧不可确认 B→C、桥接存在量词）会让 B/C（及 6 层 A）分界漂移，板文件在场复跑失败即按新口径重钉，不静默改数。8 层板角色识别不如 6 层干净是如实记录：系统按规则报 unknown 而不是强行归类。

### 新增：原理图级检查 + BOM 门禁（投板前最后一道门）

以前原理图只是体检的数据来源，从没被当作检查对象；BOM 只核对位号和数量。这一批把两块补上：

- **原理图级检查 `schematic-check`**（MCP `schematic_check`）：悬空引脚（S1）、悬空网络（S2）、原理图引脚号与 PCB 焊盘号集合不一致（S3）、引脚网名与焊盘网名不一致（S4，别名感知——`PB2` 与 `BOOT1` 这种同网异名不误报）、电源型引脚落在非电源网络（S5）、阻容感值写错格式（S7）。S3/S4 是 ERROR，其余 WARN。实测：3 套样本 0 发现，S4 具名比对 244+164+213 次 0 不一致；林海飞控 5 板 0 发现（S4 比对 482 次）；BSD 板查出雷达模组 U7 在原理图里整排引脚未接线——正是这类脱节最容易废板。
- **BOM 门禁 `bom-gate`**（MCP `bom_gate`）：在 `tapeout-check` 三方对照（G1 位号、G2 数量）之上加硬门禁——BOM 值与原理图值不一致（G3）、BOM 型号与原理图型号不一致（G4）、不贴件（DNP）出现在 CPL 里（G5）直接 FAIL；PCB 器件缺失于 CPL（G6）先 WARN、`--strict` 升级 FAIL；BOM 封装名与原理图不符（G7）WARN。**缺外部 BOM 判 `UNMEASURED`（退出码 2），绝不靠“自己和自己对得上”冒充 PASS**；CI 场景加 `--require-bom` 升级为 FAIL。
- 三态退出码与 `tapeout-check` 一致：`PASS=0 / FAIL=1 / UNMEASURED=2`，WARN 不阻塞。变异测试逐项验证判级：删位号、改数量、改值、改型号、DNP 进 CPL 各自触发对应 FAIL。
- 验证等级 **L2**：证据来自样本派生 BOM/CPL 与损坏变体（缺件/重复位号/封装不符/CPL 出板框/旋转异常/空 CPL 等），尚无真实工厂 BOM/CPL 独立验证，不冒充完整投板门禁已通过。

### 新增：工程可信度体系（验证等级 / 误报漏报分类 / 证据纪律）

「AI 对一块真实 PCB 提出工程判断时，凭什么相信它？」这一问有专门的登记体系，而不是口号：

- **L0–L4 验证等级注册表**（[docs/VERIFICATION-LEVELS.md](./docs/VERIFICATION-LEVELS.md)，35 行）：L0 理论/接口、L1 单元测试、L2 离线样本、L3 真实工程文件、L4 真实 EDA 环境操作+独立复核。每个模块逐项登记当前等级、证据与「升一级需要什么」；等级是证据上限、不是准确率，同一模块对不同输入格式分行登记（如 M1 对嘉立创工程 L4、对 KiCad 输入 L0 不适用并明示）。
- **误报/漏报分类测试**：M1–M5 各建正常、明确错误、边界、合法设计意图、数据缺失、无法可靠判断六类标注用例（共 43 例），检查合法设计不被误判、真问题不被判安全、信息不足时输出 UNKNOWN / NEEDS_REVIEW 而非强行结论。4 个已知缺陷以 `xfail` 钉住，修好会自动变红提醒，不藏不删。
- **没有真值集，就不报准确率**：目前无逐 finding 人工标注集，Precision/Recall 不可测，语料计数明确标注 ≠ 准确率；每条关键声称在 [docs/CLAIMS.md](./docs/CLAIMS.md) 对照证据等级。可靠性审计裁决为「有条件可信」——受控试点 + 人工复核，不是无人值守生产。
- 当前套件：以 CI 与本地 `python -m unittest discover -s tests` 实跑为准；工具/模块/测试函数计数由 `scripts/check_docs.py` 自动校验（见文末自动计数区块），历史数字只代表当时提交。

### 新增：29 块宽松许可示例板（可选下载，默认不下载）

- **4 层 ×10、6 层 ×10、8 层 ×9**，全部宽松许可（MIT / Apache-2.0 / CERN-OHL-P-2.0 / BSD 等），逐块核对 LICENSE 原文、层数直读设计文件、固定上游提交并记录归档 SHA-256。清单见 [examples/README.md](./examples/README.md) 与 `src/layout_polish/examples_manifest.json`。
- **默认不下载、用户自选**：`layout-polish examples list` 查看，`examples fetch <slug>` 下载前展示许可/署名/体积并确认，校验 SHA-256 后按清单子树解压到本机缓存，哈希不匹配拒绝安装，下载内容永不执行。**仓库零第三方设计文件**；只有作者自绘三块板随软件打包。第三方板保留各自许可，不受本仓库 MIT 覆盖。
- 引擎逐板实测（离线、无人工真值）：28/29 解析+审计成功，zynqPCB 因 KiCad 5 时代自定义层名解析失败，已如实标注为解析器缺口；逐板 headline 钉在回归 pins 里，缺缓存时诚实 skip。
- 另有官方参考板 RA6E2（Apache-2.0）仅入仓作离线样本，**不入 wheel、不在可选下载清单**；其原生 DRC 0 违例为历史机器记录，待实机复核。许可未核实的上游示例未入仓，只留引用条目。

### 新增：原生 DRC 门禁与 Live Sync（写回边界再收紧）

- **原生 DRC 门禁 `--verify-drc`**（chamfer / gnd-vias / silkscreen / pin-labels / selective-fix）：在隔离临时副本里跑嘉立创原生 `PCB_Drc.checkDetailed()`，写回前后比对违例（区分已有违例与新增违例）、零新增才通过，失败走既有快照/事务回滚 + SHA-256 校验；接入执行令牌与审计日志。它只升级 verification_scope 的 `drc` 一项，**连通性/电气功能仍为 not_verified，DRC 通过不等于电气验证**。其中 selective-fix 为 fail-closed：基线不可用/不完整则未改盘拒绝，新增违例/复验不完整/超时整批回滚（`--keep-partial-success` 不豁免），dry-run 预演记 `DRY_RUN_SKIPPED` 不写原板。当前为自动测试（mock）等级、**待实机验证（pending-live）**。
- **Live Sync 只读队列**：同步通道只承载 navigate / capture_snapshot 等只读命令，写指令在 manager 与 HTTP 双层被拒绝；真正的写回只能委托既有 mailbox + 执行令牌 + 确认体系，无旁路。自动测试已证无写旁路，真机联动待验证。
- **审计日志查看器**：Studio 侧边栏「审计日志」页只读展示当前工程的授权/执行/验证/回滚记录（跨指纹文件合并、哈希链逐文件校验、篡改明示）；日志不保存令牌与工程内容。面板已实机打开确认，完整点击流待走完。
- **呈现三件套（Studio，pending-live 未真机点击）**：(a) 修复演示链——「一键演示」选中全部可修并 Dry-Run 预演，底部引导条按 选中→预演→修复写回（须再点确认，令牌绑定预演）→DRC 对比（未启用/未返回明示未验证）→审计日志 推进；(b) M6c 换层事件热力层——图层页开关，视口叠加层按事件点密度渲染（A 完整/B 潜在风险/C 无法判定分色，密度仅显示聚合、逐事件判定见 finding；2 层板无事件数据时明示为空）；(c) 证据链时间线——审计页顶部当前板四态判定与证据等级汇总，下方哈希链事件时间线（prev→event、状态节点、依据详情展开：逐项状态/权限判定/修复授权/DRC 门禁/验证范围/未验证项）。
- **Studio T7 工具面板 + 镜像/洋葱皮视口**：SMT 基础库平替与装配图入口进 Studio，底面镜像查看与多层透视叠加；新功能先落引擎 + CLI/MCP，Studio 只做显示接线。

### 两种使用形态：独立软件 × 嘉立创内嵌插件

同一个引擎，两种用法，按你的习惯选：

- **独立软件 LayoutPolish Studio（桌面工作台）**：Windows 便携版（解压整个 ZIP 后双击 `LayoutPolishStudio.exe`），三栏工作台，悬浮圆角胶囊导航，浅色 / Obsidian 深色双主题。`.epro2` 工程直接拖进来就能解包、体检、看报告；写回前自动建快照、可按时间线回看；体检、丝印重排、倒角、改板建议、红线报告都在一个界面里完成，功能最全、看得最直观。
- **嘉立创内嵌插件（`.eext` v0.9.0）**：装进嘉立创 EDA 专业版，`Alt+Shift+L` 呼出浮动工作台，不用离开 EDA。Live Canvas 模式直接在当前画布上改，改完支持 `Ctrl+Z` 一键撤销；画布里的问题点一点「定位」就居中跳转过去。方便快捷，改板不用在两个软件之间来回切。

两种形态共用同一套 M1–M5 确定性引擎与选择性修复入口，改出来的结果一致。

![LayoutPolish Studio 工作台实机截图](docs/images/studio_workbench_real.png)

### 新增：Studio 与插件双向联动（Phase 2）

Studio 不再只是个好看的壳，改的东西能直接回到板子上：

- 嘉立创里点「推送到 Studio」，当前画布就进了 Studio；
- 在 Studio 里预演修复，点「应用到嘉立创画布」，改动走 Live Canvas 原子命令组写回真实画布，提交后重读验证，报的才是 `APPLIED_VERIFIED`，改完支持 `Ctrl+Z`；
- 在 Studio 里点「在嘉立创中定位」，画布直接跳到那个坐标。

真机实测（隔离板，2026-12-10）：M1 预演 33 条丝印改动，应用 33/33 `APPLIED_VERIFIED`，350 ms，独立重读零偏差，重审冲突 29→0。联动的三项后续修复（桥接随 SSH 会话死亡、快照重启失效、预演板子 ID 为空）也已修好并在真机上复测通过。日常使用前置一步：在嘉立创扩展管理器里重新导入一次新版 `.eext`（`dist/layout-polish-agent_v0.9.0.eext`），插件里的轮询器才会在新版里，联动收件箱那一圈才算闭合。

### 新增：WebGL2 视口、二进制几何流与纯 Python 引擎加速（2026-12-19，`f72aeaf`）

保持 ADR-002 **零新增第三方强制依赖**、对外 API / 安全门禁 / 写回契约不变，从渲染、传输、联动和纯 Python 引擎四个层面提速：

- **Studio WebGL2 GPU 视口**（`studio/src/viewport/{triangulate,webglRenderer,spatialPick,geometryDecode}.ts`、`PcbViewport.tsx`）：铺铜/板框/挖槽/禁布区预三角化 VBO 绘制（纯 TS Earcut，`WeakMap` 缓存），走线/弧线/封装外框走 Instanced Capsule 着色器，焊盘与过孔走 Instanced SDF 着色器，内置 Canvas 2D 自动兜底；`split` / `side-by-side` / `onion` 对比与 `bottomMirrored` 共用单 GPU 上下文的 `gl.scissor` + 投影矩阵；丝印文字、M1–M5 红线、模拟域框和洋葱皮箭头置于同步透明 2D Canvas 层（视口外裁剪、小字号跳过）。相机/分割线/拖拽状态移入 `useRef` + `requestAnimationFrame`，拖拽/缩放/悬停零 React 重渲染，前端均匀网格 O(1) 拾取，交互期临时关闭 `backdrop-blur`。
- **`LPGB` v1 二进制几何流**：新增 `GET /api/studio/geometry.bin`（`src/layout_polish/studio/geometry_bin.py`，保留原 JSON 端点兼容）。4 块样本板（`stm32f405` / `current_0_20ma` / `usb_hub` / `ra6e2`）含全量 metadata 包体：`1147→992 KB`、`1102→926 KB`、`1427→1268 KB`、`575→503 KB`（缩小约 11%–16%，编码 `7.0–13.2 ms`）。
- **纯 Python 确定性引擎重构**：新增 `BoardContext`（`src/layout_polish/board_context.py`，单板共享 `CopperLayerIndex` 与空间网格）；`PolygonSlabIndex` 水平扫描线索引 + 精确边界求交（移除 `copper_index.py` 原 6 mil 均匀采样）；`point_to_pad_distance` 解析解与全量 `SpatialHash2D`（覆盖 `power_graph`、`right_angle`、`split_plane_audit`、`esch2_loader` 等）；丝印优化内接安全框快路径、扁平缓存与增量模拟退火；`eprj3_loader` 解码/三角函数缓存（保留 `SHA-256` 缓存键校验）；`write_lease` 保留 `os.scandir` 枚举、逐文件读当前内容判定 claims（`(size, mtime_ns)` 缓存因探针实测可漏报 `STATE_UNKNOWN` 已回退，并有回归测试钉住）。
- **Studio 四态判定面板**：体检面板按 PASS/FAIL/REVIEW/UNKNOWN 分开计数与筛选（已确认/待审/未知，REVIEW/UNKNOWN 不计入已确认问题），单条 finding 显示 verdict；已实机确认（usb_hub：已确认 29 · 待审 84 · 未知 1）。
- **Live Link 事件驱动推送**：`LiveLinkStore` 新增 `threading.Condition` 与 `wait_for_change()`，新增 `GET /api/live/link/events`（SSE，15s 心跳）与 `GET /api/live/link/result?wait_ms=...` 长轮询；前端 `ContextDrawer` 优先事件驱动并保留轮询兜底。`LiveLinkStore.wait_for_change` 单测唤醒 `53.7 ms`（含测试中 `50 ms` 触发延迟，实际约 `3.7 ms`）。

离线单板实测（Windows，Python 3.13.4；单位 ms，依次为 `stm32f405` / `current_0_20ma` / `usb_hub` / `ra6e2`，优化前本地基线 → `f72aeaf`）：

| 环节 | 优化前 (ms) | 优化后 (ms) | 备注 |
| :--- | :---: | :---: | :--- |
| `M5 check_ground_system` | `691.97 / 361.52 / 361.53 / 162.92` | `33.5 / 48.5 / 30.3 / 28.8` | 共享 `CopperLayerIndex` + 空间哈希 |
| `M3 audit_decoupling` | `148.33 / 64.30 / 114.58 / 239.48` | `13.1 / 11.9 / 13.5 / 18.6` | `point_to_pad_distance` + `PolygonSlabIndex` |
| `M2 check_right_angles` | `61.77 / 44.72 / 60.77 / 51.23` | `12.9 / 15.2 / 12.9 / 10.7` | 空间网格加速邻近检查 |
| `M1 optimize_silkscreen` | `690.96 / 886.12 / 758.13 / 3.03` | `271.1 / 332.6 / 293.5 / 4.0` | 冲突仍 `13→0 / 19→0 / 29→0` |
| `build_audit_report` | `958.39 / 531.99 / 605.85 / 919.38` | `90.1 / 102.3 / 91.7 / 163.9` | 整板审计包裹 `board_context` |
| `load_eprj3_project`（热读） | `49.31 / 52.03 / 61.36 / 44.67` | `20.2 / 21.5 / 20.3 / 35.4` | 解码缓存，保留 `SHA-256` 校验 |
| `studio_geometry` 端到端 | `748.6 / 487.0 / 477.2 / 521.6` | `170.6 / 191.9 / 182.6 / 173.0` | 供 Studio 视口拉取 |

> **诚实边界**：WebGL2 视口已在 2/6/8 层板实机确认拖拽/缩放/拾取/单层/底面镜像（6 层 SODIMM 3929 走线、8 层 Jetson Nano 15588 走线；帧率未量化，`onion` 对比视图未验）；便携版 exe 已重打包。**嘉立创实机下的 SSE / 长轮询联动仍待验证**。插件端（`.eext`）三拷贝与 `cli.py` 顶层懒加载本次未修改。

### 不止体检：还能做的事

- **轻量投板签核 `tapeout-check`**：`.esch2` 与 `.epcb2` 位号一致性、外部 BOM 数量与位号一致性、CPL 贴片坐标与旋转角核对，三态退出码 `PASS=0 / FAIL=1 / UNMEASURED=2`，缺 CPL 判 `UNMEASURED` 而不是误判 `FAIL`。
- **逐脚中文改板方案 `advise`**：基于真实体检数据逐脚给改板建议，默认纯离线规则，可选大模型增强，超时自动回退规则。
- **可视化红线报告 `report`**：零依赖 SVG/HTML 诊断报告，可双击打开；支持 `--compare-after` 生成整改前后对比视图。
- **多厂商大模型横向评测 `eval-models`**：10 家 OpenAI 兼容厂商预设，同一提交、同一 3 套真实工程、8 项结构化任务横评（缺省只测当前 `.env` 单 endpoint），已实测 Gemini 8/8 PASS、DeepSeek 7/8 PARTIAL。
- **`.epro2` 规范解包**：云端导出的 `.epro2` 一键转为标准 `.eprj3` 目录，严格遵循官方 Y 轴翻转规范，默认自动脱敏。
- **21 个 MCP 工具**：体检、丝印、倒角、签核、原理图检查、BOM 门禁、评测、选择性修复都可被 AI Agent 直接调用，CLI、Studio、插件三端共用同一服务层。
- **SMT 基础库平替建议 `smt-cost`**：扩展库 0402/0603/0805 阻容按实测焊盘几何严校验英制封装后匹配基础库件，估算每组省下的扩展库换料费；目录为 2026-12-07 静态快照（非实时立创数据），节省为估算、换料前须人工核实库别/封装/引脚，条件匹配（精密/耐压/近值）不计入节省。
- **焊接装配位号图 `assembly`**：离线零外链交互 SVG/HTML，底面自动水平镜像且位号正向可读、1 脚极性点、按值/封装分组焊接清单，可浏览器打印存 PDF；可视化辅助，非生产签核。
- **数据手册约束单 `constraint-sheets`**：见上节，`--constraint-sheets bundled` 接入体检，`layout-polish constraint-sheets` 管理约束单与现场生成。
- **ECO Diff 视图**：见上节，修复会话的操作日志渲染，`POST /api/studio/diff`。
- **原生 DRC 门禁 `--verify-drc` 与 CI 退出码**：见上节；`audit --fail-on error/warn` 给 CI 用（退出码 0/1/2/3，默认 none 恒 0）。
- **示例板可选下载 `examples`**：29 块宽松许可板默认不下载、用户自选，见上节。
- **安全底线**：任何写回先建可回滚快照，写回后调 `lceda-pro format validate` 校验；缺 CLI 时默认拒绝写盘并返回结构化错误（`FORMAT_VALIDATOR_UNAVAILABLE`，零写入）；只有显式 `--allow-unvalidated-write` 才允许无校验写盘，且逐项状态降级为 `APPLIED_UNVERIFIED_FORMAT` 不计入 verified，不悄悄写坏你的板子。

---

<a id="demo-results"></a>

### 实例：同一块 USB HUB，用户允许改多少，结果就有多不同

| 操作 | 样板实测 | 怎么核对 |
|---|---|---|
| 只读体检 | DP2/DM2 长度差 8.757 mm，超出当前 2 mm 阈值 6.757 mm | 查看报告的差分对明细；这是几何测量，不是通信失效判定 |
| 只调整 R1、C1 的丝印 | 冲突 29 → 27，移动 2 个位号 | 临时副本写回后重读，其他位号、走线和过孔不变 |
| 全板丝印重排预演 | 冲突 29 → 0，移动 33 个位号 | 查看 `demo_summary.json` 的 `silkscreen` 字段，不写回原板 |

#### 先跑只读示例

安装 Python 3.10+ 后运行以下命令。无需 API Key 或第三方 Python 包，未安装嘉立创 CLI 也能运行。

```bash
git clone https://github.com/lemonsana/layout-polish-agent.git
cd layout-polish-agent
python scripts/run_demo.py --skip-validate
```

用浏览器打开 `out/demo/usb_hub_board_report.html`。要复现第二行，在 Windows 项目根目录运行 `python -m pip install ".[studio]"`，然后运行 `python -m layout_polish.cli studio --project samples/usb_hub_board`。在「AI 副驾驶」输入：

> 先检查，只改 R1、C1 的丝印，不动走线，其他问题只给建议

停在预演即可查看逐项差异。实际写回请使用工程副本，并启动嘉立创 EDA 专业版。中文范围限制由本地规则解析；模型可参与语义识别与建议生成，几何数值由代码计算。

## 二、一键复现实测总表（3 套真实 `.eprj3` 工程）

克隆仓库后无需配置 API Key、无需安装第三方依赖，执行一条命令即可依次对 3 套真实脱敏工程运行 `validate`、`audit --vendor rules`（离线）、`silkscreen --dry-run` 与交互式 HTML/SVG `report`（产物写入 `out/demo/`，终端最后一行输出单行 JSON 总 verdict）：

```bash
python scripts/run_demo.py
```

2026-12-12 在 Windows、Python 3.13.4、`lceda-pro` V4.1.128 运行 `python scripts/run_demo.py --require-lceda`，耗时 16.173 秒。3 块板与故障对照用例均满足预期。未安装 CLI 时，去掉 `--require-lceda` 可跳过格式校验。

**如何看结果**　`all_cases_verified` 和 `tapeout_verified` 表示样例断言符合预期。三板均缺少 CPL 贴装文件，签核状态为 `UNMEASURED`。格式校验不覆盖电气 DRC。丝印重排和标脚放置分别预演，未写入原板。

| 样本板 | validate | M1 冲突 (`before→after`) | M1 标脚 (`rules`) | M2 拐点 (总/可倒角) | M3 去耦检出 | M4 差分 (对/超差) | M5 地平面 (告警/跨缝) | `tapeout-check` | 各步耗时 s (`val/aud/silk/rep`) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `stm32f405_board` | `PASS` | `13→0` | `40/40` | `5/0` | `16` | `2对/0超差` | `17条/50跨缝` | `UNMEASURED(no-CPL)` | `1.206 / 1.065 / 0.917 / 1.289` |
| `current_0_20ma_board` | `KNOWN_PREEXISTING(1)`\* | `19→0` | `14/14` | `2/0` | `15` | `1对/0超差` | `29条/54跨缝` | `UNMEASURED(no-CPL)` | `1.340 / 0.724 / 1.194 / 0.753` |
| `usb_hub_board` | `PASS` | `29→0` | `8/8` | `4/1` | `22` | `5对/2超差` | `17条/70跨缝` | `UNMEASURED(no-CPL)` | `1.280 / 0.761 / 1.101 / 0.789` |

> \* `samples/current_0_20ma_board/pcb/PCB1.epcb2` 保留原始云端导出自带的 1 条存量悬空泪滴引用（`REF_DANGLING`），脚本核查其无新增 ERROR 且不修改 `samples/` 原始基线；`out/demo/` 下同步产出 `demo_summary.json` 及 3 份独立可双击打开的 HTML/SVG 诊断报告。

> Linux 离线复测（历史，`36c49d36`，云端 VM、无 `lceda-pro`）：总耗时 `16.4s`，终端 verdict 同样为 `{"all_cases_verified": true, "contrast_verified": true, "tapeout_verified": true, "boards_verified": 3, "reports_generated": 3}`，M1 `13→0 / 19→0 / 29→0` 与标脚 `40/40、14/14、8/8` 与上表一致。

> 2026-12-19 优化后复测（`f72aeaf`，Windows、Python 3.13.4，**跳过 `lceda-pro` validate**，与上方 `2026-12-12 --require-lceda` `16.173s` 口径不同，不覆盖历史记录）：`pre-push` 门禁中 `run_demo.py` 总耗时 `2.686 s`（`all_cases_verified: true, contrast_verified: true, tapeout_verified: true`），各步 `val/aud/silk/rep` 耗时 `stm32f405_board` `0.00/0.17/0.45/0.10 s`（M1 `13→0`、M5 `18条/42跨缝`）、`current_0_20ma_board` `0.00/0.23/0.38/0.12 s`（M1 `19→0`、M5 `30条/46跨缝`）、`usb_hub_board` `0.00/0.20/0.35/0.11 s`（M1 `29→0`、M5 `18条/51跨缝`）；因提交前已 rebase 上游 M3/M4/M5 深化提交（`3f5727f`、`f9d9e0d`），M5 计数与 2026-12-12 历史表口径不同。

![M1 丝印重排前后对比（samples/usb_hub_board，冲突 29→0，样本口径）](docs/images/m1_silkscreen_before_after.png)

![M5 电源模块参考地与跨分割红线诊断（samples/current_0_20ma_board，样本口径）](docs/images/m5_power_split_redline.png)

### Faulty vs Fixed 对照板验证（`examples/faulty-vs-fixed/`）

基于 `samples/stm32f405_board` 派生的对照板由同一条 `python scripts/run_demo.py` 自动断言验证（`contrast_verified: true`）：

| 对照板 | validate | `passed` | M1 冲突/压焊盘 | M3 去耦/反序 | M4 隐式差分超差 | M5 告警/高速跨缝 | `tapeout-check` | 结论 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `examples/faulty-vs-fixed/faulty` | `PASS` | `false` | `1 / 1` | `1 / 1 (REVERSED_ORDER)` | `1`（`PA12/PA11` `3.935mm`） | `3 / 2`（含 1 条 D 类禁布区复核项；`PA11/PA12` 跨 `3.05mm` 缝） | `N/A` | 4 类埋入故障全部检出 |
| `examples/faulty-vs-fixed/fixed` | `PASS` | `true` | `0 / 0` | `0 / 0` | `0`（`PA12/PA11` `0.556mm`） | `1 / 0`（1 条 D 类 `GROUND_ISOLATION_INTENT_UNKNOWN` 待人工确认；不计为故障，不宣称 clean） | `UNMEASURED(no-CPL)` | 4 类埋入故障归零（保留 1 条人工复核项） |

### 真机验证（Live Canvas + 多层板 + Studio 联动，嘉立创 EDA V4.1.128）

离线测试只能证明代码逻辑，真机验证证明它在真实嘉立创里确实是这么跑的。已做七轮，关键结论：

| 轮次 | 验证内容 | 结论 |
| :--- | :--- | :--- |
| 第 4 轮 | Live Canvas 防误切回滚、跨会话重放、锁拦截 | P0 同网交叉线误切防护已证实；`primitiveLock` 嘉立创不执行（官方答复：API 设计上可无视锁定直接操作，按设计，代码侧拦截是唯一保护） |
| 第 5 轮 | 选择性修复 + 回滚全量验证 | 选中 3 条全部 `APPLIED_VERIFIED`，未选中项零改动；回滚后全字段比对，漂移会被判 `STATE_UNKNOWN` 而不是谎报成功 |
| 第 6 轮 | 多层板真机：叠层、角色表、换层、人工标注、KiCad | 叠层逐层一致（林海主控板 `JLC04161H-7628`，62.447 mil）；角色表 28/28 一致；换层事件 86/86 一致；人工标注 4/4 通过；KiCad 在 Windows 与 Linux 结果逐项一致 |
| 第 7 轮 | Studio Phase 2 双向联动 + 三项修复复测 | 隔离板 M1 预演 33 条，应用 33/33 `APPLIED_VERIFIED`（350 ms），重读零偏差，冲突 29→0；桥接 SSH 断开后仍存活（WMI 派生，Session 0），重启后 7 个快照全恢复，预演板子 ID 盖章后提交入队成功 |

### 补充验证：BSD 板回流（离线审计）与 6/8 层 KiCad 离线首跑

| 验证 | 做法 | 结论 |
| :--- | :--- | :--- |
| BSD 板回流验证 | 摩托车盲区监测板（MP1584EN → 5V → AMS1117-3.3 → 3.3V），59 器件 / 785 走线，实测 M5 回流 | “完整回流”不成立：LDO 回流断开（2.04 mm 地缺口），buck 电感跨参考平面分割（66.7%，独立网格复核 70.9%）；M5 报告 7 条 WARN、0 条 ERROR，不谎称完整 |
| 6/8 层 KiCad 离线首跑（无人工真值） | 6 层 STM32H7 板 + 8 层 Zynq 板，KiCad 解析后跑同一套角色识别、换层分析与缝合判断（2026-12-11，用户批准） | 6 层：角色表与模板一致，309 事件，缝合 A 85 / B 224 / C 0；8 层：1 层 UNKNOWN、3 层 UNUSED_DECLARED，471 事件，缝合 A 0 / B 405 / C 66；两测试通过（6.3s），数字钉进精确断言 |

> 能力边界（诚实写明）：Live Canvas 的 `lp_live_apply` RPC 在扩展 iframe 之外不可达（平台限制，已显式报 `RPC_UNAVAILABLE`）；提交超时、GUI 工作台 iframe 路径、大批量时序等仍有未验证项；M5 回流风险判断分三档——A 确定、B 潜在风险、C 无法判断，B/C 永不标为“违规”，也不输出“电气安全”结论。M6c 缝合已接入 audit/findings/Studio 的 M6 投影（只读、不可自动修复）；8 层板有 1 层角色 UNKNOWN、3 层 UNUSED_DECLARED 且无一层被判连续地平面，其历史首跑 A0/B405/C66 中 B 全部是 REVIEW 级潜在风险而非确认问题，且按现行证据分级（参考侧不可确认判 C）复跑时 B/C 分界会漂移、总数不变，待板文件在场时复测重钉。宁可明确说无法判断，也不在缺依据时给错误的安全结论。Studio 联动日常使用需先在扩展管理器里重新导入新版 `.eext`，否则插件轮询器不在，收件箱那一圈走不通。

---

## 三、环境要求与快速安装

- **Python**：3.10+（核心解析、体检、写回优化与 CLI 桥接**零第三方强制依赖**，仅依赖 Python 标准库即可运行）
- **嘉立创 EDA 专业版桌面客户端**：声称最低 V4.1.70；实机验证版本 `V4.1.123`（demo/API）与 `V4.1.128`（真板轮次）；其余版本未验证——低于 V4.1.70 时写回被版本门拒绝，未验证版本允许写回但 `doctor`/报告会警告。扩展 manifest 的 `engines.eda ^3.2.0` 是扩展 API 版本轴，与 EDA 产品版本是两条轴
- **平台边界**：**LayoutPolish Studio / `.eext` 扩展需 Windows + 嘉立创 EDA（声称最低 V4.1.70，实机验证 V4.1.123/V4.1.128）**；**CLI 核心（`audit` / `silkscreen --dry-run` / `report` / `pin-labels --vendor rules` / `tapeout-check`）可在 Linux 完全离线运行**，但 `validate` 与写回落盘校验需本机 `lceda-pro`（缺失时安全回滚并返回结构化 JSON + 安装提示）。

```bash
# 1. 克隆仓库
git clone https://github.com/lemonsana/layout-polish-agent.git
cd layout-polish-agent

# 2. （可选）以可编辑模式安装 CLI 命令
pip install -e .

# 或者无需安装，直接通过 PYTHONPATH 运行（Windows PowerShell）
$env:PYTHONPATH = "src"
python -m layout_polish.cli --help
```

### Windows 从源码打包

在全新检出目录使用 Python 3.13 和 Node.js 24。先构建 Studio，再检查前端文件是否与仓库记录一致。

```powershell
python -m pip install ".[studio]" pyinstaller
npm.cmd ci --prefix studio
npm.cmd run build --prefix studio
python scripts/build_eext.py --no-refresh-logo
python scripts/check_frontend_freshness.py
python scripts/build_studio_exe.py --skip-frontend-build --zip
```

产物位于 `dist/`。解压 `LayoutPolishStudio-win64-portable.zip` 时保留 `_internal` 目录，插件用同次构建的 `layout-polish-agent_v0.9.0.eext`。旧版侧载插件需要手动重新导入，详见[升级说明](./docs/UPGRADE.md)。

### 大模型配置（统一 OpenAI 兼容规范）

复制仓库根目录的 [.env.example](./.env.example) 为本地 `.env`（已被 `.gitignore` 忽略，永不上传 Git），只需配置 3 个通用环境变量即可接入任意 OpenAI 兼容服务（包括各厂商官方接口、第三方中转站以及本地 Ollama / vLLM）：

```dotenv
LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
LLM_API_KEY=your_api_key_here
LLM_MODEL=gemini-3.5-flash-lite
```

> **本地模型说明**：当 `LLM_BASE_URL` 指向本机地址（如 `127.0.0.1` / `localhost`）时，`LLM_API_KEY` 可留空；若未配置 `LLM_API_KEY`，确定性体检、丝印排版、倒角与规则建议引擎仍可完全离线运行。

#### 常见厂商 `LLM_BASE_URL` 与示例 `LLM_MODEL` 参考

| 服务 / 厂商 | `LLM_BASE_URL` | 示例 `LLM_MODEL` | 备注 |
| :--- | :--- | :--- | :--- |
| **Google Gemini（默认）** | `https://generativelanguage.googleapis.com/v1beta/openai/` | `gemini-3.5-flash-lite` | Google 官方 OpenAI 兼容端点 |
| **DeepSeek** | `https://api.deepseek.com/v1` | `deepseek-chat` | 也可填 `deepseek-reasoner` |
| **OpenAI** | `https://api.openai.com/v1` | `gpt-4o-mini` | 支持任意 Chat Completions 模型 |
| **通义千问（百炼）** | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` | 阿里云 DashScope 兼容模式 |
| **智谱（GLM）** | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-plus` | 智谱开放平台 |
| **Kimi（Moonshot）** | `https://api.moonshot.cn/v1` | `moonshot-v1-32k` | 月之暗面 |
| **硅基流动（SiliconFlow）** | `https://api.siliconflow.cn/v1` | `Qwen/Qwen2.5-72B-Instruct` | 兼容大量开源模型 |
| **OpenRouter** | `https://openrouter.ai/api/v1` | `openai/gpt-4o-mini` | 多模型统一聚合网关 |
| **Ollama（本地）** | `http://127.0.0.1:11434/v1` | `qwen2.5:14b` | `LLM_API_KEY` 可留空 |
| **vLLM（本地）** | `http://127.0.0.1:8000/v1` | `Qwen/Qwen2.5-14B-Instruct` | `LLM_API_KEY` 可留空 |

---

## 四、快速上手与命令说明

```powershell
# 1. 检测本机嘉立创 EDA 专业版 CLI 连接状态（需先打开客户端）
python -m layout_polish.cli doctor

# 2. 将嘉立创导出的 .epro2 工程解包为标准 .eprj3 目录（默认自动脱敏）
python -m layout_polish.cli unpack path/to/board.epro2 -o samples/my_board --name my_board

# 3. 调用嘉立创官方 lceda-pro format validate 校验 .eprj3 工程完整性
python -m layout_polish.cli validate samples/stm32f405_board

# 3.1 轻量投板三方签核（.esch2/.epcb2/BOM/CPL 一致性，三态退出码 PASS=0 / FAIL=1 / UNMEASURED=2）
python -m layout_polish.cli tapeout-check samples/stm32f405_board
# 指定外部 BOM / CPL 核对坐标、板框与旋转角：
# python -m layout_polish.cli tapeout-check path/to/proj --bom bom.csv --cpl cpl.csv

# 3.2 原理图级检查（悬空脚/悬空网/引脚号集合/网名一致性/电源脚/值格式）
python -m layout_polish.cli schematic-check samples/stm32f405_board

# 3.3 BOM 门禁（值/型号/DNP 硬 FAIL；缺外部 BOM 判 UNMEASURED，--require-bom 升级 FAIL，--strict 让 CPL 缺件也 FAIL）
python -m layout_polish.cli bom-gate samples/stm32f405_board --bom bom.csv --cpl cpl.csv

# 4. 对 .eprj3 工程运行 4+1 中后期体检与丝印冲突扫描（自动结合 .esch2 原理图语义；可选 --vendor llm 启用大模型语义增强）
python -m layout_polish.cli audit samples/stm32f405_board

# 5. 执行 M1 丝印全局无碰撞重排 / M1 排针功能丝印自动标脚（默认 rules 离线；可选 --vendor llm）/ M2 安全 45° 自动倒角（加 --dry-run 仅预演不改盘）
python -m layout_polish.cli silkscreen samples/stm32f405_board --dry-run
python -m layout_polish.cli pin-labels samples/current_0_20ma_board --dry-run
python -m layout_polish.cli chamfer samples/usb_hub_board --dry-run

# 6. 生成独立可打开的可视化 SVG/HTML 红线诊断报告（支持 --compare-after 生成整改前后对比视图）
python -m layout_polish.cli report samples/current_0_20ma_board --out report.html
python -m layout_polish.cli report path/to/before.eprj3 --compare-after path/to/after.eprj3 --out compare_report.html

# 7. 验证当前 .env 中 OpenAI 兼容大模型的 API 连通性
python -m layout_polish.cli test-model

# 8. 基于真实体检数据生成逐脚中文改板方案（默认 rules 纯离线规则；传 --vendor llm 走大模型，超时 35s 失败自动回退 rules）
python -m layout_polish.cli advise samples/stm32f405_board --focus M3
# python -m layout_polish.cli advise samples/stm32f405_board --focus M3 --vendor llm

# 9. 运行大模型评测矩阵（默认评测当前 .env 配置，固定 3 套真实 .eprj3 工程、自动零密钥脱敏日志与 Markdown 对比表）
python scripts/eval_models.py
# 或通过 CLI 子命令运行：
python -m layout_polish.cli eval-models

# 10. 打包 v0.9 嘉立创 EDA 扩展（.eext，画布直连 Live Canvas + 内联工作台 + 同款黄色 R1/C1 矢量丝印图标）
python scripts/build_eext.py --no-refresh-logo
# 或：python -m layout_polish.cli build-eext --sync-iframe

# 11. 按需启停轻量本地桥接（无开机自启后台；在嘉立创 EDA 弹窗工作台内一键点击全部功能）
python -m layout_polish.cli bridge start
python -m layout_polish.cli bridge status
python -m layout_polish.cli bridge stop
# 或在前台直接启动（按 Ctrl+C 停止，加 --open 可同步在浏览器打开）：
python -m layout_polish.cli serve --open
```

```powershell
# 12. 示例板：列出 29 块可选下载板（默认不下载）/ 按 slug 下载（先展示许可/署名/体积并确认，校验 SHA-256）
python -m layout_polish.cli examples list
python -m layout_polish.cli examples fetch <slug>

# 13. SMT 基础库平替估算（只读；静态目录快照，节省为估算）/ 焊接装配位号图（离线 SVG/HTML，非生产签核）
python -m layout_polish.cli smt-cost samples/stm32f405_board
python -m layout_polish.cli assembly samples/stm32f405_board --out assembly.html

# 14. 原生 DRC 门禁写回（隔离副本 DRC 前后比对；待实机验证，电气仍 not_verified）/ CI 门禁退出码
python -m layout_polish.cli silkscreen samples/usb_hub_board --verify-drc
python -m layout_polish.cli audit samples/stm32f405_board --fail-on error

# 15. 导出 AI 宿主 MCP 配置（Claude Code / Codex / Cursor 等，配合用户态 SKILL.md）
python -m layout_polish.cli mcp-config --client claude --skill-path
```

### 数据手册约束单命令

```powershell
# 看一块板缺哪些芯片的约束单（.eprj3 目录或单个 .epcb2 文件）
python -m layout_polish.cli constraint-sheets list path/to/board

# 对缺失单子的型号拉数据手册并生成提取工作单
python -m layout_polish.cli constraint-sheets plan --work-dir work --out-dir sheets path/to/board

# 校验一张写好的单子并入库（校验失败大声拒绝，不写文件）
python -m layout_polish.cli constraint-sheets write --sheet sheets/mp1584en.json --out-dir sheets

# 体检时接入约束单（默认关闭；DS 类发现只给建议、不自动修）
python -m layout_polish.cli audit samples/stm32f405_board --constraint-sheets bundled
```

管理子命令：`sheets`（列库）/ `show`（打印单子）/ `edit` / `delete` / `enable` / `disable` / `import` / `export` / `conflicts`（列冲突，双面证据）/ `resolve`（记录处理决定，覆盖 MANDATORY 需 `--confirm` + `--reason`）/ `user-add` / `user-list`。`edit` / `delete` 只改目录型单子库，不改 bundled；同器件不同数据手册版本在导入与加载时都会大声拒绝。

### Studio 与插件联动怎么用（Phase 2）

1. 嘉立创 EDA 里打开一块板，工作台点「推送到 Studio」；
2. Studio 里「Live Canvas 联动」区看到这块板，点「加载」，画布、M1–M5 红线都进来；
3. 在 Studio 里做一次预演（比如 M1 丝印重排），点「应用到嘉立创画布」，等回执：`APPLIED_VERIFIED` 才是真的落回去了，超时或失败只会如实报错，不谎称成功；
4. 想看某条告警在板子上的位置，选中它点「在嘉立创中定位」，画布直接居中跳转。

前置一步：先在嘉立创「设置 → 扩展 → 扩展管理器 → 导入扩展文件」导入新版 `dist/layout-polish-agent_v0.9.0.eext`（勾选「允许外部交互」与「显示在顶部菜单」），插件里的轮询器只在新版里。导入后不用重启嘉立创。

### 轻量投板签核（`tapeout-check`）与能力边界

- **CLI & MCP 同名能力**：CLI `layout-polish tapeout-check <project> [--bom ...] [--cpl ...]` 与只读 MCP 工具 `tapeout_check` 共同复用 `checkers/tapeout.py`，返回结构化 JSON（含 `summary.passed/failed/unmeasured` 与首条失败原因 `first_failure`）。
- **三方对照范围（不解析 Gerber 光绘）**：① `.esch2` 与 `.epcb2` 器件位号集合一致性；② BOM（外部 BOM 或从 `.epcb2` 导出器件表）数量与位号一致性；③ CPL 贴片坐标（存在 CPL 文件时核查位号、坐标在板框内、匹配对应器件焊盘包络及旋转角/顶底层）。**不解析 Gerber / Excellon RS-274X 光绘文件**。
- **三态退出码语义**：`PASS=0`（三项全通过）、`FAIL=1`（存在确定性位号/数量/坐标/旋转不一致）、`UNMEASURED=2`（无失败项但缺少 CPL 贴片文件或缺少 `.esch2`，缺 CPL 判 `UNMEASURED` 而非 `FAIL`）。

### 嘉立创 EDA 画布直连实时修改模式 & 居中浮动工作台（`.eext` v0.9.0）

- **画布直连实时修改模式（Live Canvas Mode，v0.9.0 新增）**：在嘉立创 EDA 弹窗工程选择器置顶提供 **`当前画布（实时直连）`**（同时完整保留本地 `.eprj3` 磁盘写回模式），支持**「全在线」云端工程与本地工程通用、无需关闭重开工程**：
  - 优先经 `eda.sys_FileManager.getProjectFile` 抓取当前工程（含 `.esch2` 原理图 + `.epcb2` PCB），无下载权限时自动降级为 `getDocumentSource` + `getDocumentFootprintSources`（及组件焊盘回退）保障 M1/M2/M3/M5 零门槛直连；
  - M1 丝印重排、M1 排针标脚、M2 安全 45° 倒角在单次原子命令组（`beginCommandGroup` / `commitCommandGroup` / `rollbackCommandGroup`）中实时修改当前画布，支持 **`Ctrl+Z` 一键撤销**；异常时回滚并重读验证恢复，回滚失败或提交后验证失败时标记 `STATE_UNKNOWN` 并冻结后续应用（需人工核对画布，绝不谎称“已自动回滚”），M2 倒角影响铺铜时支持自动调用 `rebuildAllCopperRegions()` 重建铺铜（仅实际重建成功才报告 `poursRebuilt: true`）；
  - 应用成功后自动重新抓取画布快照，支持一键生成 **前后对比红线报告**（快照抓取失败时标记 `APPLIED_UNVERIFIED` 并明确提示“已提交但未验证”，不冒充已验证）；M1–M5 体检卡片与明细列表中的带坐标条目支持点击 **「⌖ 定位」** 调用 `navigateToCoordinates` 直接将画布视图居中跳转到问题点。
  - 暂不支持实时创建过孔：含 `create_vias` 的 Live 应用会在解析阶段被明确拒绝（请改用磁盘写回），绝不静默丢弃；每份 `canvas_ops` 带 `batch_id`（UUID）与 `pcb_uuid`，重试同一批次直接返回首次结果而不重放，跨板应用会被拒绝。
- **居中浮动工作台与按需轻量桥接**：采用 `eda.sys_IFrame.openIFrame` 打开可调大小独立浮动弹窗（`Alt+Shift+L` 呼出，绝不关闭原生右侧面板），本地桥接采用按需轻量启停（无开机自启后台）并强制 `X-LayoutPolish-Token` 鉴权与 `Origin` 白名单；执行 `python scripts/build_eext.py --no-refresh-logo` 打包为 `dist/layout-polish-agent_v0.9.0.eext`，在嘉立创 EDA 专业版「设置 → 扩展 → 扩展管理器 → 导入扩展文件 (.eext)」导入（勾选「允许外部交互」与「显示在顶部菜单」）即可使用。

### 多厂商大模型横向兼容评测（T6 · 10 家预设，已实测 2 家）

仓库内置 `scripts/eval_models.py`（及 CLI 子命令 `layout-polish eval-models` / MCP 只读工具 `eval_models`），在同一 Git Commit 与固定 3 套 `.eprj3` 真实工程上执行 **8 项结构化 JSON 评测任务**（覆盖 M1 排针语义标脚、M4 隐式差分对与运放去误报、M5 模拟/功率功能域标注、M3/M5 整改摘要），通过确定性校验器核查 Schema 合法性、关键字段命中率、防幻觉校验与耗时，内置 **10 家**兼容 OpenAI 接口厂商预设（以代码 `DEFAULT_VENDOR_PRESETS` 为唯一事实源：`Google-Gemini`、`DeepSeek`、`OpenAI`、`Alibaba-Qwen`、`Zhipu-GLM`、`Moonshot-Kimi`、`SiliconFlow`、`OpenRouter`、`Ollama-Local`、`vLLM-Local`）。缺省只测当前 `.env` 单 endpoint；逐厂商运行须显式指定，未配置的厂商记 SKIPPED、不计入兼容结论，预设存在不等于兼容已验证：

- 最新实测对比表：[docs/benchmarks/multi_model_eval.md](./docs/benchmarks/multi_model_eval.md)
- 零密钥脱敏原始日志：[docs/benchmarks/multi_model_eval_log.json](./docs/benchmarks/multi_model_eval_log.json)
- **已实测 2 家**（其余 8 家未实测；多模型复测按计划延期约一个月）：`Google-Gemini`（`gemini-3.5-flash-lite`）**8/8 PASS**（Schema 100%、关键命中率 96.9%、防幻觉 100%、平均 5840 ms）；`DeepSeek`（`deepseek-chat`）**7/8 PARTIAL**（Schema 100%、关键命中率 98.2%、防幻觉 88%、平均 1369 ms，因 1 项误将 `VBUS1/VBUS2` 归入模拟网触发防幻觉拦截）；其余 8 家预设在对比表中标明未实测；离线 mock 回归只证明评测管线可跑，不证明厂商兼容。

---

## 五、可运行的标准测试案例与预期结果（≥ 3 个真实工程）

仓库 `samples/` 目录内置 **3 个真实脱敏的嘉立创 `.eprj3` 硬件工程**，可按离线层 / 实机层运行一键复现脚本与自动化测试：

```powershell
# 1. 一键复现 3 板 validate / 离线 audit / silkscreen dry-run / pin-labels rules dry-run / report / tapeout-check（输出到 out/demo/）
python scripts/run_demo.py

# 2A. 快速离线层（无 lceda-pro 即可跑，跳过慢速 HTTP/Studio 服务测试）
$env:LAYOUT_POLISH_OFFLINE_ONLY = "1"; $env:LAYOUT_POLISH_FAST = "1"; $env:PYTHONPATH = "src"
python -m unittest discover -s tests -v

# 2B. 全量离线层（无 lceda-pro 含全部 HTTP/Studio 测试，实机 test 自动 skip）
$env:LAYOUT_POLISH_OFFLINE_ONLY = "1"; Remove-Item Env:LAYOUT_POLISH_FAST -ErrorAction SilentlyContinue; $env:PYTHONPATH = "src"
python -m unittest discover -s tests -v

# 2C. 全量实机层（开启 lceda-pro 后运行，仅在测试副本的无头打开与关闭步骤临时启用实验通道）
Remove-Item Env:LAYOUT_POLISH_OFFLINE_ONLY -ErrorAction SilentlyContinue; Remove-Item Env:LAYOUT_POLISH_FAST -ErrorAction SilentlyContinue; $env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```

离线全量口径：CI（`.github/workflows/ci.yml`，Ubuntu / Windows + Python 3.10 / 3.12 矩阵）每次推送跑证据校验 + 文档计数校验 + 全量离线套件 + demo + 前端新鲜度 + wheel 安装冒烟；默认 clone 无外部真板证据、无 `lceda-pro` 时相关测试按三类原因 skip（`external_evidence_absent` / `live_lceda_absent` / `fast_mode`，见 [evidence/README.md](./evidence/README.md)）。另有 `lceda-live` 集成 job：主机无 `lceda-pro` 时明确 skip（不会被当作成功门禁），存在时执行 live 写入/回滚测试。工具/模块/测试函数计数以文末自动计数区块与 CI 的 `scripts/check_docs.py` 校验为准；历史测试数字只代表当时提交。6/8 层 KiCad 两测试在 `KICAD_6L8L_APPROVED=1` 下运行，缺批准时自动 skip。

| 测试案例 | 工程目录 | 工程特点 | 实测能力验证（均可在 `run_demo.py` 输出中找到对应项） |
| :--- | :--- | :--- | :--- |
| **案例 1** | `samples/stm32f405_board` | STM32F405 主控开发板（62 器件 / 979 导线 / 139 过孔） | `format validate` 0 错误；`.esch2` 命名网表与 PCB 焊盘网络逐项一致（该样本内比对口径，见 CLAIMS）；M1 丝印冲突 `13 → 0`且 `40/40` 排针无碰撞标脚；M2 检出 `5` 处拐点；M3 检出 `16` 处去耦问题；M4 检出 `2` 对差分（`0` 超差）；M5 检出 `17` 条地平面告警与 `50` 处跨缝；`tapeout-check` 判 `UNMEASURED(no-CPL)` |
| **案例 2** | `samples/current_0_20ma_board` | 0-20mA 模拟/数字混合板（78 器件 / 710 导线 / 162 过孔） | `format validate` 仅保留原云端自带 1 条存量 `REF_DANGLING`（0 新增错误）；M1 丝印冲突 `19 → 0` 且 `14/14` 接口引脚标脚；M2 检出 `2` 处拐点；M3 检出 `15` 处去耦问题；M4 检出 `1` 对差分（`0` 超差）并排除运放误报；M5 检出 `29` 条告警与 `54` 处跨缝；`tapeout-check` 判 `UNMEASURED(no-CPL)` |
| **案例 3** | `samples/usb_hub_board` | 多口 USB 集线器检测板（66 器件 / 1026 导线 / 150 过孔） | `format validate` 0 错误；M1 丝印冲突 `29 → 0`且 `8/8` 排针无碰撞标脚；M2 检出 `4` 处拐点（`1` 处可安全自动倒 45° 角）；M3 检出 `22` 处去耦问题；M4 检出 `5` 组 USB 差分对（其中 `2` 组超差）；M5 检出 `17` 条告警与 `70` 处跨缝；`tapeout-check` 判 `UNMEASURED(no-CPL)` |
| **对照板（Faulty vs Fixed）** | `examples/faulty-vs-fixed/{faulty,fixed}` | 基于 `stm32f405_board` 派生的 4 故障对照板 vs 整改通过板 | `faulty`：`passed=false`，精准检出 M1 压焊盘（`1`）、M3 去耦反序 `REVERSED_ORDER`（`1`）、M4 隐式 `PA12/PA11` 超差（`3.935mm`）、M5 高速跨 `3.05mm` 参考缝（`2` 处）；`fixed`：`passed=true`，4 项注入故障归零，`format validate` 均为 `0` 错误；两侧均保留 M5 `GROUND_ISOLATION_INTENT_UNKNOWN` D 类禁布区人工复核项（不误报为可自动修复故障） |
| **案例 4（异常边界）** | 不存在的工程路径 / 极限小板 / 锁定图元 | 异常路径、无解空间、缺 `lceda-pro` 与断网/无 Key 边界 | 缺 `lceda-pro` 时 `doctor`/`validate`/Studio 写回自动回滚并返回结构化 JSON + 安装提示；无 API Key 时确定性引擎与 `rules` 模式独立可用 |

---

## 六、目标验收表

完整量化目标验收表见 [ACCEPTANCE.md](./ACCEPTANCE.md)，覆盖 M1–M5 检出与写回、Live Canvas 事务与回滚、选择性修复逐条验证、多层板叠层/角色/换层、Studio 联动回写、以及 demo 一键复现的通过标准。验收数字以本节与第二节的实测表为准，不写没有跑过的数据；每条关键声称的证据等级见 [docs/CLAIMS.md](./docs/CLAIMS.md)，模块验证等级见 [docs/VERIFICATION-LEVELS.md](./docs/VERIFICATION-LEVELS.md)，真板证据清单与哈希见 [evidence/](./evidence/README.md)。演示视频**尚未录制**（仅有脚本 `docs/demo-video-script.md`），不以截图或文字冒充视频交付。

---

## 七、项目知识库与工程文档

- 架构设计与技术决策（ADR）：[docs/architecture.md](./docs/architecture.md)
- 声称—证据对照表：[docs/CLAIMS.md](./docs/CLAIMS.md)；模块验证等级注册表（L0–L4）：[docs/VERIFICATION-LEVELS.md](./docs/VERIFICATION-LEVELS.md)；Finding 协议一致性：[docs/FINDING-COHERENCE.md](./docs/FINDING-COHERENCE.md)；可信度计划索引：[docs/CREDIBILITY-PROGRAM.md](./docs/CREDIBILITY-PROGRAM.md)；真板证据包：[evidence/README.md](./evidence/README.md)
- 隐私说明：[docs/PRIVACY.md](./docs/PRIVACY.md)；升级路径：[docs/UPGRADE.md](./docs/UPGRADE.md)（侧载 `.eext` 无自动更新，手动重导入）
- 当前开发进度与交接追踪：[docs/PROGRESS.md](./docs/PROGRESS.md)
- M2/M3/M5 误报抽查报告：[docs/benchmarks/false_positive_audit.md](./docs/benchmarks/false_positive_audit.md)
- AI 协作规则与按需工作流技能：[AGENTS.md](./AGENTS.md) 与 `.agents/`

---

## 八、开源协议

本项目基于 [MIT License](./LICENSE) 开源。

---

## 九、个人愿景

> 本项目使用 gemini 模型测试为主，但我相信等正式发布时，国模也已有能完成布线任务的模型，我留下了座位，等待未来的它们落座。

## 自动校验的计数

<!-- DOC-COUNTS:BEGIN -->
| 指标 | 数值 | 计算来源 |
| :--- | ---: | :--- |
| MCP 工具 | 21 | `mcp_server.TOOL_DEFINITIONS` |
| 模型预设 | 10 | `agent.llm_client.PRESET_COUNT` |
| Python 源码模块 | 144 | `src/layout_polish/**/*.py` |
| 测试函数（静态） | 1316 | `tests/test_*.py` 中 `test_*` 函数 |
<!-- DOC-COUNTS:END -->
