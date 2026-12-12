# Official Reference Boards — Attribution, License & Sanitization Notice

本目录是**仓库内参考样本**（repo-only）：不进入 wheel（`scripts/check_wheel.py`
禁止 `samples/` 入包），不在 `examples_manifest.json` 的 bundled/downloadable
示例板清单内（那 6 块第三方示例板仍为 opt-in 下载、默认不下载，政策不变）。
此处入仓是 2026-12-12 分支集成 Stage 2 的显式例外，仅限下述 Apache-2.0
官方样本；第三方板不整包入仓的一般政策（见 `evidence/manifest.json` policy）
不因此改变。

## 1. `ra6e2_eprj3/`（已入仓）

- 上游来源：`https://github.com/easyeda/easyeda-viewer`（`samples/RA6E2-eprj3`）
- 协议：**Apache License 2.0**（上游 README 许可段 + LICENSE 文件，2026-12-12
  协调者核验）。本目录文件保留上游归属，不受本仓库 MIT 覆盖；再分发须保留
  Apache-2.0 许可与归属声明（NOTICE 保留义务）。
- 规模：含 `PCB1`（已布线 2 层板）及示例对比板 `PCB1_1` / `PCB2` / `PCB3`；
  数字见 `docs/benchmarks/official_boards_eval.md`（分支历史实测口径）。
- 证据登记：`evidence/manifest.json` 条目 `official-ref-ra6e2`
  （`pcb/PCB1.epcb2` SHA-256 钉住）。

## 2. `eprj3_example`（仅引用，未入仓）

- 上游来源：`https://github.com/easyeda/easyeda-eprj3-format`
  （`example/eprj3-example`，`.eprj3` / `.epcb2` / `.esch2` 多页结构格式演示工程，
  约 12 器件 / 2 走线 / 5 张原理图）。
- 协议状态：**未核实**。上游仓库无 LICENSE 文件、未找到许可声明；分支
  NOTICE 曾声称 MIT，无依据，已更正。**在上游许可核实前不入仓其设计文件。**
- 手动获取：`git clone https://github.com/easyeda/easyeda-eprj3-format` 后取
  `example/eprj3-example`，本地只读分析；不要把文件提交进本仓库。

## 3. 脱敏核验（2026-12-12，入仓时复核）

- `RA6E2.eprj3`：`owner_uuid` / `creator_uuid` / `modifier_uuid` 与
  `owner.{uuid,username,nickname}` 均为空字符串。
- `*.epcb2` / `*.esch2` / `*.epan2` 的 DOCHEAD `user` 对象均为
  `{"uuid":"","nickname":"","username":""}`；grep 无非空 nickname/username、
  无个人本地路径。文件内的文档 `uuid`/`client` 为设计文档标识，非个人账号。
- 跳过位图预览图（`*.png` / `*.jpg`），仅保留文本格式设计文件。
