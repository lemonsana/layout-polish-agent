# Faulty vs Fixed 对照板（基于 `samples/stm32f405_board`）

本目录提供一套可复现的 **故障板（`faulty/`）vs 整改通过板（`fixed/`）** 对照工程，两套工程均基于真实板 `samples/stm32f405_board` 派生且均通过官方 `lceda-pro format validate` 0 ERROR 校验（绝不修改 `samples/` 原始基线）。

## 对照清单（4 类中后期隐性故障）

| 故障模块 | `faulty/`（埋入故障） | `fixed/`（整改通过） |
| :--- | :--- | :--- |
| **M1 丝印压焊盘** | 位号 `R1` 压在焊盘 `R1.1` 上（`pad_overlap_count=1`） | 丝印全局无碰撞排版，冲突归零（`total_conflict_count=0`） |
| **M3 去耦拓扑（先芯片后电容）** | `+3V3` 支路先经 `U4.48` 再接 `C12.2`（`REVERSED_ORDER=1`） | `+3V3`/`+5V` 星型先经电容再进芯片并就近补地过孔（`issue_count=0`） |
| **M4 隐式 USB 差分对线长超差** | 隐式识别的 `PA12/PA11` 线长差 `3.935 mm > 2.0 mm`（`warn_count=1`） | `PA12/PA11` 等长 `0.556 mm ≤ 2.0 mm`（`warn_count=0`） |
| **M5 高速线跨参考面分割缝** | L2 GND 铜皮在 `PA11/PA12` 下方存在 `3.05 mm` 分割缝（`split_crossing_count=2`），另有 1 条 D 类禁布区人工复核项 | L2 GND 参考平面无高速线跨分割缝（`split_crossing_count=0`）；保留 1 条 D 类 `GROUND_ISOLATION_INTENT_UNKNOWN`（2 处铜皮禁布区待人工确认，不计为故障，不宣称 clean） |

## 复现命令

```bash
python scripts/run_demo.py
```
