# 嘉立创官方开源工程泛化验证与误报率（FPR）校准报告

> **口径限定（必读，2026-12-12 Stage 2 入仓时追加）**：下表数字为分支
> `feat/drc-gate-eval-t6`（base `4ba3214`，2026-12-07）在分支机器上的历史实测，
> 含 `lceda-pro` 原生 DRC 基线；入仓后 RA6E2 数字在 Stage 2(b) 以当前 main
> 复测并记录于 `docs/PROGRESS.md`，与下表不一致时以复测为准。
> `eprj3_example` 上游许可**未核实**（无 LICENSE），其设计文件**未入仓**，
> 仅引用（见 `samples/official_ref/NOTICE.md`）；下表涉及它的行是分支历史记录，
> 本仓无法复现。RA6E2 为 Apache-2.0，已入仓 `samples/official_ref/ra6e2_eprj3/`。
> 「误报率/FPR」仅指这两块官方板上的定性误报收敛，无人工真值标注，
> 不构成泛化准确率声称。证据等级见 `docs/CLAIMS.md`。

本报告记录分支期对 2 块嘉立创 EDA / EasyEDA 官方公开参考工程的实测体检与误报收敛（脱敏与许可状态见 [`samples/official_ref/NOTICE.md`](../../samples/official_ref/NOTICE.md)；其中仅 RA6E2 已入仓）。

## 1. 样本工程概览与合规核验

| 样本目录 | 上游来源 | 开源协议 | 目标板与规模 | 脱敏检查 | `lceda-pro format validate` | 原生 `PCB_Drc.checkDetailed()` 基线 |
| :--- | :--- | :--- | :--- | :---: | :---: | :--- |
| `eprj3_example`（未入仓，仅引用） | `easyeda/easyeda-eprj3-format` (`example/eprj3-example`) | **未核实（无 LICENSE）** | `PCB1`：12 器件 / 2 走线 / 0 过孔 / 2 铺铜 / 2 网络 / 5 原理图（`790.0 KB`） | ✅ 0 泄露 | ✅ `all_ok=True`（1/1 零 ERROR） | `state="failed"`，`totalCount=15`，`failedItems=0`（格式演示工程含未连接网络） |
| `samples/official_ref/ra6e2_eprj3` | `easyeda/easyeda-viewer` (`samples/RA6E2-eprj3`) | Apache-2.0 | `PCB1`（已布线 2 层板）：35 器件 / 1260 走线 / 113 过孔 / 11 铺铜 / 46 网络 + 对比变体 `PCB1_1`/`PCB2`/`PCB3`（去 PNG 后 `7458.5 KB`） | ✅ 0 泄露 | ✅ `all_ok=True`（4/4 零 ERROR） | **`PCB1`：`state="passed"`，`totalCount=0`，`failedItems=0`（严格 DRC 干净实板）** |

## 2. 校准前后 M1–M5 体检量化对比（`RA6E2-eprj3 PCB1` 与 `eprj3-example PCB1`）

| 工程 (`PCB1`) | 模块 | 校准前实测 | 校准后实测 | 变化说明（误报收敛与召回修复） |
| :--- | :--- | :--- | :--- | :--- |
| `eprj3_example` | M1 丝印 | 12 位号，0 冲突，0 问题 | 12 位号，0 冲突，0 问题 | 格式演示板全绿通过，零崩溃 |
| `eprj3_example` | M2 锐直角 | 0 处（0 锐角 / 0 直角） | 0 处 | 全绿通过 |
| `eprj3_example` | M3 去耦 | 3 条（`MISSING_GND_VIA: 3`） | 3 条（`MISSING_GND_VIA: 3`） | 无 GND 过孔的真实格式演示提示，稳定一致 |
| `eprj3_example` | M4 差分对 / M5 地系统 | M4 `[]`；M5 0 电源 / 0 跨分割 / 0 问题 | M4 `[]`；M5 0 电源 / 0 跨分割 / 0 问题 | 全绿通过 |
| `ra6e2_eprj3` | M1 丝印 | 0 显式位号（无碰撞） | 0 显式位号（无碰撞） | 0 误报 |
| `ra6e2_eprj3` | M2 锐直角 | 41（40 锐角 / 1 直角 / 2 可倒角） | 41（40 锐角 / 1 直角 / 2 可倒角） | 正确识别多分支 T/Y 型连接与 26 条圆弧线段并保守跳过 |
| `ra6e2_eprj3` | M3 去耦 | 4（`GND_VIA_TOO_FAR: 4`） | 4（`GND_VIA_TOO_FAR: 4`） | 未触发虚假 `REVERSED_ORDER` ERROR（0 ERROR） |
| `ra6e2_eprj3` | M4 差分对 | `P814_USB_DP` / `P815_USB_DM`（`USB`，Skew `0.232 mm`，`OK`） | `P814_USB_DP` / `P815_USB_DM`（`USB`，Skew `0.232 mm`，`OK`） | 无虚假差分告警；显式屏蔽 `XTAL`/`OSC` 晶振差分对误判 |
| **`ra6e2_eprj3`** | **M5 电源模块识别** | **0（遗漏无料号 `LDO1`）** | **1（检出 `LDO1`，`module_type="LDO"`，`vin_net="+5V"`）** | 修复位号前缀 `LDO\d+` 且器件属性缺少型号文本时的召回缺口 |
| **`ra6e2_eprj3`** | **M5 跨分割 (`split_crossings`)** | **22 处（含 4 ERROR，含 `3V3` 电源轨 4.03mm ERROR / 2.79mm WARN）** | **20 处（3 ERROR，消除全部 `3V3` DC 电源轨跨分割误报）** | 同域直流电源轨（`GENERAL` + `POWER_NET_RE`）不再误判为高速信号回流跨分割 |

> 说明：此外，在临时解包分析官方大型工程（如 `ESP32S31` 4 层参考设计，未因体积限制纳入仓库）时，还同步定位并修复了以下 4 类通用误报/误归类边界条件，并已沉淀为独立单测回归护栏（`tests/test_official_boards_and_ablation.py`）：
> 1. **过孔 / 通孔焊盘反焊盘洞误报跨分割（`checkers/split_plane_audit.py`）**：当 `gap_mm <= 1.8 mm` 且局部缺口周边存在过孔（`ViaItem`）或通孔焊盘（`layer_id == 12`），同时缺口垂直两侧 `28 / 44 mil` 参考层仍连续为同一地网络铜皮时，判定为过孔反焊盘（Antipad）而非地平面割裂缝，同时 100% 保留 `2.54 mm` 真实槽缝与异地分割检测。
> 2. **逻辑门与负载开关误报为 `DCDC`（`agent/domain_semantics.py`）**：将 `SN74*` / `74HC*` / `74LVC*` / `CD74*` / `TPS229*` 等逻辑门与负载开关纳入 `_REGULATOR_EXCLUDE_RE` 并匹配“负载开关 / 逻辑门”描述关键词，避免磁珠串联触发虚假开关电源告警。
> 3. **电源轨被 `^USB` 正则误归类为 `HIGH_SPEED`（`checkers/ground_plane.py`）**：过滤 `POWER_NET_RE` 与含 `VBUS` 的电源网络（如 `USB1_VBUS_FUSED`）。
> 4. **晶振与数字 GPIO 误归类（`checkers/diff_pair.py` / `agent/domain_semantics.py`）**：屏蔽 `XTAL_*` / `OSC_*` 晶振差分对误匹配，并将 `GPIO*` / `*_SCL` / `*_SDA` / `*_UART*` / `*_BOOT` / `*_RST*` / `*_EN` 纳入 `_DIGITAL_BUS_NET_RE`。

## 3. 隔离临时副本写回 + `format validate` + 原生 `PCB_Drc` 复验结果

在 `tempfile.TemporaryDirectory()` 临时副本中对 `samples/official_ref/ra6e2_eprj3` 的 `PCB1` 执行全流程写回与门禁验证（未改动仓库原始文件）：

| 工具链操作 (`PCB1`) | 写回前原生 DRC | 执行动作与改动统计 | `format validate` | 写回后原生 `PCB_Drc.checkDetailed()` | 门禁结论 |
| :--- | :--- | :--- | :---: | :--- | :---: |
| `chamfer --verify-drc` | 0 违例 (`passed`) | 安全识别 41 处角点并保守跳过 14 多分支 + 26 圆弧 + 1 未分段 T 结，0 破坏写入 | ✅ 无需改写 | 0 违例（`new_count=0`，`rolled_back=False`） | **PASS** |
| `silkscreen --verify-drc` | 0 违例 (`passed`) | 0 初始丝印冲突，保持原始布局不变 | ✅ 无需改写 | 0 违例（`new_count=0`，`rolled_back=False`） | **PASS** |
| **`pin-labels --vendor rules --verify-drc`** | **0 违例 (`passed`)** | **跨 4 个排针/接口写入 `37` 条功能丝印 `STRING`（跳过 10 个已标引脚，布放率 `78.72%`，`changed=True`）** | **✅ `format_ok=True`** | **0 违例（`before_count=0 -> after_count=0`，`new_count=0`，`rolled_back=False`）** | **PASS** |
