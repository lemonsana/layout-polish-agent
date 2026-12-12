# Demo 视频脚本（材料准备，尚未录制）

状态：**脚本已备，视频未录制**。录制时每一步必须与证据等级一致，
不得把离线结果说成实机结果。README 与视频均需带
`#嘉立创EDA AI生态热身赛`。

| 段 | 画面 | 口播要点 | 证据 |
|---|---|---|---|
| 1 | 仓库与 demo 命令 | 一条命令对 3 套脱敏真实工程跑 validate/离线 audit/丝印 dry-run/报告 | `scripts/run_demo.py`，CI 同跑 |
| 2 | findings 列表 | A/B/C/D 分级、D 类可见不可修复、finding_id 稳定 | Batch B/E |
| 3 | 选择性修复预演 | 只修选中的、执行令牌绑定预演、逐项验证 | Batch A |
| 4 | Live Canvas | 插件内预演→确认→画布写回→回滚/冻结 | 实机记录（注明版本 V4.1.128） |
| 5 | 多层板 | 4 层真板角色识别；6/8 层为 KiCad 离线首跑、无人工真值（如实标注） | `evidence/truth-tables.md` |
| 6 | 约束单 | 每条值带 datasheet 出处与页码，C 级永不冒充手册要求 | 约束单 schema v2 |
| 7 | 模型 | 10 家预设、已实测 2 家（Gemini 8/8、DeepSeek 7/8），其余待测不冒充 | `docs/benchmarks/` |
| 8 | 收尾 | 证据包、CI、兼容矩阵、待实机清单 | `evidence/` |

录制前检查：版本号与画面一致；不展示 `.env`/Key/真实工程隐私；
所有数字能在 `evidence/manifest.json` 找到来源。
