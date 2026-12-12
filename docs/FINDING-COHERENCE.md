# Finding 协议一致性（Module Coherence）

统一的是**数据协议**（`finding_contract.py` 的 A/B/C/D 语义、
`selective.Finding` 字段、稳定 `finding_id`），不合并各模块的专业判断
逻辑。证据：`tests/test_module_coherence.py`（三块作者样本板全量
collect + 确定性复跑）。

## alert_class / severity 映射

| alert_class | 语义 | severity（兼容显示） | fixable |
| :--- | :--- | :--- | :--- |
| A | 确定性违规（几何/拓扑/文件比对确定） | ERROR，唯一例外见下 | 视修复器存在与否 |
| B | 工程风险（阈值/启发式参与） | WARN（生产者 ERROR 在 Finding 边界降级，原值留 `evidence.producer_severity`） | 同上 |
| C | 设计建议（项目规范，非电气违规） | WARN | 同上 |
| D | 信息不足（缺数据/不可判定） | WARN，永不 ERROR | **永不 fixable**（构造器强制） |

已知不一致（已登记、未改，改动需产品决定）：

- **DEF-COH-02**：M1 `SILK_OVERLAP` 为 A 类但 severity=WARN（生产者
  定级），而同为 A 类的 `PAD_OVERLAP`/`OUT_OF_BOARD` 为 ERROR。
  alert_class 是语义、severity 是兼容显示，两者口径不同是设计，
  但同模块同类两档显示易误读；统一前先在此明示。
- **DEF-COH-03**：没有统一的 `recommendation` 顶层字段。建议的
  可追溯形态分三种：可修复项 = `fix_command` + `target_ids` +
  `before_state`（适用范围即目标对象）；M5 地系统项 =
  `evidence.recommendation`（含域混排，2026-12-13 补齐此前丢失的
  recommendation/distance）；其余 advice-only 项 = `detail` +
  `unfixable_reason`。消费方不得假设任一形态覆盖全部 finding。

## 同一问题跨模块定级（一致项）

| 问题 | 定级 | 说明 |
| :--- | :--- | :--- |
| 未布通 UNROUTED | M3 A / M4 A | 连通性由解析铜线图确定，两模块一致 |
| 地过孔偏远/缺失 | M3 B / M5 B（FAR_CAP_GND_VIA 等） | 距离/存在性确定、回流质量不由单过孔证明；共享同一物理过孔时两条 finding 都保留，靠 dependency group 关联，不去重 |
| 数据手册约束 DS_* | MANDATORY→A / RECOMMENDED→B / ADVISORY→C，CANNOT_JUDGE→D | 出处等级决定，不由模块决定 |
| BOM 门禁 | FAIL→A / WARN→B / UNMEASURED→D | 与 A/B/D 语义对齐 |
| 原理图 SCH_* | 引脚/网不一致 A，悬空/电源脚 B，值不可解析/未测 D | — |

未注册 rule 一律落 D/unknown 并要求人工复核（不静默继承 A）。
2026-12-13 修复 **DEF-COH-01**：M5 域混排实际生产 kind
`UNIFIED_GND_ANALOG_POWER_MIX` / `DOMAIN_ZONE_OVERLAP` 此前未注册，
带实测距离与建议却被判 D/unknown；现注册为 B/medium/需人工复核，
与 `DOMAIN_MIXING` 一致。

## 重复与去重

- **无跨模块去重**：同一对象被两个模块以不同 rule 报告是两条
  finding（判断角度不同），靠 `target_ids` 关联；三块样本板上
  跨模块同 target 集合的 finding 为 0 组（实测，非保证）。
- **模块内防双报**：M5 的 split_crossings / domain_mixing 同时进入
  summary issues 与 findings 时，summary 侧标 `finding_source=
  "summary_only"`，collect 时跳过，不双报。
- **同 (module, rule, target) 可合法多条**：同一走线多次跨分割、
  同一丝印与多个对象重叠、同一 IC-电容对多个电源脚，几何事件
  不同；`finding_id` 以确定性碰撞后缀（`#2`…，与遍历顺序无关）
  区分，ID 全局唯一且复跑确定。
- 精确重复（同 module+rule+target+title 且几何也相同）没有协议级
  去重；样本板上未观察到。新增生产者若可能精确重复，应在生产者
  内去重，不得靠消费方猜测合并。

## 矛盾检查（协议不变量，测试钉住）

- 同一 (module, rule) 在所有样本板上 alert_class 唯一。
- D 类永不 fixable、永不 ERROR、必 requires_human_review。
- 每条 finding 必有非空 `target_ids`、location 含 pcb_title 与
  target_ids、confidence 含 level/basis、limitations 非空。
- 同输入复跑 finding_id 序列逐项一致（确定性）。
