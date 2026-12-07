# Official Reference Boards Attribution & Sanitization Notice

本目录收录来自嘉立创 EDA / EasyEDA 官方开源仓库的 2 个体积适中的 `.eprj3` 公开参考工程，用于验证 LayoutPolish-Agent 在非自研样本上的泛化能力与干净板误报率（FPR）：

1. **`eprj3_example/`**
   - 上游来源：`https://github.com/easyeda/easyeda-eprj3-format`（`example/eprj3-example`）
   - 协议：MIT / 开源格式示例工程
   - 规模：12 器件 / 2 走线 / 0 过孔 / 2 铺铜 / 5 张原理图（用于验证 `.eprj3` / `.epcb2` / `.esch2` 多页结构与零崩溃基线）
2. **`ra6e2_eprj3/`**
   - 上游来源：`https://github.com/easyeda/easyeda-viewer`（`samples/RA6E2-eprj3`）
   - 协议：Apache License 2.0
   - 规模：含 `PCB1`（已布线 2 层板：35 器件 / 1260 走线 / 113 过孔 / 11 铺铜 / 46 网络，经本机嘉立创 `lceda-pro` 原生 DRC 实测 0 违例）及示例对比板 `PCB1_1` / `PCB2` / `PCB3`

## 隐私脱敏说明（Sanitization）

引入工作区前已执行以下自动化脱敏检查，确保仓库零私人路径、零个人账号 UUID、零冗余二进制：
- `*.eprj3`：清空 `owner_uuid`、`creator_uuid`、`modifier_uuid` 及 `owner` 字段（移除如本地文档路径字符串 `owner.uuid`）。
- `*.epcb2` / `*.esch2` / `*.epan2` / `*.ecfg`：`DOCHEAD` 等元数据中的 `"user"` 对象已脱敏为 `{"uuid":"","nickname":"","username":""}`。
- 跳过所有位图预览图（`*.png` / `*.jpg`），仅保留文本格式设计文件。
